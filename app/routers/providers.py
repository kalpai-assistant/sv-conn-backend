import re
from typing import Literal
from uuid import UUID

from fastapi import APIRouter, Depends, File, Query, UploadFile, status
from redis.asyncio import Redis as AsyncRedis
from sqlalchemy.ext.asyncio import AsyncSession

from app.database import get_db
from app.dependencies import get_current_user, get_redis, require_role
from app.exceptions import AppException
from app.models.user import User
from app.routers.catalog import get_similarity_detector
from app.schemas.booking import BookingOfferResponse
from app.schemas.earnings_range import EarningsRangeResponse
from app.schemas.market_insights import MarketInsightsResponse
from app.schemas.provider import (
    EarningsByProResponse,
    EarningsResponse,
    EarningsSummaryResponse,
    KYCSubmissionResponse,
    NearbyProviderResponse,
    PayoutMethodSelect,
    ProviderPayoutListResponse,
    ProviderPayoutSummaryResponse,
    ProviderProfileUpdate,
    ProviderResponse,
    ProviderServiceSubscribeRequest,
    ProviderServiceSubscriptionResponse,
    ProviderStatusUpdate,
)
from app.schemas.service_request import (
    ServiceRequestAdoptResponse,
    ServiceRequestSeenResponse,
    ServiceRequestSubmit,
    ServiceRequestSummary,
    SpServiceRequestListItem,
    SpServiceRequestResponse,
)
from app.schemas.sp_pricing import SpPriceUpdate, SpPricingResponse, SpVariantPricingUpdateResponse
from app.schemas.team import (
    AcceptInviteRequest,
    ProfessionalResponse,
    RemoveProResponse,
    SelfProResponse,
    SelfProUpdate,
    TeamInviteCreate,
    TeamInviteResponse,
)
from app.services.booking_service import BookingService
from app.services.catalog_similarity import CatalogSimilarityDetector
from app.services.earnings_range_service import EarningsRangeService
from app.services.market_insights_service import MarketInsightsService
from app.services.payout_service import PayoutService
from app.services.provider_service import ProviderService
from app.services.service_request_service import ServiceRequestService
from app.services.sp_pricing_service import SpPricingService
from app.services.team_service import TeamService
from app.utils.rate_limiter import rate_limit

router = APIRouter(prefix="/providers", tags=["Providers"])

# Limits for image uploads (KYC docs + provider profile photo). Phone-camera
# JPEGs are typically <2MB; 5MB leaves room for unoptimised output. The
# content-type whitelist is the real safety net — without it the bucket fills
# with PDFs and formats we can't render in the admin/app UI.
_IMAGE_MAX_BYTES = 5 * 1024 * 1024
_IMAGE_ALLOWED_CONTENT_TYPES = {
    "image/jpeg": "jpg",
    "image/png": "png",
    "image/heic": "heic",
    "image/webp": "webp",
}


async def read_image_upload(upload: UploadFile, field_name: str) -> tuple[bytes, str, str]:
    """Validate + read an image upload. Returns (bytes, content_type, ext).

    SVC-374: ``AppException`` with a ``code``, not ``HTTPException``, so the app
    can translate the error; the body is ``{"error", "message", "code"}`` now
    instead of ``{"detail"}``, with the same status codes.
    """
    if upload.content_type not in _IMAGE_ALLOWED_CONTENT_TYPES:
        raise AppException(
            f"{field_name}: unsupported file type {upload.content_type!r}",
            status_code=status.HTTP_415_UNSUPPORTED_MEDIA_TYPE,
            code="UNSUPPORTED_FILE_TYPE",
        )
    data = await upload.read()
    if len(data) == 0:
        raise AppException(
            f"{field_name}: empty file",
            status_code=status.HTTP_400_BAD_REQUEST,
            code="EMPTY_FILE",
        )
    if len(data) > _IMAGE_MAX_BYTES:
        raise AppException(
            f"{field_name}: file exceeds {_IMAGE_MAX_BYTES // (1024 * 1024)} MB limit",
            status_code=status.HTTP_413_REQUEST_ENTITY_TOO_LARGE,
            code="FILE_TOO_LARGE",
        )
    return data, upload.content_type, _IMAGE_ALLOWED_CONTENT_TYPES[upload.content_type]


