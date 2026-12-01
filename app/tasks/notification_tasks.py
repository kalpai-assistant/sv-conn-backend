"""
Notification Celery tasks — handles async push + SMS dispatch for booking events.
Uses a synchronous DB session (SyncSessionLocal) because Celery workers are not async.
"""

import logging
import uuid

from firebase_admin import messaging as _fcm_messaging

from app.models.booking import BookingStatus, PaymentStatus
from app.tasks.celery_app import celery_app
from app.utils.fcm_client import send_multicast, send_push_notification

logger = logging.getLogger(__name__)

# FCM error classes that mean this token will never succeed again — so clearing
# `users.fcm_token` is safe and the next broadcast's SVC-276 eligibility filter
# will exclude the provider by construction (SVC-301). Anything not in this
# tuple stays raised and either is caught by the caller or retries the task.
#
# * ``UnregisteredError`` — token was deleted server-side (uninstall, expiry,
#   OS revocation) or never registered.
# * ``SenderIdMismatchError`` — token belongs to a different Firebase project;
#   whoever registered it against ours cannot receive from us. Rare but
#   definitively dead: no recovery without a re-register from the app.
#
# Deliberately NOT included: ``InvalidArgumentError``. FCM v1 raises it for a
# malformed *request* too (bad payload, unknown field), not only bad tokens —
# treating it as dead would nuke good tokens for a bug in our own send code.
_DEAD_TOKEN_ERRORS: tuple[type[Exception], ...] = (
    _fcm_messaging.UnregisteredError,
    _fcm_messaging.SenderIdMismatchError,
)


def _clear_dead_fcm_token(db, user, error: Exception) -> None:
    """Null a User's ``fcm_token`` after FCM confirmed the token is dead.

    Commits inside the caller's session so the row is durable before we move
    on to the next recipient — otherwise a later exception in the same task
    would roll the clear back and we would re-hit the same dead token on the
    task's retry. The commit is scoped to this small update; the surrounding
    broadcast writes (booking-offer rows, etc.) are already committed by the
    time the per-recipient send loop runs, so nothing else is in flight to
    accidentally land.
    """
    logger.info(
        "fcm_token_cleared_after_dead_response user_id=%s error_class=%s",
        user.id,
        type(error).__name__,
    )
    user.fcm_token = None
    user.fcm_platform = None
    db.commit()


# Android notification channel for new job requests (SVC-278 issue 6).
#
# Must match `JOB_REQUEST_CHANNEL_ID` in the app's `notification-channels.ts`.
# The app creates the channel (with its own sound and MAX importance); this
# names it so the push is filed against it. A mismatch fails silently — Android
# falls back to the default channel and the job request sounds like everything
# else, which is the bug this exists to fix.
#
# The `_vN` suffix is load-bearing: Android channels are immutable after
# creation, so changing the sound means shipping a new id on both sides.
JOB_REQUEST_CHANNEL_ID = "job_requests_v1"

NOTIFICATION_TEMPLATES: dict[str, dict[str, str]] = {
    "new_request": {
        "title": "New Booking Request!",
        # {service} is filled per booking — see build_new_request_body.
        "body": "{service} — accept within 2 minutes.",
    },
    # SVC-330: these four tell the consumer about the person coming to them.
    # "body_named" is used when the booking has a Pro, with {who} from
    # consumer_push_who ("Rohan from Sparkle Cleaners", or just "Sunita"
    # solo). "body" stays the copy for a booking with nobody to name.
    "accepted": {
        "title": "Booking Confirmed",
        "body": "Your provider has accepted the booking and will arrive soon.",
        "body_named": "{who} will complete your order.",
    },
    "en_route": {
        "title": "Provider on the way",
        "body": "Your provider is on the way to you.",
        "body_named": "{who} is on the way to you.",
    },
    "in_progress": {
        "title": "Service Started",
        "body": "Your service is now in progress.",
        "body_named": "{who} has started your service.",
    },
    "completed": {
        "title": "Service Completed",
        "body": "Your service has been completed. Please proceed to payment.",
        "body_named": "{who} has completed your service. Please proceed to payment.",
    },
    # Goes to whichever party did not cancel — see send_booking_notification.
    # Worded to read correctly either way: "the other side pulled out" is true
    # for a provider whose job vanished and for a consumer whose provider
    # dropped it, without naming a role the recipient might not be.
    "cancelled": {
        "title": "Booking Cancelled",
        "body": "This booking has been cancelled. No further action is needed.",
    },
    # SVC-320 two-level dispatch. "assigned" goes to the picked Pro (never to
    # an SP picking themselves); "pro_declined" to the SP, to re-pick;
    # "reopened" to the consumer, who already had "Booking Confirmed" and is
    # now waiting on a new search.
    "assigned": {
        "title": "Job assigned",
        "body": "You've been assigned a new job.",
    },
    "pro_declined": {
        "title": "Pick another professional",
        # {pro} is the declining Pro's display name.
        "body": "{pro} can't take this job. Assign someone else.",
    },
    "reopened": {
        "title": "Finding another professional",
        "body": "Your professional can't make it. We're finding you someone else.",
    },
    # SVC-348: to a team Pro whose job is gone, so they don't travel to it.
    # Never to the Pro-for-self: the SP already gets, or caused, its own push.
    # "job_cancelled" rides along with "cancelled"; "unassigned" is enqueued by
    # BookingService.record_assignment when the SP re-picks, releases or gives
    # the job back.
    "job_cancelled": {
        "title": "Job cancelled",
        "body": "This job has been cancelled. Please don't travel to it.",
    },
    "unassigned": {
        "title": "Job removed",
        "body": "This job is no longer assigned to you. Please don't travel to it.",
    },
    # SVC-344: the system cancelled a PAID booking nobody took, refunding it in
    # full. Two cases; NO_TAKER_AFTER_ACCEPT_TEMPLATE below is the other one.
    # {amount} is pre-formatted with the ₹ sign (_format_rupees).
    "no_taker_refunded": {
        "title": "No professional available",
        "body": (
            "We couldn't find a professional for your booking. "
            "Your full refund of {amount} has been started."
        ),
    },
    # SVC-479: the SP the customer picked declined, gave the job back, or
    # didn't answer in time, and the booking has ended. Consumer only, English.
    # {sp} is the SP's business name (or their name). "body_refunded" is for a
    # paid booking, which was refunded in full; it replaces no_taker_refunded,
    # so the customer is told once.
    "chosen_sp_unavailable": {
        "title": "Pick another pro",
        "body": "{sp} couldn't take your booking — pick another pro.",
        "body_refunded": (
            "{sp} couldn't take your booking — pick another pro. "
            "Your full refund of {amount} has been started."
        ),
    },
    # SVC-431: support settled a dispute the customer raised. Consumer only,
    # English. {amount} is the dispute's refund, pre-formatted with the ₹ sign.
    "dispute_refunded": {
        "title": "Your refund is on its way",
        "body": "We've started a refund of {amount} for your booking. Expect it in 5-7 working days.",
    },
    "dispute_refunded_manual": {
        "title": "Your refund has been sent",
        "body": "We've reviewed your issue and sent you a refund of {amount}.",
    },
    "dispute_no_refund": {
        "title": "We've reviewed your issue",
        "body": "We've looked into your booking and closed your request. Support will share the details.",
    },
}

# SVC-431: the dispute events, all consumer-only.
DISPUTE_PUSH_EVENTS = frozenset(
    {"dispute_refunded", "dispute_refunded_manual", "dispute_no_refund"}
)

# The "no_taker_refunded" wording when the booking had been accepted and then
# given back (it has ``reopened_at``): the consumer waited on someone who
# backed out, so say that rather than "we couldn't find anyone".
NO_TAKER_AFTER_ACCEPT_TEMPLATE: dict[str, str] = {
    "title": "Sorry, your professional couldn't make it",
    "body": (
        "Your professional had to cancel and we couldn't find a replacement. "
        "Your full refund of {amount} has been started."
    ),
}


