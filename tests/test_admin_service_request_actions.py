"""SVC-442: reject, reject-with-recommendation, and the picker's catalog search.

Real Postgres with pg_trgm. The routes commit, and other files commit rows, so
every test makes its own SP (the spam check counts per SP), reads audit rows by
its own target id, and filters search results to its own service ids. Search
names use made-up words so other files' "Window cleaning" rows can't crowd a
limit.
"""

import random
import string
import uuid
from datetime import UTC, datetime, timedelta
from unittest.mock import patch

import pytest
from sqlalchemy import func, select

from app.models.admin_action import ADMIN_ACTION_TARGET_TYPES, ADMIN_ACTIONS, AdminAction
from app.models.service_request import ServiceRequest, ServiceRequestStatus
from app.models.sp_request_ban import SpRequestBan
from app.models.user import AdminRole
from app.services.admin_service_request_actions import SERVICE_SEARCH_MIN_SCORE
from app.services.service_request_service import BAN_DAYS, ServiceRequestService
from tests.test_admin_console_auth import _admin, _session
from tests.test_admin_service_requests import (
    REVIEWED_DESCRIPTION,
    REVIEWED_NAME,
    _category,
    _request,
    _service,
    _sp,
    _tag,
)

A = "/api/v1/admin/service-requests"
REJECT = "reject"
RECOMMEND = "reject-with-recommendation"
RESOLVED = [
    ServiceRequestStatus.APPROVED,
    ServiceRequestStatus.REJECTED_WITH_REASON,
    ServiceRequestStatus.REJECTED_WITH_RECOMMENDATION,
]


async def _setup(db):
    """An admin first (``_admin`` commits), then an SP with one PENDING request."""
    admin = await _admin(db)
    sp, category = await _sp(db), await _category(db)
    request = await _request(db, sp, category, REVIEWED_NAME, description=REVIEWED_DESCRIPTION)
    return admin, sp, category, request


async def _reread(db, request_id) -> ServiceRequest:
    return await db.scalar(
        select(ServiceRequest)
        .where(ServiceRequest.id == request_id)
        .execution_options(populate_existing=True)
    )


async def _audit_rows(db, target_id) -> list[AdminAction]:
    rows = await db.execute(select(AdminAction).where(AdminAction.target_id == str(target_id)))
    return list(rows.scalars().all())


async def _bans(db, sp_id) -> list[SpRequestBan]:
    rows = await db.execute(select(SpRequestBan).where(SpRequestBan.sp_id == sp_id))
    return list(rows.scalars().all())


async def _post(client, admin, request_id, kind, body):
    return await client.post(f"{A}/{request_id}/{kind}", headers=_session(admin), json=body)


def _body(kind, service_id=None):
    if kind == REJECT:
        return {"reason": "We already list this"}
    return {"recommended_service_id": str(service_id)}


# -- reject with reason ---------------------------------------------------------


async def test_reject_stores_trimmed_reason_and_resolves(client, db_session):
    """FAILURE CAUGHT: the padded text stored as typed, resolved_by not set, or
    the status left PENDING."""
    admin, _, _, request = await _setup(db_session)

    r = await _post(client, admin, request.id, REJECT, {"reason": "  Too vague, add detail \n"})
    assert r.status_code == 200, r.text

    row = await _reread(db_session, request.id)
    assert row.status == ServiceRequestStatus.REJECTED_WITH_REASON.value
    assert row.rejection_reason == "Too vague, add detail"
    assert row.recommended_service_id is None
    assert row.resolved_by == admin.id
    assert row.resolved_at is not None


async def test_resolved_at_is_the_transactions_db_clock(client, db_session):
    """FAILURE CAUGHT: resolved_at taken from Python's clock. SVC-436's spam
    window compares it with Postgres now(), so they must be the same clock. The
    audit row's created_at is now() in the same transaction, so the two match
    exactly only if resolved_at came from the DB."""
    admin, _, _, request = await _setup(db_session)

    r = await _post(client, admin, request.id, REJECT, {"reason": "No"})
    assert r.status_code == 200, r.text

    row = await _reread(db_session, request.id)
    [audit] = await _audit_rows(db_session, request.id)
    assert row.resolved_at == audit.created_at
    assert r.json()["resolved_at"] is not None