@router.get("/me", response_model=ProviderResponse)
async def get_provider_profile(
    current_user: User = Depends(require_role("provider")),
    db: AsyncSession = Depends(get_db),
):
    profile, _ = await ProviderService(db).get_or_create_profile(current_user.id)
    return profile


@router.patch("/me", response_model=ProviderResponse)
async def update_provider_profile(
    request: ProviderProfileUpdate,
    current_user: User = Depends(require_role("provider")),
    db: AsyncSession = Depends(get_db),
):
    return await ProviderService(db).update_profile(
        user_id=current_user.id,
        aadhaar=request.aadhaar,
        pan=request.pan,
        upi_id=request.upi_id,
        bank_account=request.bank_account,
        service_area_lat=request.service_area_lat,
        service_area_lng=request.service_area_lng,
        service_area_radius_km=request.service_area_radius_km,
        payout_vpa=request.payout_vpa,
        payout_account_number=request.payout_account_number,
        payout_ifsc=request.payout_ifsc,
        languages=request.languages,
        business_name=request.business_name,
    )


@router.post("/me/photo", response_model=ProviderResponse)
async def upload_profile_photo(
    photo: UploadFile = File(..., description="Provider profile photo"),
    current_user: User = Depends(require_role("provider")),
    db: AsyncSession = Depends(get_db),
):
    """Upload/replace the provider's profile photo. Returns the updated profile."""
    photo_bytes, content_type, ext = await read_image_upload(photo, "photo")
    return await ProviderService(db).update_photo(
        user_id=current_user.id,
        photo_bytes=photo_bytes,
        content_type=content_type,
        ext=ext,
    )


@router.post("/me/business-image", response_model=ProviderResponse)
async def upload_business_image(
    image: UploadFile = File(..., description="Business image (logo)"),
    current_user: User = Depends(require_role("provider")),
    db: AsyncSession = Depends(get_db),
):
    """Upload/replace the provider's business image (SVC-336). Returns the updated profile."""
    image_bytes, content_type, ext = await read_image_upload(image, "image")
    return await ProviderService(db).update_business_image(
        user_id=current_user.id,
        image_bytes=image_bytes,
        content_type=content_type,
        ext=ext,
    )


@router.patch("/me/payout-method", response_model=ProviderResponse)
async def set_active_payout_method(
    request: PayoutMethodSelect,
    current_user: User = Depends(require_role("provider")),
    db: AsyncSession = Depends(get_db),
):
    """Switch payouts to a method already on file, without re-entering it.

    A provider who has both a UPI handle and a bank account stored can flip which
    one gets paid. Returns 400 if nothing is stored for the requested method.
    """
    return await ProviderService(db).set_active_payout_method(current_user.id, request.method)


@router.delete("/me/payout-method", response_model=ProviderResponse)
async def remove_payout_method(
    current_user: User = Depends(require_role("provider")),
    db: AsyncSession = Depends(get_db),
):
    """Erase all stored payout destinations.

    Deliberate, explicit action — saving a new method never removes the old one, so
    this is the only path that deletes payout details. Clears both methods, not just
    the active one: "remove my payout details" should leave the platform holding
    nothing. Afterwards ``payout_set`` is false and the provider cannot be paid until
    they add a method again.
    """
    return await ProviderService(db).remove_payout_method(current_user.id)


@router.patch("/me/status", response_model=ProviderResponse)
async def set_online_status(
    request: ProviderStatusUpdate,
    current_user: User = Depends(require_role("provider")),
    db: AsyncSession = Depends(get_db),
):
    return await ProviderService(db).set_online_status(current_user.id, request.is_online)