# Provider-facing payout templates, keyed by SettlementStatus value.
#
# Copy is deliberately neutral for the unhappy states: a failed or reversed payout
# is almost always an internal/bank-side issue we resolve ourselves (re-queued by an
# admin), so telling the provider "payout failed" invites support calls about
# something they cannot act on. They are told we're on it instead.
PAYOUT_NOTIFICATION_TEMPLATES: dict[str, dict[str, str]] = {
    "processing": {
        "title": "Payout On Its Way",
        "body": "Your payout of {amount} has been initiated and should reach your account shortly.",
    },
    "completed": {
        "title": "Payout Received",
        "body": "{amount} has been credited to your account.",
    },
    "failed": {
        "title": "Payout Update",
        "body": "We're still processing your payout of {amount}. We'll update you shortly.",
    },
    "reversed": {
        "title": "Payout Update",
        "body": "Your payout of {amount} was returned to us. We're looking into it "
        "and will update you shortly.",
    },
}


# SVC-374: the "Update available" release push, in English. Hindi and Marathi
# are under "update_available" in PROVIDER_PUSH_TRANSLATIONS.
UPDATE_AVAILABLE_TEMPLATE: dict[str, str] = {
    "title": "Update available",
    "body": "EazyServ v{version} is ready. Tap to update.",
}

# SVC-444: a rejected KYC, for an SP or a team Pro. The reason is left out on
# purpose: it can name a document problem, and this shows on a lock screen.
KYC_REJECTED_TEMPLATE: dict[str, str] = {
    "title": "Your documents were rejected",
    "body": "Open the app to see why and submit them again.",
}

# SVC-487: ops added a variant to an active service; its SPs have no price for
# it yet. The service name and label are the DB's, never translated. The title
# has no placeholder because provider_push_copy formats the body only.
VARIANT_ADDED_TEMPLATE: dict[str, str] = {
    "title": "New option to price",
    "body": '{service} now has "{label}". Set your price so customers can book it.',
}

# SVC-439: an admin resolved the SP's service request. Titles are fixed;
# ``{service}`` is the created service (approved) or the SP's proposed name, and
# ``{alt}`` the recommended service. The rejection reason is NOT here: this
# shows on a lock screen (as SVC-444); the tracker shows it.
SERVICE_REQUEST_RESOLVED_TEMPLATES: dict[str, dict[str, str]] = {
    "service_request_approved": {
        "title": "Service request approved",
        "body": "Great news — {service} is live! Tap to set your price.",
    },
    "service_request_rejected": {
        "title": "Service request not approved",
        "body": "{service} wasn't approved. Reason inside.",
    },
    "service_request_recommended": {
        "title": "Try a similar service",
        "body": "{service} wasn't approved — admin suggests {alt}. Tap to adopt.",
    },
}

# SVC-486: a commission change on an option the SP prices. Percents are plain
# numbers ("20", "30.04") and the date reads "06 Dec 2026" in every language.
# ``commission_change_today`` is a decrease that took effect at once.
COMMISSION_CHANGE_TEMPLATES: dict[str, dict[str, str]] = {
    "commission_change": {
        "title": "Commission change notice",
        "body": (
            '{service} - "{label}": the platform commission changes from {old_pct}% '
            "to {new_pct}% from {date}. This is your notice."
        ),
    },
    "commission_change_today": {
        "title": "Commission lowered",
        "body": (
            '{service} - "{label}": the platform commission is now {new_pct}% '
            "(was {old_pct}%), from today."
        ),
    },
    "commission_change_cancelled": {
        "title": "Commission change cancelled",
        "body": (
            '{service} - "{label}": the change to {new_pct}% from {date} is cancelled. '
            "Your commission stays at {old_pct}%."
        ),
    },
}

# SVC-374: the events whose push goes out in the recipient's language. They
# are the provider/Pro ones only: customer copy is always English, so a Pro
# booking a service for themselves reads "Booking Confirmed" in English
# whatever they picked. Decided by event, never by role (every Pro is a
# consumer-role account). "cancelled" is in both camps, so it is localised
# only when it goes to the booking's SP; see send_booking_notification.
PROVIDER_PUSH_EVENTS: frozenset[str] = frozenset(
    {"new_request", "assigned", "pro_declined", "cancelled", "job_cancelled", "unassigned"}
)

# English for every key PROVIDER_PUSH_TRANSLATIONS covers, read off the
# templates above so the English copy keeps a single home. Besides "title" and
# "body" some entries carry the words a placeholder falls back to, or, for
# "new_request", how a cart of several services reads.
_PROVIDER_PUSH_ENGLISH: dict[str, dict[str, str]] = {
    **{event: dict(NOTIFICATION_TEMPLATES[event]) for event in PROVIDER_PUSH_EVENTS},
    **{f"payout.{status}": dict(t) for status, t in PAYOUT_NOTIFICATION_TEMPLATES.items()},
    "update_available": dict(UPDATE_AVAILABLE_TEMPLATE),
    "kyc_rejected": dict(KYC_REJECTED_TEMPLATE),
    "variant_added": dict(VARIANT_ADDED_TEMPLATE),
    **{key: dict(t) for key, t in COMMISSION_CHANGE_TEMPLATES.items()},
    **{key: dict(t) for key, t in SERVICE_REQUEST_RESOLVED_TEMPLATES.items()},
}
_PROVIDER_PUSH_ENGLISH["new_request"]["service_fallback"] = "A new service request"
_PROVIDER_PUSH_ENGLISH["new_request"]["more_services"] = "{service} + {count} more"
_PROVIDER_PUSH_ENGLISH["pro_declined"]["pro_fallback"] = "Your professional"