async def test_reject_returns_resolved_detail_without_similar_lists(client, db_session):
    """FAILURE CAUGHT: the route returning the pre-change detail (PENDING, similar
    lists filled), so the console would show a stale request after acting."""
    admin, _, category, request = await _setup(db_session)
    # Something the PENDING detail would list as similar.
    await _service(db_session, category, "Window & glass cleaning")
    await db_session.commit()

    r = await _post(client, admin, request.id, REJECT, {"reason": "Use the existing one"})
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["id"] == str(request.id)
    assert body["status"] == "REJECTED_WITH_REASON"
    assert body["rejection_reason"] == "Use the existing one"
    assert (body["similar_services"], body["similar_pending"]) == ([], [])


# -- reject with recommendation -------------------------------------------------


async def test_recommend_stores_service_and_returns_its_name(client, db_session):
    """FAILURE CAUGHT: the service id not saved, a reason written instead, or the
    response missing the recommended name the console shows."""
    admin, _, category, request = await _setup(db_session)
    service = await _service(db_session, category, f"Window & glass cleaning {_tag()}")
    await db_session.commit()

    r = await _post(client, admin, request.id, RECOMMEND, _body(RECOMMEND, service.id))
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["status"] == "REJECTED_WITH_RECOMMENDATION"
    assert body["recommended_service_id"] == str(service.id)
    assert body["recommended_service_name"] == service.name
    assert body["rejection_reason"] is None
    assert (body["similar_services"], body["similar_pending"]) == ([], [])

    row = await _reread(db_session, request.id)
    assert row.status == ServiceRequestStatus.REJECTED_WITH_RECOMMENDATION.value
    assert row.recommended_service_id == service.id
    assert row.rejection_reason is None
    assert row.resolved_by == admin.id
    assert row.resolved_at is not None


@pytest.mark.parametrize("active", [False, None], ids=["inactive", "unknown"])
async def test_recommend_unknown_or_inactive_service_is_422(client, db_session, active):
    """FAILURE CAUGHT: recommending a deactivated or made-up service, which the
    SP's "use this instead" (SVC-439) would then fail on. Nothing is written."""
    admin, sp, category, request = await _setup(db_session)
    if active is None:
        service_id = uuid.uuid4()
    else:
        service = await _service(db_session, category, f"Old service {_tag()}")
        service.is_active = False
        await db_session.commit()
        service_id = service.id

    r = await _post(client, admin, request.id, RECOMMEND, _body(RECOMMEND, service_id))
    assert r.status_code == 422, r.text
    assert r.json()["code"] == "RECOMMENDED_SERVICE_INVALID"
    row = await _reread(db_session, request.id)
    assert (row.status, row.recommended_service_id, row.resolved_at) == ("PENDING", None, None)
    assert await _audit_rows(db_session, request.id) == []


# -- refusals -------------------------------------------------------------------


@pytest.mark.parametrize("kind", [REJECT, RECOMMEND])
@pytest.mark.parametrize("current", RESOLVED, ids=lambda s: s.value)
async def test_both_actions_409_on_a_resolved_request_and_leave_it_unchanged(
    client, db_session, kind, current
):
    """FAILURE CAUGHT: the PENDING guard missing on one route or one status, so a
    second admin overwrites the first admin's resolution. The 409 names the
    current status so the console can say what happened."""
    admin = await _admin(db_session)
    sp, category = await _sp(db_session), await _category(db_session)
    first = datetime(2026, 11, 20, 9, 0, tzinfo=UTC)
    request = await _request(
        db_session, sp, category, status=current, resolved_at=first, rejection_reason="earlier"
    )
    service = await _service(db_session, category, f"Some service {_tag()}")
    await db_session.commit()

    r = await _post(client, admin, request.id, kind, _body(kind, service.id))
    assert r.status_code == 409, r.text
    assert r.json()["code"] == "SERVICE_REQUEST_NOT_PENDING"
    assert r.json()["details"] == {"status": current.value}

    row = await _reread(db_session, request.id)
    assert (row.status, row.rejection_reason, row.recommended_service_id) == (
        current.value,
        "earlier",
        None,
    )
    assert (row.resolved_at, row.resolved_by) == (first, None)