@router.get("/nearby", response_model=list[NearbyProviderResponse])
async def find_nearby_providers(
    lat: float = Query(..., description="Consumer latitude"),
    lng: float = Query(..., description="Consumer longitude"),
    radius_km: float = Query(10.0, ge=1, le=50),
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    rows = await ProviderService(db).find_nearby(lat=lat, lng=lng, radius_km=radius_km)
    return [NearbyProviderResponse(**row) for row in rows]


_PINCODE = re.compile(r"[0-9]{6}")


@router.get("/onboarding/earnings-range", response_model=EarningsRangeResponse)
async def get_onboarding_earnings_range(
    service_id: str | None = Query(None, description="The service the SP picked"),
    pincode: str | None = Query(None, description="6-digit pincode of the device's location"),
    current_user: User = Depends(require_role("provider")),
    db: AsyncSession = Depends(get_db),
    redis: AsyncRedis = Depends(get_redis),
):
    """What SPs offering the service in the pincode's city earn a month, as the
    25th–75th percentile in whole rupees (SVC-507). ``confidence: "low"`` (with
    0/0) when there's too little data, the city is unknown or the service
    isn't active: the app then shows its placeholder. A missing or malformed
    param is 400 ``INVALID_PARAMS``. Cached an hour per service and city."""
    try:
        parsed_service_id = UUID(service_id or "")
    except ValueError:
        parsed_service_id = None
    if parsed_service_id is None or pincode is None or not _PINCODE.fullmatch(pincode):
        raise AppException("service_id must be a UUID and pincode 6 digits", code="INVALID_PARAMS")
    return await EarningsRangeService(db, redis).get_range(parsed_service_id, pincode)


@router.get(
    "/me/services",
    response_model=list[ProviderServiceSubscriptionResponse],
)
async def list_my_services(
    current_user: User = Depends(require_role("provider")),
    db: AsyncSession = Depends(get_db),
):
    """List the services the current provider is subscribed to."""
    return await ProviderService(db).list_subscriptions(current_user.id)


@router.get("/me/offers", response_model=list[BookingOfferResponse])
async def list_my_offers(
    current_user: User = Depends(require_role("provider")),
    db: AsyncSession = Depends(get_db),
):
    """Open job offers for the current provider (SVC-254).

    The fallback delivery path. Until this existed, an FCM push was the only way
    an offer reached anyone — so a stale token, a denied notification permission
    or an iOS Safari tab meant the provider was silently deaf to paid work.

    The provider app polls this while online. Each entry is the same
    ``BookingOfferResponse`` the push route's card fetches, so a polled offer and
    a pushed one are indistinguishable to the UI. Soonest-expiring first.

    Also tops up: a provider who came online after a booking was dispatched has
    no offer row for it, and its push has already been sent. This is the only
    place they can be added, so the read writes the missing rows.
    """
    return await BookingService(db).list_open_offers(current_user.id)


@router.get("/me/payouts/summary", response_model=ProviderPayoutSummaryResponse)
async def get_my_payout_summary(
    current_user: User = Depends(require_role("provider")),
    db: AsyncSession = Depends(get_db),
):
    """What the provider's next transfer will actually be (SVC-303).

    Distinct from `/me/earnings/summary`, which answers "what have I earned".
    This answers "what is coming to me", and the two differ by real money:

    * **cash commission** — on a cash job the provider collected the full amount
      at the door, so the platform's 20% is netted off their next online
      transfer;
    * **the T+1 settlement gate** — a completed job is only payable once
      Razorpay has deposited that money with us, since paying from platform
      float is not permitted.

    So `pending_amount` is the wallet-derived figure the payout will really
    send, `gross_amount` is what the queued jobs are worth before netting, and
    the frontend shows the difference rather than letting the provider discover
    it at the bank.

    Names no future payout date: payouts are admin-triggered and there is no
    schedule, so any date here would be invented.
    """
    return await PayoutService(db).get_provider_payout_summary(current_user.id)


@router.get("/me/payouts", response_model=ProviderPayoutListResponse)
async def list_my_payouts(
    page: int = Query(1, ge=1),
    per_page: int = Query(20, ge=1, le=100),
    current_user: User = Depends(require_role("provider")),
    db: AsyncSession = Depends(get_db),
):
    """The provider's own payout statement, newest first (SVC-303).

    Reads `settlement_statements` — the artifact built to be the snapshot a
    provider actually sees — rather than `payout_audits`, which records
    *attempts* (RazorpayX's status frozen at creation, never updated when the
    money lands) plus internal retries and nightly reconciliation repairs. A
    provider reading those raw would see several rows for one payment.

    Carries no admin id, gateway id or error text: a provider learns what
    happened to their money, not who moved it or through which processor.
    """
    return await PayoutService(db).list_my_payouts(current_user.id, page=page, per_page=per_page)


@router.get("/me/earnings/summary", response_model=EarningsSummaryResponse)
async def get_my_earnings_summary(
    current_user: User = Depends(require_role("provider")),
    db: AsyncSession = Depends(get_db),
):
    """
    Lifetime earnings total for the signed-in provider (SVC-275).

    A separate route rather than a fourth `range` value on the endpoint below,
    because that one returns a row per booking: bounded over a window, unbounded
    over a lifetime. Provider Home shows a single figure and should not pay for
    every job the provider has ever done to render it.

    Same definition of "earned" as the windowed endpoint (completed, not
    refunded), shared via `ProviderService._earned_filter`. That is narrower than
    the payout path's `_owed_filter`, which also excludes cash jobs: a cash job is
    earned but not owed, since the provider already has the money.
    """
    return await ProviderService(db).get_earnings_summary(current_user.id)


@router.get("/me/earnings/by-pro", response_model=EarningsByProResponse)
async def get_my_earnings_by_pro(
    range: Literal["today", "week", "month", "all"] = Query("week"),
    current_user: User = Depends(require_role("provider")),
    db: AsyncSession = Depends(get_db),
):
    """
    The SP's earnings split by the Pro who did each job (SVC-323).

    Same windows as `/me/earnings`, plus `all`. Every Pro of the SP is listed,
    removed ones and those with no jobs included; jobs that completed with no
    Pro on them are one `professional_id: null` "Not assigned" row. The totals
    equal `/me/earnings` (windows) and `/me/earnings/summary` (`all`). Separate
    from `GET /me/team`, which the pick-a-Pro step calls on every accept.
    """
    return await ProviderService(db).get_earnings_by_pro(current_user.id, range)


@router.get("/me/earnings", response_model=EarningsResponse)
async def get_my_earnings(
    range: Literal["today", "week", "month"] = Query("week"),
    professional_id: UUID | None = Query(None),
    current_user: User = Depends(require_role("provider")),
    db: AsyncSession = Depends(get_db),
):
    """
    Provider earnings summary + per-booking breakdown for the chosen window.

    Window is the IST calendar boundary (today = since 00:00 IST, week = since
    Monday 00:00 IST, month = since the 1st 00:00 IST). Refunded payments are
    excluded. Used by the provider Earnings dashboard (SC-27).

    `professional_id` (SVC-323) narrows it to one of the SP's Pros, removed ones
    included: the per-Pro detail view. Anyone else's Pro is a 404 `PRO_NOT_FOUND`.
    """
    return await ProviderService(db).get_earnings(
        current_user.id, range, professional_id=professional_id
    )


@router.post(
    "/me/services",
    status_code=status.HTTP_201_CREATED,
    response_model=ProviderServiceSubscriptionResponse,
)
async def subscribe_to_service(
    request: ProviderServiceSubscribeRequest,
    current_user: User = Depends(require_role("provider")),
    db: AsyncSession = Depends(get_db),
):
    return await ProviderService(db).subscribe_to_service(current_user.id, request.service_id)


@router.delete(
    "/me/services/{service_id}",
    status_code=status.HTTP_204_NO_CONTENT,
)
async def unsubscribe_from_service(
    service_id: UUID,
    current_user: User = Depends(require_role("provider")),
    db: AsyncSession = Depends(get_db),
):
    await ProviderService(db).unsubscribe_from_service(current_user.id, service_id)


# ---------------------------------------------------------------------------
# Service requests: an SP proposes a new catalog service (SVC-438)
# ---------------------------------------------------------------------------

# 20 / SP / hour. The quota caps inserts at 5 pending, but a 409 round trip
# (one trigram scan) isn't capped by it. This 429 carries no ``code``; the
# quota's 429 says REQUEST_QUOTA_EXCEEDED.
service_request_submit_rate_limit = rate_limit(
    "service_request_submit", max_requests=20, window_seconds=3600
)


@router.post(
    "/me/service-requests",
    status_code=status.HTTP_201_CREATED,
    response_model=SpServiceRequestResponse,
    # Role check first, so a non-SP is refused before the limit counts the call.
    dependencies=[
        Depends(require_role("provider")),
        Depends(service_request_submit_rate_limit),
    ],
)
async def submit_service_request(
    body: ServiceRequestSubmit,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
    detector: CatalogSimilarityDetector = Depends(get_similarity_detector),
):
    """Propose a new service. 423 ``SP_REQUEST_BANNED`` (``details.banned_until``),
    429 ``REQUEST_QUOTA_EXCEEDED``, 422 ``SERVICE_REQUEST_INVALID``
    (``details.field``), 409 ``SERVICE_REQUEST_LIKELY_DUPLICATE`` (``details.hits``;
    resend with ``confirmed_unique: true`` to skip only that check)."""
    request = await ServiceRequestService(db).submit(current_user.id, body, detector)
    # Commit before answering, so a 201 means the row exists. This also ends
    # the SP row lock that can_sp_submit_request took.
    await db.commit()
    return request


@router.get("/me/service-requests/summary", response_model=ServiceRequestSummary)
async def service_request_summary(
    current_user: User = Depends(require_role("provider")),
    db: AsyncSession = Depends(get_db),
):
    """Pending count, the limit and an active ban's end, for the form's states."""
    return await ServiceRequestService(db).pending_summary(current_user.id)


# SVC-439: the SP app's request tracker. The literal paths are declared before
# /{request_id}/..., and "summary" is above.


@router.get("/me/service-requests", response_model=list[SpServiceRequestListItem])
async def list_my_service_requests(
    current_user: User = Depends(require_role("provider")),
    db: AsyncSession = Depends(get_db),
):
    """The SP's requests, newest first, with the created / recommended service's
    name and whether it is still active, the SP's seen / dismissed / adopted
    marks and ``archived`` (adopted, or dismissed over 7 days ago)."""
    return await ServiceRequestService(db).list_for_sp(current_user.id)


@router.post("/me/service-requests/seen", response_model=ServiceRequestSeenResponse)
async def mark_my_service_requests_seen(
    current_user: User = Depends(require_role("provider")),
    db: AsyncSession = Depends(get_db),
):
    """Mark every resolved request as seen (the tracker opened). Idempotent."""
    unseen = await ServiceRequestService(db).mark_seen(current_user.id)
    await db.commit()
    return ServiceRequestSeenResponse(unseen_resolved_count=unseen)


@router.post("/me/service-requests/{request_id}/dismiss", response_model=SpServiceRequestListItem)
async def dismiss_my_service_request(
    request_id: UUID,
    current_user: User = Depends(require_role("provider")),
    db: AsyncSession = Depends(get_db),
):
    """Dismiss a resolved request; it moves to Archived 7 days later. A repeat
    keeps the first time. 404 ``SERVICE_REQUEST_NOT_FOUND``, 409
    ``SERVICE_REQUEST_NOT_RESOLVED``."""
    item = await ServiceRequestService(db).dismiss(current_user.id, request_id)
    await db.commit()
    return item


@router.post(
    "/me/service-requests/{request_id}/adopt-recommendation",
    response_model=ServiceRequestAdoptResponse,
)
async def adopt_service_request_recommendation(
    request_id: UUID,
    current_user: User = Depends(require_role("provider")),
    db: AsyncSession = Depends(get_db),
):
    """Add the admin's suggested service to the SP's services (KYC not needed),
    with no price. The request's status is unchanged. 404
    ``SERVICE_REQUEST_NOT_FOUND``, 409 ``SERVICE_REQUEST_NOT_RECOMMENDATION`` /
    ``SERVICE_REQUEST_ALREADY_ADOPTED``, 422 ``RECOMMENDED_SERVICE_INACTIVE``."""
    service_id = await ServiceRequestService(db).adopt_recommendation(current_user.id, request_id)
    await db.commit()
    return ServiceRequestAdoptResponse(service_id=service_id)


# ---------------------------------------------------------------------------
# The SP's own prices per variant (SVC-412)
# ---------------------------------------------------------------------------


@router.get("/me/pricing", response_model=SpPricingResponse)
async def get_my_pricing(
    current_user: User = Depends(require_role("provider")),
    db: AsyncSession = Depends(get_db),
):
    """The SP's price, on/off, recommended range and take-home for every active
    variant of every active service it subscribes to."""
    return await SpPricingService(db).list_pricing(current_user.id)


@router.patch("/me/pricing/{variant_id}", response_model=SpVariantPricingUpdateResponse)
async def set_my_price(
    variant_id: UUID,
    request: SpPriceUpdate,
    current_user: User = Depends(require_role("provider")),
    db: AsyncSession = Depends(get_db),
):
    """Set the SP's price for one variant, switch it on or off, or both. A price
    outside the recommended range is saved and flagged, never refused."""
    return await SpPricingService(db).set_price(
        current_user.id,
        variant_id,
        price_amount=request.price_amount,
        is_active=request.is_active,
    )


@router.get("/me/market-insights", response_model=MarketInsightsResponse)
async def get_my_market_insights(
    service_variant_id: UUID,
    current_user: User = Depends(require_role("provider")),
    db: AsyncSession = Depends(get_db),
    redis: AsyncRedis = Depends(get_redis),
):
    """Where the SP's price for one variant sits among the SPs whose areas
    overlap its own (SVC-413): aggregates only, none below 3 SPs. The SP's own
    price is always fresh; the others' can be up to an hour old."""
    return await MarketInsightsService(db, redis).get_insights(current_user.id, service_variant_id)


# ---------------------------------------------------------------------------
# KYC submission (SC-31)
# ---------------------------------------------------------------------------


@router.post(
    "/me/kyc",
    status_code=status.HTTP_201_CREATED,
    response_model=KYCSubmissionResponse,
)
async def submit_kyc(
    aadhaar_front: UploadFile = File(..., description="Aadhaar front image"),
    aadhaar_back: UploadFile = File(..., description="Aadhaar back image"),
    selfie: UploadFile = File(..., description="Live selfie"),
    current_user: User = Depends(require_role("provider")),
    db: AsyncSession = Depends(get_db),
):
    """Upload KYC documents. Sets the profile's kyc_status to SUBMITTED."""
    front_bytes, front_ct, front_ext = await read_image_upload(aadhaar_front, "aadhaar_front")
    back_bytes, back_ct, back_ext = await read_image_upload(aadhaar_back, "aadhaar_back")
    selfie_bytes, selfie_ct, selfie_ext = await read_image_upload(selfie, "selfie")

    profile = await ProviderService(db).submit_kyc(
        user_id=current_user.id,
        aadhaar_front_bytes=front_bytes,
        aadhaar_front_content_type=front_ct,
        aadhaar_front_ext=front_ext,
        aadhaar_back_bytes=back_bytes,
        aadhaar_back_content_type=back_ct,
        aadhaar_back_ext=back_ext,
        selfie_bytes=selfie_bytes,
        selfie_content_type=selfie_ct,
        selfie_ext=selfie_ext,
    )
    return profile


# ---------------------------------------------------------------------------
# SP team management (SVC-320, Phase B PR 1)
# ---------------------------------------------------------------------------


@router.post(
    "/me/team/invites",
    status_code=status.HTTP_201_CREATED,
    response_model=TeamInviteResponse,
    dependencies=[Depends(rate_limit("team_invite_create", max_requests=5))],
)
async def create_team_invite(
    request: TeamInviteCreate,
    current_user: User = Depends(require_role("provider")),
    db: AsyncSession = Depends(get_db),
):
    """Invite a phone number to join my team as a Pro, by SMS.

    403 ``INVITER_PAYOUT_KYC_INCOMPLETE`` until my KYC is verified (SVC-327):
    team earnings are paid to me. 5 per hour. The link is single-use and lasts 7
    days. Until the DLT template is approved (SVC-328) the SMS is only logged as
    ``[MOCK INVITE]``; the response carries the link either way.
    """
    return await TeamService(db).create_invite(current_user, request.invitee_phone)


@router.get("/me/team/invites", response_model=list[TeamInviteResponse])
async def list_team_invites(
    current_user: User = Depends(require_role("provider")),
    db: AsyncSession = Depends(get_db),
):
    """Every invite I've sent, newest first, with its status (PENDING, ACCEPTED,
    REVOKED or EXPIRED). Pending ones carry the code, so the app can re-show or
    revoke them after a reload."""
    return await TeamService(db).list_invites(current_user.id)


@router.post("/me/team/invites/{invite_id}/revoke", response_model=TeamInviteResponse)
async def revoke_team_invite(
    invite_id: UUID,
    current_user: User = Depends(require_role("provider")),
    db: AsyncSession = Depends(get_db),
):
    """Cancel a pending invite. 409 once it's accepted, revoked or expired."""
    return await TeamService(db).revoke_invite(current_user.id, invite_id)


@router.get("/me/team", response_model=list[ProfessionalResponse])
async def list_my_team(
    booking_id: UUID | None = Query(
        None, description="Re-pick list for this booking: leaves out Pros who declined it"
    ),
    current_user: User = Depends(require_role("provider")),
    db: AsyncSession = Depends(get_db),
):
    """Active Pros under my SP, my own Pro-for-self (``is_self``) first.

    With ``booking_id``, Pros who declined that booking are left out (SVC-361).
    A booking that isn't mine hides nobody: same list, no error.
    """
    return await TeamService(db).list_team(current_user.id, booking_id=booking_id)


@router.delete("/me/team/{pro_id}", response_model=RemoveProResponse)
async def remove_team_member(
    pro_id: UUID,
    current_user: User = Depends(require_role("provider")),
    db: AsyncSession = Depends(get_db),
):
    """Remove a Pro from my team (soft: the row is kept for past bookings).

    400 ``CANNOT_REMOVE_SELF`` for my own Pro-for-self; to stop taking jobs
    myself, use ``PATCH /me/self-pro``. ``self_reenabled`` is true when this
    removed my last other Pro while I had switched that off, so it was turned
    back on (SVC-326). Was a 204 with no body before SVC-326.
    """
    self_reenabled = await TeamService(db).remove_pro(current_user.id, pro_id)
    return RemoveProResponse(self_reenabled=self_reenabled)


def _self_pro_response(pro, team_has_assignable_pro: bool) -> SelfProResponse:
    return SelfProResponse(
        professional_id=pro.id,
        accepts_direct_jobs=pro.accepts_direct_jobs,
        team_has_assignable_pro=team_has_assignable_pro,
    )


@router.get("/me/self-pro", response_model=SelfProResponse)
async def get_self_pro(
    current_user: User = Depends(require_role("provider")),
    db: AsyncSession = Depends(get_db),
):
    """Whether I take jobs myself, and whether anyone on my team could take one
    right now (SVC-326)."""
    return _self_pro_response(*await TeamService(db).get_self_pro(current_user.id))


@router.patch(
    "/me/self-pro",
    response_model=SelfProResponse,
    responses={
        409: {
            "description": "NO_TEAM_TO_DISPATCH: switching off needs at least one other "
            "active Pro on my team"
        }
    },
)
async def update_self_pro(
    request: SelfProUpdate,
    current_user: User = Depends(require_role("provider")),
    db: AsyncSession = Depends(get_db),
):
    """Switch taking jobs myself on or off, while my team keeps working (SVC-326).

    Off: I'm broadcast to only while a team Pro could be assigned the job, a
    plain accept and assigning myself answer 409 ``SELF_NOT_TAKING_JOBS``, and
    the pick list flags my row. Bookings already on me are unaffected. I stay
    "online" to receive and dispatch.
    """
    return _self_pro_response(
        *await TeamService(db).set_accepts_direct_jobs(current_user.id, request.accepts_direct_jobs)
    )


@router.post(
    "/me/accept-invite",
    response_model=ProfessionalResponse,
    # Per user, so per phone. This is what makes a 6-digit code safe: 10 guesses
    # an hour against a code that only works from the invited phone.
    dependencies=[Depends(rate_limit("team_invite_accept", max_requests=10))],
    responses={
        403: {
            "description": "PROVIDER_CANNOT_JOIN_TEAM: a service provider account can't join a team"
        }
    },
)
async def accept_team_invite(
    request: AcceptInviteRequest,
    # Customers only, but "provider" stays here on purpose (SVC-556): the service
    # refuses them with a code the app can read, where require_role's own 403
    # has none. The code only works from the invited phone.
    current_user: User = Depends(require_role("consumer", "provider")),
    db: AsyncSession = Depends(get_db),
):
    """Join the inviting SP's team with the 6-digit code from the SMS. Returns
    my new (or reactivated) Pro row.

    Customer accounts only: a service provider gets 403
    ``PROVIDER_CANNOT_JOIN_TEAM``, whatever the code.

    The code is matched together with my phone. 404 if it isn't one of my
    invites (including someone else's valid code); 410 if it was mine but is
    used, revoked or expired; 400 ``ALREADY_PRO_ELSEWHERE`` while I'm an active
    Pro under another SP; 409 already on this team. 10 attempts an hour.
    """
    return await TeamService(db).accept_invite(current_user, request.token)