# Hindi and Marathi for the same keys, same fields, same placeholders (a test
# holds each language to that, so a missing string fails CI instead of quietly
# sending English). Brand terms, service names and ₹ amounts are filled in
# untranslated, and digits stay Latin. Reviewed by Tushar (SVC-374 PR).
PROVIDER_PUSH_TRANSLATIONS: dict[str, dict[str, dict[str, str]]] = {
    "hi": {
        "new_request": {
            "title": "नई बुकिंग रिक्वेस्ट!",
            "body": "{service} — 2 मिनट के अंदर स्वीकार करें।",
            "service_fallback": "नई सर्विस रिक्वेस्ट",
            "more_services": "{service} + {count} और",
        },
        "assigned": {
            "title": "जॉब मिला",
            "body": "आपको एक नया जॉब दिया गया है।",
        },
        "pro_declined": {
            "title": "दूसरा प्रोफेशनल चुनें",
            "body": "{pro} यह जॉब नहीं ले सकते। किसी और को असाइन करें।",
            "pro_fallback": "आपके प्रोफेशनल",
        },
        "cancelled": {
            "title": "बुकिंग रद्द हुई",
            "body": "यह बुकिंग रद्द कर दी गई है। आपको कुछ करने की ज़रूरत नहीं है।",
        },
        "job_cancelled": {
            "title": "जॉब रद्द हुआ",
            "body": "यह जॉब रद्द कर दिया गया है। कृपया वहाँ न जाएँ।",
        },
        "unassigned": {
            "title": "जॉब हटाया गया",
            "body": "यह जॉब अब आपको असाइन नहीं है। कृपया वहाँ न जाएँ।",
        },
        "payout.processing": {
            "title": "पेआउट भेजा जा रहा है",
            "body": "आपका {amount} का पेआउट शुरू हो गया है और जल्द ही आपके अकाउंट में पहुँच जाएगा।",
        },
        "payout.completed": {
            "title": "पेआउट मिल गया",
            "body": "{amount} आपके अकाउंट में जमा हो गए हैं।",
        },
        "payout.failed": {
            "title": "पेआउट अपडेट",
            "body": "आपके {amount} के पेआउट पर अभी काम चल रहा है। हम जल्द ही आपको बताएँगे।",
        },
        "payout.reversed": {
            "title": "पेआउट अपडेट",
            "body": (
                "आपका {amount} का पेआउट हमें वापस आ गया है। "
                "हम इसकी जाँच कर रहे हैं और जल्द ही आपको बताएँगे।"
            ),
        },
        "update_available": {
            "title": "अपडेट उपलब्ध है",
            "body": "EazyServ v{version} तैयार है। अपडेट करने के लिए टैप करें।",
        },
        "service_request_approved": {
            "title": "सर्विस रिक्वेस्ट मंज़ूर हुई",
            "body": "खुशखबरी — {service} अब लाइव है! अपना दाम तय करने के लिए टैप करें।",
        },
        "service_request_rejected": {
            "title": "सर्विस रिक्वेस्ट मंज़ूर नहीं हुई",
            "body": "{service} मंज़ूर नहीं हुई। कारण ऐप में देखें।",
        },
        "service_request_recommended": {
            "title": "मिलती-जुलती सर्विस आज़माएँ",
            "body": "{service} मंज़ूर नहीं हुई — एडमिन {alt} सुझाते हैं। अपनाने के लिए टैप करें।",
        },
        "kyc_rejected": {
            "title": "आपके दस्तावेज़ नामंज़ूर हो गए",
            "body": "कारण देखने और इन्हें फिर से जमा करने के लिए ऐप खोलें।",
        },
        "variant_added": {
            "title": "नए विकल्प का दाम तय करें",
            "body": '{service} में अब "{label}" है। अपना दाम तय करें ताकि ग्राहक इसे बुक कर सकें।',
        },
        "commission_change": {
            "title": "कमीशन बदलाव की सूचना",
            "body": (
                '{service} - "{label}": प्लेटफ़ॉर्म कमीशन {date} से {old_pct}% से बदलकर '
                "{new_pct}% होगा। यह आपकी सूचना है।"
            ),
        },
        "commission_change_today": {
            "title": "कमीशन घटा",
            "body": ('{service} - "{label}": प्लेटफ़ॉर्म कमीशन आज से {new_pct}% है ' "(पहले {old_pct}%)।"),
        },
        "commission_change_cancelled": {
            "title": "कमीशन बदलाव रद्द",
            "body": (
                '{service} - "{label}": {date} से {new_pct}% का बदलाव रद्द हो गया है। '
                "आपका कमीशन {old_pct}% ही रहेगा।"
            ),
        },
    },
    "mr": {
        "new_request": {
            "title": "नवीन बुकिंग रिक्वेस्ट!",
            "body": "{service} — 2 मिनिटांत स्वीकारा.",
            "service_fallback": "नवीन सर्विस रिक्वेस्ट",
            "more_services": "{service} + आणखी {count}",
        },
        "assigned": {
            "title": "जॉब मिळाला",
            "body": "तुम्हाला एक नवीन जॉब देण्यात आला आहे.",
        },
        "pro_declined": {
            "title": "दुसरा प्रोफेशनल निवडा",
            "body": "{pro} हा जॉब घेऊ शकत नाहीत. दुसऱ्या कोणाला असाइन करा.",
            "pro_fallback": "तुमचे प्रोफेशनल",
        },
        "cancelled": {
            "title": "बुकिंग रद्द झाली",
            "body": "ही बुकिंग रद्द करण्यात आली आहे. तुम्हाला काहीही करण्याची गरज नाही.",
        },
        "job_cancelled": {
            "title": "जॉब रद्द झाला",
            "body": "हा जॉब रद्द करण्यात आला आहे. कृपया तिथे जाऊ नका.",
        },
        "unassigned": {
            "title": "जॉब काढून टाकला",
            "body": "हा जॉब आता तुम्हाला असाइन केलेला नाही. कृपया तिथे जाऊ नका.",
        },
        "payout.processing": {
            "title": "पेआउट पाठवले जात आहे",
            "body": "तुमचे {amount} चे पेआउट सुरू झाले आहे आणि लवकरच तुमच्या खात्यात जमा होईल.",
        },
        "payout.completed": {
            "title": "पेआउट मिळाले",
            "body": "{amount} तुमच्या खात्यात जमा झाले आहेत.",
        },
        "payout.failed": {
            "title": "पेआउट अपडेट",
            "body": "तुमच्या {amount} च्या पेआउटवर अजून काम सुरू आहे. आम्ही लवकरच तुम्हाला कळवू.",
        },
        "payout.reversed": {
            "title": "पेआउट अपडेट",
            "body": (
                "तुमचे {amount} चे पेआउट आम्हाला परत आले आहे. " "आम्ही ते तपासत आहोत आणि लवकरच तुम्हाला कळवू."
            ),
        },
        "update_available": {
            "title": "अपडेट उपलब्ध आहे",
            "body": "EazyServ v{version} तयार आहे. अपडेट करण्यासाठी टॅप करा.",
        },
        "service_request_approved": {
            "title": "सर्व्हिस विनंती मंजूर झाली",
            "body": "आनंदाची बातमी — {service} आता लाइव्ह आहे! तुमचा दर ठरवण्यासाठी टॅप करा.",
        },
        "service_request_rejected": {
            "title": "सर्व्हिस विनंती मंजूर झाली नाही",
            "body": "{service} मंजूर झाली नाही. कारण ॲपमध्ये पहा.",
        },
        "service_request_recommended": {
            "title": "मिळतीजुळती सर्व्हिस वापरून पहा",
            "body": "{service} मंजूर झाली नाही — ॲडमिन {alt} सुचवतात. स्वीकारण्यासाठी टॅप करा.",
        },
        "kyc_rejected": {
            "title": "तुमची कागदपत्रे नामंजूर झाली",
            "body": "कारण पाहण्यासाठी आणि ती पुन्हा सबमिट करण्यासाठी ॲप उघडा.",
        },
        "variant_added": {
            "title": "नव्या पर्यायाचा दर ठरवा",
            "body": '{service} मध्ये आता "{label}" आहे. ग्राहकांना बुक करता यावे म्हणून तुमचा दर ठरवा.',
        },
        "commission_change": {
            "title": "कमिशन बदलाची सूचना",
            "body": (
                '{service} - "{label}": प्लॅटफॉर्म कमिशन {date} पासून {old_pct}% वरून '
                "{new_pct}% होईल. ही तुमची सूचना आहे."
            ),
        },
        "commission_change_today": {
            "title": "कमिशन कमी झाले",
            "body": (
                '{service} - "{label}": प्लॅटफॉर्म कमिशन आजपासून {new_pct}% आहे ' "(आधी {old_pct}%)."
            ),
        },
        "commission_change_cancelled": {
            "title": "कमिशन बदल रद्द",
            "body": (
                '{service} - "{label}": {date} पासूनचा {new_pct}% चा बदल रद्द झाला आहे. '
                "तुमचे कमिशन {old_pct}% च राहील."
            ),
        },
    },
}


def push_language_code(preferred_language: str | None) -> str:
    """``preferred_language`` as a push language: NULL (never chosen), ``en``
    and anything unknown all mean English."""
    return preferred_language if preferred_language in PROVIDER_PUSH_TRANSLATIONS else "en"


def push_language(user) -> str:
    """The language for a provider/Pro push to ``user``: their pick, else ``en``.

    Always ``en`` while the ``I18N_MODE`` kill switch is off for them, even
    with a language saved.
    """
    from app.utils.i18n import i18n_enabled

    if not i18n_enabled(user):
        return "en"
    return push_language_code(getattr(user, "preferred_language", None))


def provider_push_template(key: str, lang: str) -> dict[str, str]:
    """The copy for a provider/Pro push ``key`` (an event, ``payout.<status>`` or
    ``update_available``) in ``lang``, English for ``en`` or an unknown code."""
    return PROVIDER_PUSH_TRANSLATIONS.get(lang, {}).get(key) or _PROVIDER_PUSH_ENGLISH[key]


def provider_push_copy(key: str, lang: str, **fields) -> tuple[str, str]:
    """``(title, body)`` for a provider/Pro push in ``lang``.

    A field left None takes the template's ``<field>_fallback``, so a push
    never shows a literal "{pro}".
    """
    template = provider_push_template(key, lang)
    values = {
        name: value if value is not None else template[f"{name}_fallback"]
        for name, value in fields.items()
    }
    return template["title"], template["body"].format(**values)


def _cart_summary(items, lang: str) -> str | None:
    """The cart as the job push names it: the first service, plus how many more.

    The service name is the DB's, never translated; only the "+ N more" is.
    None for an empty cart, which takes the "new request" fallback.
    """
    items = list(items)
    if not items:
        return None
    first = items[0].service.name
    if len(items) == 1:
        return first
    template = provider_push_template("new_request", lang)
    return template["more_services"].format(service=first, count=len(items) - 1)