@pytest.mark.parametrize("kind", [REJECT, RECOMMEND])
async def test_both_actions_404_for_an_unknown_request(client, db_session, kind):
    """FAILURE CAUGHT: a missing row crashing with a 500 (None.status) instead of
    the queue's 404 code."""
    admin = await _admin(db_session)
    category = await _category(db_session)
    service = await _service(db_session, category, f"Some service {_tag()}")
    await db_session.commit()

    r = await _post(client, admin, uuid.uuid4(), kind, _body(kind, service.id))
    assert r.status_code == 404, r.text
    assert r.json()["code"] == "SERVICE_REQUEST_NOT_FOUND"


@pytest.mark.parametrize(
    "reason", ["", "   ", "\n\t ", "x" * 501], ids=["empty", "spaces", "whitespace", "501"]
)
async def test_reject_refuses_a_blank_or_too_long_reason(client, db_session, reason):
    """FAILURE CAUGHT: a whitespace-only reason accepted (the other admin reason
    schemas accept "   "), so the SP is shown a blank rejection."""
    admin, _, _, request = await _setup(db_session)

    r = await _post(client, admin, request.id, REJECT, {"reason": reason})
    assert r.status_code == 422, r.text
    assert (await _reread(db_session, request.id)).status == "PENDING"


async def test_reject_trims_before_the_length_check(client, db_session):
    """FAILURE CAUGHT: the 500 limit counted on the untrimmed text, so a pasted
    reason with a trailing newline is refused though the FE's check passed it."""
    admin, _, _, request = await _setup(db_session)

    r = await _post(client, admin, request.id, REJECT, {"reason": "  " + "x" * 500 + "\n"})
    assert r.status_code == 200, r.text
    assert (await _reread(db_session, request.id)).rejection_reason == "x" * 500


async def test_refused_actions_write_no_audit_row_and_no_ban(client, db_session):
    """FAILURE CAUGHT: the spam check or the audit running before the guards, so
    a 409 or a 422 leaves a ban or an audit row behind. The SP sits one rejection
    short of a ban, so a stray spam check would ban them."""
    admin = await _admin(db_session)
    sp, category = await _sp(db_session), await _category(db_session)
    for _ in range(4):
        await _request(
            db_session,
            sp,
            category,
            status=ServiceRequestStatus.REJECTED_WITH_REASON,
            resolved_at=datetime.now(UTC) - timedelta(days=1),
        )
    resolved = await _request(
        db_session,
        sp,
        category,
        status=ServiceRequestStatus.APPROVED,
        resolved_at=datetime.now(UTC),
    )
    pending = await _request(db_session, sp, category)
    inactive = await _service(db_session, category, f"Old {_tag()}")
    inactive.is_active = False
    await db_session.commit()

    refused = [
        (resolved.id, REJECT, {"reason": "late"}, 409),
        (resolved.id, RECOMMEND, {"recommended_service_id": str(inactive.id)}, 409),
        (pending.id, RECOMMEND, {"recommended_service_id": str(inactive.id)}, 422),
        (pending.id, REJECT, {"reason": "   "}, 422),
    ]
    for request_id, kind, body, expected in refused:
        r = await _post(client, admin, request_id, kind, body)
        assert r.status_code == expected, (kind, r.text)

    assert await _audit_rows(db_session, resolved.id) == []
    assert await _audit_rows(db_session, pending.id) == []
    assert await _bans(db_session, sp.id) == []


# -- spam check and audit -------------------------------------------------------


async def _sp_one_short_of_a_ban(db, category):
    """4 resolved, all plainly rejected: the next rejection of either kind makes
    at least 4 of 5 (> 70%), a ban. Plain, because recommendations don't count
    toward a ban (SVC-508)."""
    sp = await _sp(db)
    for _ in range(4):
        await _request(
            db,
            sp,
            category,
            status=ServiceRequestStatus.REJECTED_WITH_REASON,
            resolved_at=datetime.now(UTC) - timedelta(days=1),
        )
    return sp