def _format_rupees(amount_paise: int) -> str:
    """Format a paise amount as rupees for notification copy, Indian-style.

    Indian digit grouping, not Western: the last three digits group together and
    everything above them groups in pairs — ₹10,00,000, not ₹1,000,000. Providers
    read these as lakhs; Western grouping misreads at a glance in exactly the range
    where a weekly batch payout lands.

    Integer arithmetic throughout, so the paise never round on the way to the string.
    """
    rupees, paise = divmod(int(amount_paise), 100)
    digits = str(rupees)

    if len(digits) > 3:
        head, last3 = digits[:-3], digits[-3:]
        pairs = []
        while len(head) > 2:
            head, pair = head[:-2], head[-2:]
            pairs.insert(0, pair)
        grouped = ",".join(([head] if head else []) + pairs + [last3])
    else:
        grouped = digits

    return f"₹{grouped}" if paise == 0 else f"₹{grouped}.{paise:02d}"


def build_new_request_body(service_name: str | None, lang: str = "en") -> str:
    """Body for the broadcast push: what the job is, and nothing more (SVC-153).

    Naming the service lets a provider decide whether the notification is worth
    opening. The **amount and address deliberately stay out**:

    * the address would be delivered to every nearby provider, including all the
      ones who lose the race, and would persist in OS notification logs — the
      offer endpoint hands it only to eligible providers and stops once the job
      is taken;
    * the amount would have to be rendered as a ₹ string here, and this branch has
      no money formatter. Indian digit grouping (₹10,00,000, not ₹1,000,000) is
      only visibly different above ₹1,00,000, so a naive f-string would look
      correct in review and in every realistic test, then misread for a provider
      one day. ``GET /bookings/{id}/offer`` returns the number and the app formats
      it. See the money note on SVC-153.

    Falls back to generic copy when the service is missing — an FK makes that
    unreachable today, but a push that renders "{service}" literally would be
    worse than a vague one.

    ``lang`` (SVC-374) picks the language of the words around the service name.
    """
    return provider_push_copy("new_request", lang, service=service_name or None)[1]


# SVC-330: a notification shade shows roughly this much before cutting the body
# off, so a named body is held to it, the "…" included.
PUSH_BODY_MAX_CHARS = 100

# Below this many characters a truncated brand ("Sp…") tells the consumer
# nothing, so the name stands alone instead.
_MIN_BRAND_CHARS = 4


def _truncate(text: str, limit: int) -> str:
    """``text`` cut to ``limit`` characters, the "…" counted in the limit."""
    if len(text) <= limit:
        return text
    return text[: limit - 1].rstrip() + "…"


def consumer_push_who(
    display_name: str | None,
    business_name: str | None,
    *,
    is_self: bool,
    max_len: int,
) -> str | None:
    """Who is coming, as a consumer push names them (SVC-330).

    A team Pro is "Rohan from Sparkle Cleaners", as the in-app booking screens
    show it (HLD "Consumer visibility rules"). A solo SP's own job (the
    Pro-for-self), an SP with no business name, or one whose business name is
    just the person's name collapses to the name alone. Returns None when
    there is no name, and the caller falls back to the generic copy.

    The result is at most ``max_len`` characters. The brand is truncated first,
    because the name is the part the consumer meets at the door.
    """
    name = (display_name or "").strip()
    if not name or max_len <= 0:
        return None
    brand = (business_name or "").strip()
    if is_self or not brand or brand.casefold() == name.casefold():
        return _truncate(name, max_len)

    joiner = " from "
    room = max_len - len(name) - len(joiner)
    if room >= _MIN_BRAND_CHARS:
        return f"{name}{joiner}{_truncate(brand, room)}"
    return _truncate(name, max_len)


def build_consumer_body(template: dict[str, str], who_parts: tuple | None) -> str:
    """The body of a push that names who is coming, or the generic one.

    ``who_parts`` is ``(display_name, business_name, is_self)`` for the
    booking's Pro, or None when it has none. The budget for {who} is whatever
    the template's own words leave of PUSH_BODY_MAX_CHARS.
    """
    named = template.get("body_named")
    if named is None or who_parts is None:
        return template["body"]
    display_name, business_name, is_self = who_parts
    max_len = PUSH_BODY_MAX_CHARS - (len(named) - len("{who}"))
    who = consumer_push_who(display_name, business_name, is_self=is_self, max_len=max_len)
    if who is None:
        return template["body"]
    return named.format(who=who)


def _assigned_pro_who_parts(db, booking) -> tuple | None:
    """``(display_name, business_name, is_self)`` for the booking's Pro, in one query.

    The SP's row is joined on ``provider_profiles.user_id``, the column
    ``professionals.service_provider_id`` references. It's an outer join: an SP
    with no profile row shouldn't exist, but if one does the push names the
    Pro alone rather than failing.
    """
    if booking.professional_id is None:
        return None

    from sqlalchemy import select as sync_select

    from app.models.professional import Professional
    from app.models.provider_profile import ProviderProfile

    row = db.execute(
        sync_select(
            Professional.display_name,
            ProviderProfile.business_name,
            Professional.user_id,
            Professional.service_provider_id,
        )
        .outerjoin(
            ProviderProfile,
            ProviderProfile.user_id == Professional.service_provider_id,
        )
        .where(Professional.id == booking.professional_id)
    ).one_or_none()
    if row is None:
        return None
    return (row.display_name, row.business_name, row.user_id == row.service_provider_id)


def _chosen_sp_unavailable_body(db, booking, template) -> str:
    """The ``chosen_sp_unavailable`` copy (SVC-479): the chosen SP's business
    name, else their name, else "Your pro"; with the refund line when the
    booking was refunded (a paid one, cancelled by the system)."""
    from sqlalchemy import select as sync_select

    from app.models.provider_profile import ProviderProfile
    from app.models.user import User

    name = None
    if booking.chosen_sp_id is not None:
        # provider_profiles' key is its own id; the SP is its user_id.
        row = db.execute(
            sync_select(ProviderProfile.business_name, User.name)
            .join(User, User.id == ProviderProfile.user_id)
            .where(ProviderProfile.user_id == booking.chosen_sp_id)
        ).one_or_none()
        if row is not None:
            name = row.business_name or row.name
    sp = _truncate(name.strip(), 40) if name and name.strip() else "Your pro"
    if booking.status is BookingStatus.CANCELLED and booking.payment_status in (
        PaymentStatus.PAID,
        PaymentStatus.REFUND_PROCESSING,
        PaymentStatus.REFUNDED,
    ):
        from app.utils.money import to_paise

        amount = _format_rupees(to_paise(booking.service_amount - booking.discount_amount))
        return template["body_refunded"].format(sp=sp, amount=amount)
    return template["body"].format(sp=sp)


def _team_pro_user(db, professional_id):
    """The user behind a team Pro, or None for no Pro or the Pro-for-self (SVC-348).

    The Pro-for-self is the SP's own user, who hears about the job as the SP.
    Pushing them as the Pro too would send the same news twice.
    """
    if professional_id is None:
        return None

    from app.models.professional import Professional

    pro = db.get(Professional, professional_id)
    if pro is None or pro.is_self:
        return None
    return pro.user