@pytest.mark.parametrize("kind", [REJECT, RECOMMEND])
async def test_rejection_crossing_the_spam_threshold_bans_and_audits_it(client, db_session, kind):
    """FAILURE CAUGHT: the spam check wired into only one rejection kind (both
    run it; since SVC-508 a recommendation counts as resolved, not rejected, and
    4 of 5 still bans), or the ban not reaching the audit row's details."""
    admin = await _admin(db_session)
    category = await _category(db_session)
    sp = await _sp_one_short_of_a_ban(db_session, category)
    request = await _request(db_session, sp, category)
    service = await _service(db_session, category, f"Some service {_tag()}")
    await db_session.commit()

    r = await _post(client, admin, request.id, kind, _body(kind, service.id))
    assert r.status_code == 200, r.text

    [ban] = await _bans(db_session, sp.id)
    row = await _reread(db_session, request.id)
    assert ban.banned_until == row.resolved_at + timedelta(days=BAN_DAYS)
    [audit] = await _audit_rows(db_session, request.id)
    assert audit.details == {
        "ban": {"banned_until": ban.banned_until.isoformat(), "reason": ban.reason}
    }


async def test_rejection_below_the_threshold_records_no_ban(client, db_session):
    """FAILURE CAUGHT: a ban firing early, or details carrying {"ban": null}
    instead of {} when there's none."""
    admin = await _admin(db_session)
    sp, category = await _sp(db_session), await _category(db_session)
    for _ in range(3):  # 4 resolved after this one: under the 5 minimum.
        await _request(
            db_session,
            sp,
            category,
            status=ServiceRequestStatus.REJECTED_WITH_REASON,
            resolved_at=datetime.now(UTC) - timedelta(days=1),
        )
    request = await _request(db_session, sp, category)
    await db_session.commit()

    r = await _post(client, admin, request.id, REJECT, {"reason": "No"})
    assert r.status_code == 200, r.text
    assert await _bans(db_session, sp.id) == []
    [audit] = await _audit_rows(db_session, request.id)
    assert audit.details == {}


@pytest.mark.parametrize("kind", [REJECT, RECOMMEND])
async def test_audit_row_names_the_request_sp_and_both_states(client, db_session, kind):
    """FAILURE CAUGHT: a wrong action or target name (the audit screen filters on
    them), sp_user_id missing (the SP's history would lose the row), or
    before/after not PENDING → resolved."""
    admin, sp, category, request = await _setup(db_session)
    service = await _service(db_session, category, f"Some service {_tag()}")
    await db_session.commit()

    r = await _post(client, admin, request.id, kind, _body(kind, service.id))
    assert r.status_code == 200, r.text

    [audit] = await _audit_rows(db_session, request.id)
    expected_action = (
        "service_request.reject" if kind == REJECT else "service_request.reject_recommend"
    )
    assert (audit.action, audit.target_type, audit.admin_user_id, audit.sp_user_id) == (
        expected_action,
        "service_request",
        admin.id,
        sp.id,
    )
    assert audit.action in ADMIN_ACTIONS
    assert audit.target_type in ADMIN_ACTION_TARGET_TYPES
    assert audit.reason == ("We already list this" if kind == REJECT else None)
    assert audit.before_json == {
        "status": "PENDING",
        "rejection_reason": None,
        "recommended_service_id": None,
        "created_service_id": None,
        "resolved_by": None,
        "resolved_at": None,
    }
    after = audit.after_json
    assert after["status"] == r.json()["status"]
    assert after["resolved_by"] == str(admin.id)
    assert after["resolved_at"] is not None
    if kind == REJECT:
        assert (after["rejection_reason"], after["recommended_service_id"]) == (
            "We already list this",
            None,
        )
    else:
        assert (after["rejection_reason"], after["recommended_service_id"]) == (
            None,
            str(service.id),
        )


# -- catalog search for the picker ----------------------------------------------


async def _search(client, admin, q, **params) -> list[dict]:
    r = await client.get(f"{A}/service-search", headers=_session(admin), params={"q": q, **params})
    assert r.status_code == 200, r.text
    return r.json()


def _word() -> str:
    """A made-up 8-letter word, new per test, so no row left by an earlier run (or
    another file) can match it. Letters only: digits would change the trigrams."""
    return "".join(random.choices(string.ascii_lowercase, k=8))


def _ids(hits: list[dict], *services) -> list[str]:
    mine = {str(s.id) for s in services}
    return [h["service_id"] for h in hits if h["service_id"] in mine]