def _expire_unbroadcastable(db, booking, reason: str) -> None:
    """Terminate a booking the broadcast can never reach (SVC-278 issue 5).

    Three conditions make a REQUESTED booking undeliverable the moment it is
    created: no address location, an empty cart, or no eligible provider. Each
    used to `return` here, leaving the row at REQUESTED until
    `expire_stale_bookings` swept it two minutes later — so the consumer
    watched "Finding nearby partner…" for the full window to learn something
    that was already decided.

    EXPIRED is the state the tracking screen already renders as "No partners
    found nearby", so expiring now moves that message to the consumer's next
    4s poll and needs no new UI.

    `reason` is logged rather than shown: the three causes need different
    engineering responses (a broken address, a bad cart, genuinely no supply)
    but read identically to a consumer, who can only try again.

    A PAID booking is never expired here (SVC-320 PR 2), the rule SVC-251
    already applies in `expire_stale_bookings`. Expiry doesn't refund and
    `force_cancel` refuses an EXPIRED booking, so expiring one would strand the
    consumer's money. At creation that's rare (payment comes later), but a
    reopened booking can be paid already and find nobody left to take it. It
    stays REQUESTED: the consumer keeps seeing "searching", and cancelling
    refunds through `_apply_cancellation_policy`. This is only the safe floor;
    auto-refunding and notifying for paid-but-untakeable bookings is a separate
    ticket.
    """
    if booking.payment_status is PaymentStatus.PAID:
        logger.info(
            "booking.unbroadcastable_paid_kept booking_id=%s reason=%s",
            booking.id,
            reason,
        )
        return

    # SVC-373: only a booking still REQUESTED, guarded in the UPDATE itself. A
    # Celery retry of the broadcast used to land after an SP had accepted, find
    # nobody left to offer it to, and expire the accepted job.
    from sqlalchemy import update

    from app.models.booking import Booking
    from app.models.booking_status_log import BookingStatusLog

    expired = db.execute(
        update(Booking)
        .where(
            Booking.id == booking.id,
            Booking.status == BookingStatus.REQUESTED,
            Booking.payment_status != PaymentStatus.PAID,
        )
        .values(status=BookingStatus.EXPIRED)
        .returning(Booking.id)
    ).scalar_one_or_none()
    if expired is None:
        db.rollback()
        # Re-read after the rollback: the status that made the UPDATE miss.
        logger.info(
            "booking.unbroadcastable_skipped booking_id=%s reason=%s status=%s",
            booking.id,
            reason,
            db.get(Booking, booking.id).status.value,
        )
        return
    # The system's own transition (changed_by NULL), so the admin timeline
    # shows the expiry instead of stopping at "requested".
    db.add(
        BookingStatusLog(
            booking_id=booking.id,
            from_status=BookingStatus.REQUESTED.value,
            to_status=BookingStatus.EXPIRED.value,
            changed_by=None,
            metadata_={"reason": reason},
            note=f"unbroadcastable: {reason}",
        )
    )
    db.commit()
    logger.info(
        "booking.unbroadcastable booking_id=%s reason=%s",
        booking.id,
        reason,
    )
    # SVC-479: the customer picked this SP, so "nobody nearby" isn't the story,
    # and the app can re-pick. After the commit, so the push names a real end.
    if booking.chosen_sp_id is not None:
        send_booking_notification.delay(booking_id=str(booking.id), event="chosen_sp_unavailable")


def _log_no_providers(db, booking, service_ids, address) -> None:
    """Say which eligibility stage ruled everyone out (SVC-349).

    The consumer sees "No partners found nearby" whatever the cause, and
    ``broadcast.recipients count=0`` says only that nobody qualified. The funnel
    names the stage, so "no SP has a service area set" and "everyone's offline"
    stop looking alike.

    Location is rounded to 2 decimals (~1 km), as SVC-302 requires; nothing
    else about the consumer or any provider is logged.

    Never in the way of the expiry that follows. The funnel runs in a
    SAVEPOINT, so a failure in Postgres rolls back only that and leaves the
    session usable for the EXPIRED commit; any failure is logged, not raised.
    """
    from app.services.provider_matching import broadcast_funnel, funnel_reason

    try:
        with db.begin_nested():
            counts = broadcast_funnel(db, service_ids, address.location, booking.id)
        logger.warning(
            "dispatch.no_providers booking_id=%s service_ids=%s reason=%s lat=%.2f lng=%.2f "
            "counts=%s",
            booking.id,
            [str(s) for s in service_ids],
            funnel_reason(counts),
            address.lat,
            address.lng,
            counts,
        )
    except Exception:
        logger.exception("dispatch.no_providers_funnel_failed booking_id=%s", booking.id)


def notify_reopened(booking_id) -> None:
    """After a booking reopens (SVC-320): tell the consumer, then broadcast it
    again. Enqueued by the router after the request's work is done, like every
    other booking push."""
    send_booking_notification.delay(booking_id=str(booking_id), event="reopened")
    send_booking_notification.delay(booking_id=str(booking_id), event="new_request")


def notify_reopen_outcome(booking) -> None:
    """What the three reopen routes (release, provider cancel, Pro decline) send
    after ``BookingService.reopen``.

    A booking back at REQUESTED is a reopen, told and re-broadcast as before
    (``notify_reopened``). One with a chosen SP has ended there instead
    (SVC-479); the service has already queued its ``chosen_sp_unavailable``
    push, so there is no "reopened" push and nothing to broadcast. Only those
    two are skipped; every other push of those routes is sent as before.
    """
    from app.models.booking import BookingStatus

    if booking.status is BookingStatus.REQUESTED:
        notify_reopened(booking.id)


@celery_app.task(
    bind=True,
    max_retries=3,
    default_retry_delay=5,
    name="app.tasks.notification_tasks.send_booking_notification",
)
def send_booking_notification(
    self,
    booking_id: str,
    event: str,
    actor_id: str | None = None,
    professional_id: str | None = None,
    dispute_id: str | None = None,
):
    """Send push notification for booking lifecycle events.

    ``actor_id`` is who caused the event, and only ``cancelled`` needs it:
    either party can cancel, so the recipient is "the other one". Optional so
    the events with a fixed direction (a provider accepts, a consumer is told)
    keep calling this unchanged.

    ``professional_id`` is for ``unassigned`` (SVC-348): the Pro the job was
    taken off, since by now the booking points at someone else or no one.

    ``dispute_id`` is for the dispute events (SVC-431): the dispute whose refund
    the push names.
    """
    from app.database import SyncSessionLocal
    from app.models.booking import Booking

    try:
        with SyncSessionLocal() as db:
            booking = db.get(Booking, booking_id)
            if not booking:
                return

            template = NOTIFICATION_TEMPLATES.get(event)
            if not template:
                return

            body = template["body"]
            # (user, event) pushes in a Pro-facing template of their own,
            # sent after the main recipients (SVC-348).
            pro_pushes: list[tuple] = []
            # SVC-374: the copy for a provider/Pro recipient, by language. Set
            # by the branches below whose event needs more than the template.
            provider_copy = None

            if event == "new_request":
                from sqlalchemy.orm import selectinload

                from app.models.address import Address
                from app.models.booking_item import BookingItem
                from app.services.booking_service import _summarise_service_names
                from app.services.provider_matching import broadcast_recipients_stmt

                # SVC-373: broadcast only a booking still waiting for someone.
                # This task retries the whole body on a push error, and
                # notify_reopened queues it behind a reopen, so by the time it
                # runs an SP may have taken the job. Locked the way accept and
                # assign lock it, so the two take turns; the offer insert
                # below commits before any push, so the lock is never held
                # across FCM.
                booking = db.get(Booking, booking.id, with_for_update=True, populate_existing=True)
                if booking.status is not BookingStatus.REQUESTED:
                    logger.info(
                        "broadcast.skipped_not_requested booking_id=%s status=%s",
                        booking.id,
                        booking.status.value,
                    )
                    db.rollback()
                    return

                # Get the booking address location directly
                address = db.get(Address, booking.consumer_address_id)
                if not address or not address.location:
                    _expire_unbroadcastable(db, booking, "no-address-location")
                    return

                # Load the cart items (with each item's service) so the summary
                # can name the first service. Explicit fetch — booking.items on
                # the ORM object is ``raise_on_sql``, and even if it weren't,
                # the sync worker doesn't get the async ``attach_items`` helper.
                from sqlalchemy import select as sync_select

                items = (
                    db.execute(
                        sync_select(BookingItem)
                        .options(selectinload(BookingItem.service))
                        .where(BookingItem.booking_id == booking.id)
                    )
                    .scalars()
                    .all()
                )
                body = build_new_request_body(_summarise_service_names(items))

                def provider_copy(lang, items=items):
                    return (
                        provider_push_template("new_request", lang)["title"],
                        build_new_request_body(_cart_summary(items, lang), lang),
                    )

                # Matching-policy (i): a provider must cover every service in
                # the cart to receive the push. Same predicate the async
                # ``get_offer`` uses to decide who may resolve it — SVC-153
                # keeps the broadcast set and accept set aligned.
                service_ids = [item.service_id for item in items]
                if not service_ids:
                    _expire_unbroadcastable(db, booking, "empty-cart")
                    return
                stmt = broadcast_recipients_stmt(service_ids, address.location, booking.id)
                recipients = db.execute(stmt).scalars().all()
                # SVC-302: the observability half of SVC-276 / SVC-301. Without
                # this line, "how many providers did we broadcast to" is not in
                # any log — the only signal that leaves this task is
                # ``booking.unbroadcastable`` on the count=0 tail. Emitting the
                # count for every broadcast makes dispatch-tuning and
                # eligibility-rule changes observable in CloudWatch without a DB
                # bastion. Payload is booking_id + service_ids + count; nothing
                # provider- or consumer-identifying rides along.
                logger.info(
                    "broadcast.recipients booking_id=%s service_ids=%s count=%d",
                    booking.id,
                    [str(s) for s in service_ids],
                    len(recipients),
                )

                # SVC-254: persist the offer before pushing.
                #
                # The push is best-effort — a stale token, a denied permission
                # or an iOS Safari tab drops it with no error anywhere — so the
                # row, not the push, is what actually makes this job reachable.
                # It backs ``GET /providers/me/offers``, which a provider polls
                # when no notification arrives.
                #
                # Written *before* the pushes on purpose: a push that landed
                # ahead of its row would point the card at an offer the
                # provider cannot see yet.
                #
                # ``on_conflict_do_nothing`` keeps this idempotent against
                # ``uix_booking_offer``. This task retries up to three times, so
                # without it a retry after a partial failure would offer the
                # same provider the same booking twice.
                if not recipients:
                    # Nobody is eligible, and we know it now.
                    #
                    # What this gives up: a provider who becomes available
                    # mid-window could previously still accept, because
                    # `get_offer` re-checks eligibility live rather than
                    # reading these offer rows. Of the conditions
                    # `provider_matching` applies, availability is the only one
                    # that can change inside two minutes — so that is the whole
                    # of the loss, and it is worth less than making every
                    # consumer sit out a dead window.
                    _log_no_providers(db, booking, service_ids, address)
                    _expire_unbroadcastable(db, booking, "no-eligible-provider")
                    return

                import uuid as _uuid

                from sqlalchemy.dialects.postgresql import insert as pg_insert

                from app.models.booking_offer import BookingOffer

                db.execute(
                    pg_insert(BookingOffer)
                    .values(
                        [
                            {
                                "id": _uuid.uuid4(),
                                "booking_id": booking.id,
                                "provider_id": recipient.id,
                            }
                            for recipient in recipients
                        ]
                    )
                    .on_conflict_do_nothing(constraint="uix_booking_offer")
                )
                db.commit()
            elif event == "cancelled":
                # Tell whoever did NOT do the cancelling. Both parties can
                # cancel, so this is the one event with no fixed direction —
                # and getting it wrong means telling someone their own action
                # happened while the person waiting on them hears nothing.
                #
                # `provider` is None until someone accepts (VALID_TRANSITIONS
                # allows REQUESTED → CANCELLED), so a consumer cancelling
                # before acceptance has nobody to notify. That is correct, not
                # a gap: no provider has committed to the job yet. The
                # `if recipient` guard below already handles it.
                #
                # An admin force-cancel (SVC-299) is neither party, so both
                # are told (SVC-348); before, only the provider was.
                if actor_id and str(booking.provider_id) == actor_id:
                    recipients = [booking.consumer]
                elif actor_id and str(booking.consumer_id) != actor_id:
                    recipients = [booking.consumer, booking.provider]
                else:
                    recipients = [booking.provider]
                # SVC-348: the team Pro on the job hears it too, in their own
                # words. The cancel leaves professional_id in place.
                team_pro = _team_pro_user(db, booking.professional_id)
                if team_pro is not None:
                    pro_pushes.append((team_pro, "job_cancelled"))
            elif event == "assigned":
                from app.models.professional import Professional

                pro = (
                    db.get(Professional, booking.professional_id)
                    if booking.professional_id
                    else None
                )
                recipients = [pro.user] if pro is not None else []
            elif event in ("job_cancelled", "unassigned"):
                recipients = []
                if event == "unassigned" and professional_id is None:
                    # The booking's current Pro is the one who *got* the job,
                    # or nobody: never a stand-in for the one who lost it.
                    logger.warning("push.unassigned_without_pro booking_id=%s", booking_id)
                    return
                team_pro = _team_pro_user(db, professional_id or booking.professional_id)
                if team_pro is not None:
                    pro_pushes.append((team_pro, event))
            elif event == "pro_declined":
                from sqlalchemy import select as sync_select

                from app.models.professional import Professional

                # actor_id is the declining Pro's user; their row under this SP
                # names them. The SP is still booking.provider.
                pro = None
                if actor_id and booking.provider_id:
                    pro = db.execute(
                        sync_select(Professional).where(
                            Professional.user_id == actor_id,
                            Professional.service_provider_id == booking.provider_id,
                        )
                    ).scalar_one_or_none()
                pro_name = pro.display_name if pro else None
                body = provider_push_copy("pro_declined", "en", pro=pro_name)[1]

                def provider_copy(lang, pro_name=pro_name):
                    return provider_push_copy("pro_declined", lang, pro=pro_name)

                recipients = [booking.provider]
            elif event == "chosen_sp_unavailable":
                body = _chosen_sp_unavailable_body(db, booking, template)
                recipients = [booking.consumer]
            elif event in DISPUTE_PUSH_EVENTS:
                from app.models.booking_dispute import BookingDispute

                dispute = db.get(BookingDispute, dispute_id) if dispute_id else None
                if dispute is None or dispute.booking_id != booking.id:
                    logger.warning(
                        "push.dispute_not_found booking_id=%s dispute_id=%s", booking_id, dispute_id
                    )
                    return
                if "{amount}" in body:
                    from app.utils.money import to_paise

                    amount = dispute.refund_amount or 0
                    body = body.format(amount=_format_rupees(to_paise(amount)))
                recipients = [booking.consumer]
            elif event == "no_taker_refunded":
                # Consumer only: no provider is attached by now. The amount is
                # what was captured and is now refunded (service − discount).
                from app.utils.money import to_paise

                if booking.reopened_at is not None:
                    template = NO_TAKER_AFTER_ACCEPT_TEMPLATE
                amount = _format_rupees(to_paise(booking.service_amount - booking.discount_amount))
                body = template["body"].format(amount=amount)
                recipients = [booking.consumer]
            else:
                # Every other lifecycle event is news for the consumer: the
                # provider caused it, so they already know. `accepted` used to
                # go to the provider (SVC-334), which meant the consumer's first
                # push was "Service Started", with the provider already at the
                # door.
                recipients = [booking.consumer]
                # SVC-330: name the Pro on the job, and their business.
                if "body_named" in template:
                    body = build_consumer_body(template, _assigned_pro_who_parts(db, booking))

            def copy_for(recipient) -> tuple[str, str]:
                # SVC-374: a provider/Pro event goes out in the recipient's
                # language; "cancelled" only when the recipient is the SP, as
                # the consumer's copy is always English.
                if event not in PROVIDER_PUSH_EVENTS or (
                    event == "cancelled" and recipient.id != booking.provider_id
                ):
                    return template["title"], body
                lang = push_language(recipient)
                if provider_copy is not None:
                    return provider_copy(lang)
                return provider_push_copy(event, lang)

            sends = [
                (recipient, event, *copy_for(recipient))
                for recipient in recipients
                if recipient is not None
            ]
            sends += [
                (user, pro_event, *provider_push_copy(pro_event, push_language(user)))
                for user, pro_event in pro_pushes
            ]
            for recipient, push_event, title, push_body in sends:
                if not (recipient and getattr(recipient, "fcm_token", None)):
                    continue
                try:
                    _send_booking_push(
                        recipient.fcm_token, booking_id, push_event, title, push_body
                    )
                except _DEAD_TOKEN_ERRORS as dead:
                    # SVC-301: FCM has confirmed this token can never succeed.
                    # Null it so the next broadcast's SVC-276 filter excludes
                    # this provider — the fix compounds — and carry on to the
                    # remaining recipients rather than letting one dead token
                    # abort the whole broadcast (which the pre-SVC-301
                    # outer-only try/except used to do).
                    _clear_dead_fcm_token(db, recipient, dead)
                except Exception as err:
                    # Retry this one recipient, not the task. A task retry
                    # re-ran the whole body: everyone already pushed got the
                    # job again, and (before SVC-373) a retry landing after an
                    # accept expired the accepted booking.
                    _schedule_resend(booking_id, recipient.id, push_event, title, push_body, err)

    except Exception as exc:
        self.retry(exc=exc)


def _send_booking_push(token, booking_id, push_event, title, body) -> None:
    send_push_notification(
        token=token,
        title=title,
        body=body,
        # Only the job request gets its own channel. Giving every event one
        # would leave a provider with a wall of equally urgent sounds and
        # nothing distinguishing the one that pays them.
        android_channel_id=(JOB_REQUEST_CHANNEL_ID if push_event == "new_request" else None),
        # Payload stays a bare pointer — the card fetches its data from the
        # offer endpoint, which can revoke access once the booking is claimed.
        # A push cannot be taken back.
        data={"booking_id": str(booking_id), "event": push_event},
    )