async def test_word_similarity_scores_a_typed_prefix_above_the_cutoff(db_session):
    """FAILURE CAUGHT: the threshold raised, or the function swapped to
    similarity(), so typing "win" stops finding Window cleaning (the ticket's own
    example). Pinned on the measured numbers, not through the route, because
    other files commit many "Window cleaning" rows that would crowd a limit."""
    word, plain = (
        await db_session.execute(
            select(
                func.word_similarity("win", "Window cleaning"),
                func.similarity("win", "Window cleaning"),
            )
        )
    ).one()
    assert word >= SERVICE_SEARCH_MIN_SCORE > plain


async def test_search_finds_a_service_by_the_prefix_of_one_word(client, db_session):
    """FAILURE CAUGHT: the search using similarity(), which scores a short prefix
    of one word in a longer name below the cut-off, so search-as-you-type finds
    nothing until the admin has typed most of the name."""
    admin = await _admin(db_session)
    category = await _category(db_session)
    word = _word()
    service = await _service(db_session, category, f"{word.title()} deep care", "649.00")
    await db_session.commit()

    hits = await _search(client, admin, word[:4], limit=50)
    assert _ids(hits, service) == [str(service.id)]
    [hit] = [h for h in hits if h["service_id"] == str(service.id)]
    assert hit == {
        "service_id": str(service.id),
        "service_name": service.name,
        "category_name": category.name,
        "base_price": 649.0,
        "price_unit": "PER_VISIT",
    }


async def test_search_finds_a_service_despite_a_typo(client, db_session):
    """FAILURE CAUGHT: a stricter match (ILIKE, or a higher threshold) that drops
    a one-letter typo, which admins make while typing fast."""
    admin = await _admin(db_session)
    category = await _category(db_session)
    word = _word()
    service = await _service(db_session, category, f"{word.title()} polish")
    await db_session.commit()

    typo = word[:5] + word[6:]  # one letter dropped
    assert _ids(await _search(client, admin, typo, limit=50), service) == [str(service.id)]


async def test_search_leaves_out_inactive_services(client, db_session):
    """FAILURE CAUGHT: the is_active filter dropped, so an admin recommends a
    service the SP can't take up."""
    admin = await _admin(db_session)
    category = await _category(db_session)
    word = _word()
    active = await _service(db_session, category, f"{word.title()} active")
    inactive = await _service(db_session, category, f"{word.title()} retired")
    inactive.is_active = False
    await db_session.commit()

    hits = await _search(client, admin, word, limit=50)
    assert _ids(hits, active, inactive) == [str(active.id)]


@pytest.mark.parametrize("q", ["", " ", "z", "  z  "])
async def test_search_under_two_characters_returns_nothing(client, db_session, q):
    """FAILURE CAUGHT: the trim or the minimum missing, so one keystroke floods the
    picker with weak matches."""
    admin = await _admin(db_session)
    category = await _category(db_session)
    await _service(db_session, category, f"Z {_tag()}")
    await db_session.commit()

    assert await _search(client, admin, q) == []


async def test_search_orders_by_score_then_name_and_respects_the_limit(client, db_session):
    """FAILURE CAUGHT: ties ordered at random, so the list reshuffles between
    keystrokes, or the limit ignored."""
    admin = await _admin(db_session)
    category = await _category(db_session)
    word = _word()
    # Two exact-word matches (a tie on 1.0, so by name), then a plural (loses one
    # trigram of 9), then a one-letter change near the end (loses two).
    swapped = "a" if word[6] != "a" else "b"
    exact_b = await _service(db_session, category, f"{word.title()} b")
    exact_a = await _service(db_session, category, f"{word.title()} a")
    plural = await _service(db_session, category, f"{word.title()}s")
    typo = await _service(db_session, category, (word[:6] + swapped + word[7]).title())
    await db_session.commit()

    hits = await _search(client, admin, word, limit=50)
    mine = _ids(hits, exact_a, exact_b, plural, typo)
    assert mine == [str(exact_a.id), str(exact_b.id), str(plural.id), str(typo.id)]
    # Only this test's rows match the word, so the limit cuts exactly these.
    assert len(hits) == 4

    top_two = await _search(client, admin, word, limit=2)
    assert [h["service_id"] for h in top_two] == mine[:2]


@pytest.mark.parametrize(
    "params",
    [{"q": "ab", "limit": 0}, {"q": "ab", "limit": 51}, {"q": "a" * 101}],
    ids=["limit-0", "limit-51", "q-101"],
)
async def test_search_out_of_range_params_are_422(client, db_session, params):
    """FAILURE CAUGHT: an unbounded limit or query letting one request make
    Postgres score every service against megabytes of text."""
    admin = await _admin(db_session, AdminRole.OPS)
    r = await client.get(f"{A}/service-search", headers=_session(admin), params=params)
    assert r.status_code == 422


def test_every_audit_action_and_target_type_fits_its_column():
    """FAILURE CAUGHT: a new action or target name longer than its column. The
    insert then fails at runtime with a truncation error, after the admin's change
    has already been flushed (SVC-442's first name was 42 characters for a
    String(40)). Read from the model, so widening a column needs no edit here."""
    action_max = AdminAction.__table__.c.action.type.length
    target_max = AdminAction.__table__.c.target_type.type.length
    assert [a for a in ADMIN_ACTIONS if len(a) > action_max] == []
    assert [t for t in ADMIN_ACTION_TARGET_TYPES if len(t) > target_max] == []


# -- clear ban (SVC-508) --------------------------------------------------------

REFRESH = "app.tasks.analytics_tasks.refresh_analytics_views.delay"


async def _banned_sp(db, *, days_left: int = 20, cleared: bool = False):
    sp = await _sp(db)
    now = await db.scalar(select(func.now()))
    ban = SpRequestBan(
        sp_id=sp.id,
        banned_until=now + timedelta(days=days_left),
        reason="Spam detection: 5 of 5 resolved requests rejected",
        cleared_at=now if cleared else None,
    )
    db.add(ban)
    await db.flush()
    return sp, ban


async def _clear(client, admin, sp_id):
    """``admin`` is the admin, or headers already built from one."""
    headers = admin if isinstance(admin, dict) else _session(admin)
    with patch(REFRESH) as refresh:
        r = await client.post(f"{A}/sps/{sp_id}/clear-ban", headers=headers)
    return r, refresh


async def _reread_ban(db, ban_id) -> SpRequestBan:
    return await db.scalar(
        select(SpRequestBan)
        .where(SpRequestBan.id == ban_id)
        .execution_options(populate_existing=True)
    )


async def test_clear_ban_ends_the_active_ban_and_lets_the_sp_submit(client, db_session):
    """FAILURE CAUGHT: the route doesn't write cleared_at / cleared_by, or writes
    them while the submit check still refuses the SP (the ban the admin
    "cleared" goes on for 30 days)."""
    admin = await _admin(db_session)
    admin_id, headers = admin.id, _session(admin)
    sp, ban = await _banned_sp(db_session)
    sp_id, ban_id = sp.id, ban.id
    await db_session.commit()
    assert (await ServiceRequestService(db_session).can_sp_submit_request(sp_id)).allowed is False
    await db_session.rollback()  # drop the check's row lock before the route locks it

    r, _ = await _clear(client, headers, sp_id)

    assert r.status_code == 200, r.text
    body = r.json()
    saved = await _reread_ban(db_session, ban_id)
    assert saved.cleared_at is not None and saved.cleared_by == admin_id
    assert body["ban_id"] == str(ban_id) and body["cleared_by"] == str(admin_id)
    assert body["sp_user_id"] == str(sp_id)
    assert (await ServiceRequestService(db_session).can_sp_submit_request(sp_id)).allowed is True


@pytest.mark.parametrize("state", ["never", "expired", "cleared"])
async def test_clear_ban_without_an_active_ban_is_409_and_writes_nothing(client, db_session, state):
    """FAILURE CAUGHT: a 200 and an audit row for an SP who isn't banned (never
    banned, expired, or already cleared: a double click), or an expired ban
    stamped cleared later than it really ended."""
    admin = await _admin(db_session)
    if state == "never":
        sp, ban = await _sp(db_session), None
    else:
        sp, ban = await _banned_sp(
            db_session, days_left=-1 if state == "expired" else 20, cleared=state == "cleared"
        )
    before = ban.cleared_at if ban else None
    await db_session.commit()

    r, refresh = await _clear(client, admin, sp.id)

    assert r.status_code == 409, r.text
    assert r.json()["code"] == "SP_BAN_NOT_ACTIVE"
    if ban:
        assert (await _reread_ban(db_session, ban.id)).cleared_at == before
        assert await _audit_rows(db_session, ban.id) == []
    refresh.assert_not_called()