def _schedule_resend(booking_id, user_id, push_event, title, body, err: Exception) -> None:
    """Queue one recipient's push again. Never raises: a broker failure here
    must not retry the broadcast, which is the duplicate-push problem this
    exists to avoid."""
    logger.warning(
        "push.failed_will_retry booking_id=%s user_id=%s event=%s error_class=%s",
        booking_id,
        user_id,
        push_event,
        type(err).__name__,
    )
    try:
        resend_booking_push.apply_async(
            kwargs={
                "booking_id": str(booking_id),
                "user_id": str(user_id),
                "event": push_event,
                "title": title,
                "body": body,
            },
            countdown=RESEND_DELAY_SECONDS,
        )
    except Exception:
        logger.exception(
            "push.resend_enqueue_failed booking_id=%s user_id=%s event=%s",
            booking_id,
            user_id,
            push_event,
        )


RESEND_DELAY_SECONDS = 5


@celery_app.task(
    bind=True,
    max_retries=3,
    default_retry_delay=RESEND_DELAY_SECONDS,
    name="app.tasks.notification_tasks.resend_booking_push",
)
def resend_booking_push(self, booking_id: str, user_id: str, event: str, title: str, body: str):
    """Send one booking push that failed in the broadcast, on its own retry
    budget (three tries, 5 s apart: what the whole task used to get).

    The token is read now, not carried in the message, so a token the app
    re-registered since is the one used. A job offer is re-checked first: no
    push unless the booking is still REQUESTED and this SP's offer unanswered,
    so a claimed job is never advertised. The check's lock is released before
    the push (accept and assign lock the booking FOR UPDATE, and must never
    wait on FCM); a claim landing in between is covered by the offer endpoint,
    which stops serving the job once it's claimed.
    """
    from sqlalchemy import select

    from app.database import SyncSessionLocal
    from app.models.booking import Booking
    from app.models.booking_offer import BookingOffer
    from app.models.user import User

    with SyncSessionLocal() as db:
        if event == "new_request":
            booking = db.execute(
                select(Booking).where(Booking.id == booking_id).with_for_update(read=True)
            ).scalar_one_or_none()
            unanswered = (
                db.execute(
                    select(BookingOffer.id).where(
                        BookingOffer.booking_id == booking_id,
                        BookingOffer.provider_id == user_id,
                        BookingOffer.response.is_(None),
                    )
                ).scalar_one_or_none()
                is not None
            )
            still_open = booking is not None and booking.status is BookingStatus.REQUESTED
            db.rollback()  # release the share lock before any network call
            if not (still_open and unanswered):
                logger.info(
                    "push.resend_skipped booking_id=%s user_id=%s event=%s open=%s unanswered=%s",
                    booking_id,
                    user_id,
                    event,
                    still_open,
                    unanswered,
                )
                return

        user = db.get(User, user_id)
        token = user.fcm_token if user is not None else None
        if not token:
            return
        try:
            _send_booking_push(token, booking_id, event, title, body)
        except _DEAD_TOKEN_ERRORS as dead:
            _clear_dead_fcm_token(db, user, dead)
        except Exception as exc:
            if self.request.retries >= self.max_retries:
                logger.warning(
                    "push.gave_up booking_id=%s user_id=%s event=%s error_class=%s",
                    booking_id,
                    user_id,
                    event,
                    type(exc).__name__,
                )
                return
            raise self.retry(exc=exc) from exc


@celery_app.task(
    bind=True,
    max_retries=3,
    default_retry_delay=5,
    name="app.tasks.notification_tasks.send_payout_notification",
)
def send_payout_notification(
    self,
    provider_id: str,
    event: str,
    amount_paise: int,
    payout_id: str | None = None,
):
    """Send a provider push notification for a payout lifecycle event.

    One push per *payout*, not per booking: a payout settles a whole batch of the
    provider's completed bookings, so the recipient is the provider and the copy
    carries the batch total. ``event`` is a ``SettlementStatus`` value passed in by
    the caller rather than re-read from the DB, so the message always describes the
    transition that triggered it.

    No-ops when the provider has no FCM token (single-device: the model has one
    ``user.fcm_token``).
    """
    from app.database import SyncSessionLocal
    from app.models.user import User

    try:
        template = PAYOUT_NOTIFICATION_TEMPLATES.get(event)
        if not template:
            return

        with SyncSessionLocal() as db:
            provider = db.get(User, provider_id)
            if not provider or not provider.fcm_token:
                return

            data = {"type": "payout", "event": event}
            if payout_id:
                data["payout_id"] = payout_id

            # SVC-374: in the provider's language; the amount is formatted
            # the same in all of them.
            title, body = provider_push_copy(
                f"payout.{event}",
                push_language(provider),
                amount=_format_rupees(amount_paise),
            )
            try:
                send_push_notification(
                    token=provider.fcm_token,
                    title=title,
                    body=body,
                    data=data,
                )
            except _DEAD_TOKEN_ERRORS as dead:
                # SVC-301. Same reasoning as the booking-broadcast send loop —
                # clear once, let the missed push be caught by whatever the
                # provider looks at next (offers list, payout history screen).
                _clear_dead_fcm_token(db, provider, dead)

    except Exception as exc:
        self.retry(exc=exc)


@celery_app.task(
    bind=True,
    max_retries=3,
    default_retry_delay=5,
    name="app.tasks.notification_tasks.send_kyc_rejected_notification",
)
def send_kyc_rejected_notification(self, user_id: str):
    """Tell an SP or a team Pro their KYC was rejected (SVC-444).

    No-ops without an FCM token: the app still shows the rejection when they
    next open it. There's no booking on this push, so a tap just opens the app.
    """
    from app.database import SyncSessionLocal
    from app.models.user import User

    try:
        with SyncSessionLocal() as db:
            user = db.get(User, user_id)
            if not user or not user.fcm_token:
                return

            title, body = provider_push_copy("kyc_rejected", push_language(user))
            try:
                send_push_notification(
                    token=user.fcm_token,
                    title=title,
                    body=body,
                    data={"type": "kyc", "event": "kyc_rejected"},
                )
            except _DEAD_TOKEN_ERRORS as dead:
                # SVC-301: clear it once, and let the app show the rejection.
                _clear_dead_fcm_token(db, user, dead)

    except Exception as exc:
        self.retry(exc=exc)


# SVC-439: which push a resolved request gets, by its saved status.
_SERVICE_REQUEST_PUSH_KEYS: dict[str, str] = {
    "APPROVED": "service_request_approved",
    "REJECTED_WITH_REASON": "service_request_rejected",
    "REJECTED_WITH_RECOMMENDATION": "service_request_recommended",
}


@celery_app.task(
    bind=True,
    max_retries=3,
    default_retry_delay=5,
    name="app.tasks.notification_tasks.send_service_request_resolved_notification",
)
def send_service_request_resolved_notification(self, service_request_id: str):
    """Tell an SP how an admin resolved their service request (SVC-439).

    The copy follows the request's saved status, so it can't disagree with what
    the tracker shows. No reason in the push (lock screen). No-ops for a PENDING
    or unknown request, or an SP without an FCM token: the tracker still shows
    it. The tap opens the tracker on this request (``service_request_id``).
    """
    from app.database import SyncSessionLocal
    from app.models.service import Service
    from app.models.service_request import ServiceRequest
    from app.models.user import User

    try:
        with SyncSessionLocal() as db:
            request = db.get(ServiceRequest, service_request_id)
            if request is None:
                return
            key = _SERVICE_REQUEST_PUSH_KEYS.get(request.status)
            if key is None:
                return
            user = db.get(User, request.sp_id)
            if not user or not user.fcm_token:
                return

            def _name(service_id) -> str | None:
                service = db.get(Service, service_id) if service_id else None
                return service.name if service else None

            fields = {"service": request.proposed_name}
            if key == "service_request_approved":
                fields["service"] = _name(request.created_service_id) or request.proposed_name
            if key == "service_request_recommended":
                fields["alt"] = _name(request.recommended_service_id)
            title, body = provider_push_copy(key, push_language(user), **fields)
            try:
                send_push_notification(
                    token=user.fcm_token,
                    title=title,
                    body=body,
                    data={
                        "type": "service_request",
                        "event": key,
                        "service_request_id": str(request.id),
                    },
                )
            except _DEAD_TOKEN_ERRORS as dead:
                _clear_dead_fcm_token(db, user, dead)

    except Exception as exc:
        self.retry(exc=exc)