async def test_clear_ban_for_a_non_sp_is_404(client, db_session):
    """FAILURE CAUGHT: an unknown or non-SP id answered with 409 or a 500."""
    admin = await _admin(db_session)
    r, _ = await _clear(client, admin, uuid.uuid4())
    assert r.status_code == 404, r.text
    assert r.json()["code"] == "PROVIDER_NOT_FOUND"


async def test_clear_ban_refused_for_support(client, db_session):
    """FAILURE CAUGHT: the admin + ops dependency left off the route, so support
    (read-only on service requests) can lift bans."""
    support = await _admin(db_session, AdminRole.SUPPORT)
    sp, ban = await _banned_sp(db_session)
    await db_session.commit()

    r, _ = await _clear(client, support, sp.id)

    assert r.status_code == 403, r.text
    assert (await _reread_ban(db_session, ban.id)).cleared_at is None


async def test_clear_ban_then_next_ban_counts_only_later_requests(client, db_session):
    """FAILURE CAUGHT: the route's clear time not being what the spam check's
    window reads (a Python clock, or cleared_at unset), so the 10 rejections
    behind the old ban re-ban the SP on their very next one."""
    admin = await _admin(db_session)
    sp, _ = await _banned_sp(db_session)
    category = await _category(db_session)
    for _ in range(10):
        await _request(
            db_session,
            sp,
            category,
            status=ServiceRequestStatus.REJECTED_WITH_REASON,
            resolved_at=datetime.now(UTC) - timedelta(days=1),
        )
    await db_session.commit()

    r, _ = await _clear(client, admin, sp.id)
    assert r.status_code == 200, r.text

    async def reject_one():
        await _request(
            db_session,
            sp,
            category,
            status=ServiceRequestStatus.REJECTED_WITH_REASON,
            resolved_at=await db_session.scalar(select(func.now())),
        )
        return await ServiceRequestService(db_session).trigger_spam_check_on_rejection(sp.id)

    for _ in range(4):
        assert await reject_one() is None  # 4 since the clear: under the 5 minimum
    ban = await reject_one()
    assert ban is not None
    assert ban.reason == "Spam detection: 5 of 5 resolved requests rejected"


async def test_clear_ban_enqueues_an_analytics_refresh_and_survives_a_broker_error(
    client, db_session
):
    """FAILURE CAUGHT: no refresh, so the dashboard's spam-flagged count stays
    stale for up to 15 min (a materialized view); or a broker error after the
    commit surfacing as a 500 for a clear that was saved."""
    admin = await _admin(db_session)
    sp, ban = await _banned_sp(db_session)
    other, other_ban = await _banned_sp(db_session)
    await db_session.commit()

    r, refresh = await _clear(client, admin, sp.id)
    assert r.status_code == 200, r.text
    refresh.assert_called_once_with()

    with patch(REFRESH, side_effect=ConnectionError("broker down")):
        r = await client.post(f"{A}/sps/{other.id}/clear-ban", headers=_session(admin))
    assert r.status_code == 200, r.text
    assert (await _reread_ban(db_session, other_ban.id)).cleared_at is not None


async def test_detail_shows_the_sps_active_ban_until_cleared(client, db_session):
    """FAILURE CAUGHT: the ban invisible to the admin (the E2E finding: nowhere
    in the console showed it), or still shown once cleared. The request detail
    and the SP page read one helper, so both are checked."""
    admin = await _admin(db_session)
    sp, ban = await _banned_sp(db_session)
    request = await _request(db_session, sp, await _category(db_session))
    await db_session.commit()
    headers = _session(admin)

    detail = (await client.get(f"{A}/{request.id}", headers=headers)).json()
    provider = (await client.get(f"/api/v1/admin/providers/{sp.id}", headers=headers)).json()
    expected = {"banned_until": ban.banned_until, "reason": ban.reason}
    for body in (detail["sp"], provider):
        got = body["active_ban"]
        assert datetime.fromisoformat(got["banned_until"]) == expected["banned_until"]
        assert got["reason"] == expected["reason"]

    r, _ = await _clear(client, admin, sp.id)
    assert r.status_code == 200, r.text

    detail = (await client.get(f"{A}/{request.id}", headers=headers)).json()
    provider = (await client.get(f"/api/v1/admin/providers/{sp.id}", headers=headers)).json()
    assert detail["sp"]["active_ban"] is None
    assert provider["active_ban"] is None