# SVC-487: who is asked to price a new variant, besides offering the service
# and having the provider role. Named stages of provider_matching, never
# rewritten here (test_offer_and_broadcast_use_one_eligibility_definition).
_VARIANT_ADDED_STAGES: tuple[str, ...] = ("kyc_verified", "account_active", "has_push_token")


@celery_app.task(
    bind=True,
    # One retry, and only for the reads below: once a multicast has gone out,
    # a retry would push the same SPs twice.
    max_retries=1,
    default_retry_delay=30,
    name="app.tasks.notification_tasks.send_variant_added_notification",
)
def send_variant_added_notification(self, variant_id: str):
    """Ask a service's SPs to price the variant ops just added (SVC-487).

    Enqueued after ``AdminVariantService.create`` commits, only when the
    service is active. Sends nothing if the variant or its service is gone or
    switched off by the time this runs, since the pricing screen
    (``GET /providers/me/pricing``) lists active ones only.

    Recipients: every SP who offers the service (``provider_services``), with
    KYC verified, an active account, the provider role and a push token. Prices
    are per SP, so team Pros never get it; a Pro working for themselves is the
    SP. ``provider_services`` is unique per (SP, service), so one row per SP.

    One multicast per push language. The send loop never retries: a failed
    language is logged and the rest still go. Dead tokens aren't cleared here.
    """
    from sqlalchemy import select

    from app.database import SyncSessionLocal
    from app.models.provider_profile import ProviderProfile
    from app.models.provider_service import ProviderService
    from app.models.service import Service
    from app.models.service_variant import ServiceVariant
    from app.models.user import User, UserRole
    from app.services.provider_matching import stage_conditions, subscribed_to

    summary = {"recipient_count": 0, "success_count": 0, "failure_count": 0}
    try:
        with SyncSessionLocal() as db:
            variant = db.get(ServiceVariant, uuid.UUID(variant_id))
            service = db.get(Service, variant.service_id) if variant else None
            if not variant or not variant.is_active or not service or not service.is_active:
                logger.info("variant_added_push_skipped variant_id=%s", variant_id)
                return summary
            service_id, service_name, label = str(service.id), service.name, variant.label
            rows = db.execute(
                select(User.fcm_token, User.preferred_language, User.phone)
                .join(ProviderProfile, ProviderProfile.user_id == User.id)
                .join(ProviderService, ProviderService.provider_id == ProviderProfile.user_id)
                .where(
                    subscribed_to(service.id),
                    # The broadcast's own definitions, so the two can't drift.
                    *stage_conditions(None, _VARIANT_ADDED_STAGES),
                    User.role == UserRole.PROVIDER,
                )
            ).all()
    except Exception as exc:
        # Nothing has been sent yet, so a retry can't double-push.
        raise self.retry(exc=exc) from exc

    by_language: dict[str, list[str]] = {}
    # The row carries ``phone``, which is all the kill switch reads.
    for row in rows:
        by_language.setdefault(push_language(row), []).append(row.fcm_token)

    data = {
        "type": "pricing",
        "event": "variant_added",
        "service_id": service_id,
        "variant_id": str(variant_id),
    }
    for lang, tokens in by_language.items():
        title, body = provider_push_copy("variant_added", lang, service=service_name, label=label)
        summary["recipient_count"] += len(tokens)
        try:
            sent = send_multicast(tokens=tokens, title=title, body=body, data=data)
        except Exception:
            logger.exception(
                "variant_added_push_failed variant_id=%s lang=%s tokens=%d",
                variant_id,
                lang,
                len(tokens),
            )
            summary["failure_count"] += len(tokens)
            continue
        summary["success_count"] += sent["success_count"]
        summary["failure_count"] += sent["failure_count"]

    logger.info(
        "variant_added_push_sent variant_id=%s service_id=%s recipients=%d success=%d failure=%d",
        variant_id,
        service_id,
        summary["recipient_count"],
        summary["success_count"],
        summary["failure_count"],
    )
    return summary


# SVC-371: a release's ``app_versions.platform`` → the ``users.fcm_platform``
# whose tokens should hear about it. The PWA registers its token as ``web``.
RELEASE_TOKEN_PLATFORM: dict[str, str] = {"android": "android", "ios": "ios", "pwa": "web"}


@celery_app.task(
    bind=True,
    max_retries=1,
    default_retry_delay=30,
    name="app.tasks.notification_tasks.broadcast_update_available",
)
def broadcast_update_available(self, version: str, platform: str = "android"):
    """Push a "new version available" nudge to every user's device (SVC-227).

    Complements SVC-162's poll-based version check: the poll only fires
    when the user opens the app, so a tester who hasn't opened it in a
    week doesn't learn about a patch release. This push lands in the
    notification shade regardless of whether the app is open, and tapping
    it brings the app to foreground where ``useAppVersionCheck`` re-runs
    and renders the nudge/block modal SVC-162 already implements.

    Platform targeting (SVC-371): only tokens registered by the released
    platform's app get it (``RELEASE_TOKEN_PLATFORM``), plus tokens whose
    platform is NULL — registered by a client older than SVC-371 — which
    keeps their pre-SVC-371 behaviour until they re-register. An unknown
    release platform sends nothing rather than falling back to everyone.

    No per-user targeting today — every consumer and provider (not admin)
    with an FCM token on the given platform gets it. A user already on the latest version will get
    the push and their in-app check will silently show nothing (state:
    ok), which is a tiny UX blemish that saves us tracking installed
    version per token. Worth revisiting when the user base grows past
    "we can afford to notify everyone."

    Language (SVC-374): one multicast per ``preferred_language`` present, each
    in its own words; NULL and ``en`` share the English one.

    Failed sends are logged but not retried at the per-token level —
    FCM already retries transient failures internally and a stale token
    is a soft failure the next FCM registration will fix.
    """
    from sqlalchemy import and_, or_, select

    from app.database import SyncSessionLocal
    from app.models.user import User, UserRole

    token_platform = RELEASE_TOKEN_PLATFORM.get(platform)
    if token_platform is None:
        logger.warning("update_available_unknown_platform platform=%s", platform)
        return {"success_count": 0, "failure_count": 0, "recipient_count": 0}

    try:
        with SyncSessionLocal() as db:
            # Consumers (Pros included: they are consumer accounts) and, since
            # SVC-374, provider-role SP owners, whose app this release is too.
            # Admins never.
            rows = db.execute(
                select(User.fcm_token, User.preferred_language, User.phone).where(
                    and_(
                        User.fcm_token.is_not(None),
                        User.role.in_([UserRole.CONSUMER, UserRole.PROVIDER]),
                        or_(
                            User.fcm_platform == token_platform,
                            User.fcm_platform.is_(None),
                        ),
                    )
                )
            ).all()
            # SVC-374: one multicast per language, each in its own words.
            by_language: dict[str, list[str]] = {}
            # The row carries ``phone``, which is all the kill switch reads.
            for row in rows:
                if row.fcm_token:
                    by_language.setdefault(push_language(row), []).append(row.fcm_token)

            summary = {"success_count": 0, "failure_count": 0, "recipient_count": 0}
            for lang, tokens in by_language.items():
                title, body = provider_push_copy("update_available", lang, version=version)
                sent = send_multicast(
                    tokens=tokens,
                    title=title,
                    body=body,
                    # The app doesn't need the version in the payload — tapping
                    # opens the app and the existing version-check hook fetches
                    # /downloads/latest.json for itself. `type` lets a future
                    # in-app handler branch (e.g. deep-link to a release-notes
                    # screen) without a schema change.
                    data={"type": "update_available", "version": version, "platform": platform},
                )
                summary["success_count"] += sent["success_count"]
                summary["failure_count"] += sent["failure_count"]
                summary["recipient_count"] += len(tokens)
            return summary
    except Exception as exc:
        # One retry (default_retry_delay=30s) — the DB was probably
        # blipping. Multicast internally handles per-token transient
        # failures.
        self.retry(exc=exc)
