"""SVC-443: /admin/analytics/service-requests math and its views.

Same isolation as SVC-432's tests, in a different year: the views aggregate the
whole database and other files commit rows, so every row here is dated 1998 (no
other file uses it) and read with a fixed clock (``NOW``), and assertions are on
1998 buckets or this test's own categories. Two numbers are global by nature:
spam-flagged is asserted as a change from a baseline read in the same
transaction, and the queue comparison uses the real ``as_of``, where both sides
read the same snapshot. Views are refreshed inside the test's transaction, and
the teardown rollback takes the refresh back too.
"""

import uuid
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal

import pytest

from app.analytics.service import AnalyticsService, refresh_views
from app.analytics.views import CURRENT_VIEWS, VIEWS_SERVICE_REQUESTS_V1, refresh_statements
from app.models.category import Category
from app.models.marketplace_event import MarketplaceEvent
from app.models.provider_profile import ProviderProfile
from app.models.service_request import ServiceRequest, ServiceRequestStatus
from app.models.sp_request_ban import SpRequestBan
from app.models.user import AdminRole
from app.services.admin_service_request_service import AdminServiceRequestService
from tests.factories.user_factory import UserFactory

# Wednesday 1998-07-01, 12:00 IST.
NOW = datetime(1998, 7, 1, 6, 30, tzinfo=UTC)
W1, W2, W3 = date(1998, 6, 15), date(1998, 6, 22), date(1998, 6, 29)  # weeks=3
IST = timedelta(hours=5, minutes=30)

P = ServiceRequestStatus.PENDING.value
A = ServiceRequestStatus.APPROVED.value
RR = ServiceRequestStatus.REJECTED_WITH_REASON.value
RC = ServiceRequestStatus.REJECTED_WITH_RECOMMENDATION.value


def _ist(y, m, d, hh=12, mm=0) -> datetime:
    """An IST wall-clock time as an aware UTC datetime."""
    return datetime(y, m, d, hh, mm, tzinfo=UTC) - IST


async def _sp(db, deleted: bool = False):
    user = await UserFactory.create(db, role="provider")
    db.add(ProviderProfile(user_id=user.id))
    if deleted:
        user.deleted_at = NOW
    await db.flush()
    return user


async def _category(db, parent: Category | None = None, name: str | None = None) -> Category:
    slug = f"svc443-{uuid.uuid4().hex[:10]}"
    cat = Category(
        name=name or slug, slug=slug, parent_id=parent.id if parent else None, is_active=True
    )
    db.add(cat)
    await db.flush()
    return cat


async def _request(db, sp, category, created_at, status=P, resolved_at=None) -> ServiceRequest:
    row = ServiceRequest(
        sp_id=sp.id,
        proposed_name=f"Proposal {uuid.uuid4().hex[:6]}",
        proposed_description="x",
        proposed_category_id=category.id,
        proposed_price=Decimal("100.00"),
        proposed_price_unit="PER_VISIT",
        status=status,
        resolved_at=resolved_at,
    )
    if created_at is not None:  # None: the column default, the transaction's now()
        row.created_at = created_at
    db.add(row)
    await db.flush()
    return row


async def _resolved(db, sp, category, resolved_at, hours, status=A) -> ServiceRequest:
    return await _request(
        db, sp, category, resolved_at - timedelta(hours=hours), status, resolved_at
    )


async def _submit_event(db, sp, at, shown_hits):
    db.add(
        MarketplaceEvent(
            event_id=uuid.uuid4(),
            name="service_request.submitted",
            sp_id=sp.id,
            user_id=sp.id,
            created_at=at,
            payload={"service_request_id": str(uuid.uuid4()), "shown_hits": shown_hits},
        )
    )
    await db.flush()


async def _read(db, weeks=3, now=NOW):
    await refresh_views(db)
    return await AnalyticsService(db).service_requests(weeks=weeks, now=now)


def _week(resp, ws):
    (w,) = [w for w in resp.weekly if w.week_start == ws]
    return w


# --- Pending -------------------------------------------------------------------


async def test_pending_counts_a_request_resolved_later_and_skips_deleted_sps(db_session):
    """FAILURE CAUGHT: pending read from today's status, so a request that was
    pending 30 days ago but resolved since drops out of "30 days ago"; or a
    deleted SP's request counted (the queue leaves it out)."""
    sp, gone = await _sp(db_session), await _sp(db_session, deleted=True)
    cat = await _category(db_session)
    month_ago = NOW - timedelta(days=30)
    # Pending 30 days ago, resolved since.
    await _request(db_session, sp, cat, month_ago - timedelta(days=5), A, NOW - timedelta(days=2))
    # Pending at both moments.
    await _request(db_session, sp, cat, month_ago - timedelta(days=1))
    # Created after the 30-days-ago moment: pending now only.
    await _request(db_session, sp, cat, NOW - timedelta(days=3))
    # Resolved before the 30-days-ago moment: pending at neither.
    await _request(db_session, sp, cat, month_ago - timedelta(days=9), RR, month_ago - timedelta(1))
    # A deleted SP's request: pending at both, but never counted.
    await _request(db_session, gone, cat, month_ago - timedelta(days=4))

    resp = await _read(db_session)

    assert resp.pending.current == 2
    assert resp.pending.thirty_days_ago == 2
    assert resp.pending.change == 0
    assert sum(w.created for w in resp.weekly) == 1  # the deleted SP's isn't in volume either


async def test_current_pending_equals_the_admin_queue_count(db_session):
    """FAILURE CAUGHT: the tile and the admin queue disagree at refresh time (a
    different deleted-SP rule, or ``<`` instead of ``<=`` against as_of), so ops
    see two different Pending numbers."""
    sp, gone = await _sp(db_session), await _sp(db_session, deleted=True)
    cat = await _category(db_session)
    # created_at = the transaction's now() = the refresh's as_of.
    await _request(db_session, sp, cat, None)
    await _request(db_session, gone, cat, None)
    await _request(db_session, sp, cat, datetime(1998, 1, 1, tzinfo=UTC), A, NOW)

    await refresh_views(db_session)
    resp = await AnalyticsService(db_session).service_requests(weeks=1)
    queue = await AdminServiceRequestService(db_session).count("pending")

    assert resp.pending.current == queue
    assert queue >= 1


# --- Volume --------------------------------------------------------------------


async def test_volume_buckets_by_ist_week(db_session):
    """FAILURE CAUGHT: weeks bucketed in UTC (or the cast misplaced), so a
    request created Monday 00:30 IST (Sunday 19:00 UTC) lands in the week
    before, or Sunday 23:30 IST in the week after."""
    sp = await _sp(db_session)
    cat = await _category(db_session)
    await _request(db_session, sp, cat, _ist(1998, 6, 28, 23, 30))  # Sunday -> W2
    await _request(db_session, sp, cat, _ist(1998, 6, 29, 0, 30))  # Monday -> W3
    await _request(db_session, sp, cat, _ist(1998, 6, 29, 9, 0))  # W3
    await _request(db_session, sp, cat, _ist(1998, 6, 10))  # before the window

    resp = await _read(db_session)

    assert [(w.week_start, w.created) for w in resp.weekly] == [(W1, 0), (W2, 1), (W3, 2)]
    assert resp.totals.created == 3


# --- Approval ------------------------------------------------------------------


async def test_approval_rate_and_breakdown_by_resolution_week(db_session):
    """FAILURE CAUGHT: approval bucketed by created week, a PENDING request in
    the denominator, or a week without resolutions shown as 0% instead of null."""
    sp = await _sp(db_session)
    cat = await _category(db_session)
    # Created in W1, resolved in W2: counts in W2.
    for status in (A, A, RR, RC):
        await _request(db_session, sp, cat, _ist(1998, 6, 16), status, _ist(1998, 6, 23))
    await _request(db_session, sp, cat, _ist(1998, 6, 16))  # still pending
    await _request(db_session, sp, cat, _ist(1998, 6, 30), RR, _ist(1998, 6, 30, 15))

    resp = await _read(db_session)

    w1, w2, w3 = (_week(resp, ws) for ws in (W1, W2, W3))
    assert (w1.resolved, w1.approval_rate) == (0, None)
    assert (w2.resolved, w2.approved, w2.rejected_with_reason) == (4, 2, 1)
    assert w2.rejected_with_recommendation == 1
    assert w2.approval_rate == 0.5
    assert (w3.resolved, w3.approved, w3.approval_rate) == (1, 0, 0.0)
    t = resp.totals
    assert (t.resolved, t.approved, t.rejected_with_reason) == (5, 2, 2)
    assert t.approval_rate == 0.4


async def test_approval_rate_is_null_with_no_resolutions(db_session):
    """FAILURE CAUGHT: a 0 denominator raises or reads as 0% on an empty window."""
    resp = await _read(db_session, weeks=1, now=datetime(1998, 3, 4, 6, 30, tzinfo=UTC))
    assert resp.totals.resolved == 0
    assert resp.totals.approval_rate is None
    assert resp.totals.p90_hours is None
    assert resp.weekly[0].approval_rate is None


# --- Time to resolution ---------------------------------------------------------


async def test_window_percentiles_come_from_the_requests_not_weekly_points(db_session):
    """FAILURE CAUGHT: the tile's p50/p90 averaged (or maxed) from the weekly
    percentiles. W2 = 1..10 h (p90 9.1), W3 = 40, 200 h (p90 184); over the
    window's 12 requests p90 is 37.0, which matches no combination of 9.1/184."""
    sp = await _sp(db_session)
    cat = await _category(db_session)
    for h in range(1, 11):
        await _resolved(db_session, sp, cat, _ist(1998, 6, 24), h)
    for h in (40, 200):
        await _resolved(db_session, sp, cat, _ist(1998, 6, 30), h)

    resp = await _read(db_session)

    w2, w3 = _week(resp, W2), _week(resp, W3)
    assert (w2.p50_hours, w2.p90_hours) == (5.5, 9.1)
    assert (w3.p50_hours, w3.p90_hours) == (120.0, 184.0)
    assert (resp.totals.p50_hours, resp.totals.p90_hours) == (6.5, 37.0)
    assert _week(resp, W1).p90_hours is None


# --- Top categories --------------------------------------------------------------


async def test_top_categories_order_limit_window_and_parent(db_session):
    """FAILURE CAUGHT: the ranking unordered or uncapped, requests from before
    the window counted, or the parent (tile) name wrong or missing; an L1
    category has no parent."""
    sp = await _sp(db_session)
    tile = await _category(db_session, name=f"svc443-tile-{uuid.uuid4().hex[:6]}")
    tag = uuid.uuid4().hex[:6]
    cats = [
        await _category(db_session, parent=tile if i == 0 else None, name=f"svc443-{tag}-c{i:02d}")
        for i in range(11)
    ]
    day = _ist(1998, 6, 24)
    for _ in range(3):
        await _request(db_session, sp, cats[0], day)
    for _ in range(2):
        await _request(db_session, sp, cats[5], day)
    for c in cats[1:5] + cats[6:]:
        await _request(db_session, sp, c, day)
    # Before the window: would put c10 at 2 and above the 1-count names.
    await _request(db_session, sp, cats[10], _ist(1998, 5, 1))

    resp = await _read(db_session)

    top = resp.top_categories
    assert len(top) == 10
    assert [(t.name, t.count) for t in top[:2]] == [(cats[0].name, 3), (cats[5].name, 2)]
    ones = [t.name for t in top[2:]]
    assert ones == sorted(ones) and cats[10].name not in ones
    assert top[0].parent_name == tile.name
    assert top[0].category_id == cats[0].id
    assert top[1].parent_name is None


# --- Spam-flagged ----------------------------------------------------------------


async def test_spam_flagged_counts_active_bans_once_per_sp(db_session):
    """FAILURE CAUGHT: a cleared or expired ban counted, one SP with two active
    bans counted twice, or a deleted SP's ban counted."""
    baseline = (await _read(db_session)).spam_flagged_sps
    twice, cleared, expired = await _sp(db_session), await _sp(db_session), await _sp(db_session)
    gone = await _sp(db_session, deleted=True)
    later = NOW + timedelta(days=5)
    db_session.add_all(
        [
            SpRequestBan(sp_id=twice.id, banned_until=later, reason="t"),
            SpRequestBan(sp_id=twice.id, banned_until=later + timedelta(days=1), reason="t"),
            SpRequestBan(sp_id=cleared.id, banned_until=later, reason="t", cleared_at=NOW),
            SpRequestBan(sp_id=expired.id, banned_until=NOW - timedelta(seconds=1), reason="t"),
            SpRequestBan(sp_id=gone.id, banned_until=later, reason="t"),
        ]
    )
    await db_session.flush()

    resp = await _read(db_session)

    assert resp.spam_flagged_sps == baseline + 1


# --- Similarity hit rate -------------------------------------------------------


async def test_hit_rate_counts_zero_hit_submits_and_is_null_without_events(db_session):
    """FAILURE CAUGHT: N leaves out submits with 0 hits (the rate reads 100%), a
    deleted SP's submit counted, or a week without submits shown as 0 not null."""
    sp, gone = await _sp(db_session), await _sp(db_session, deleted=True)
    await _submit_event(db_session, sp, _ist(1998, 6, 23), 3)
    await _submit_event(db_session, sp, _ist(1998, 6, 24), 1)
    await _submit_event(db_session, sp, _ist(1998, 6, 25), 0)
    await _submit_event(db_session, gone, _ist(1998, 6, 25), 2)

    resp = await _read(db_session)

    w2 = _week(resp, W2)
    assert (w2.submitted, w2.with_hits, w2.hit_rate) == (3, 2, 0.6667)
    assert (_week(resp, W3).submitted, _week(resp, W3).hit_rate) == (0, None)
    assert (resp.totals.submitted, resp.totals.with_hits) == (3, 2)


# --- Views, endpoint --------------------------------------------------------------


def test_refresh_statements_default_covers_every_view():
    """FAILURE CAUGHT: CURRENT_VIEWS reassigned below ``refresh_statements``, so
    its default argument binds to the 8 SVC-432 views and a default call skips
    the service request ones."""
    names = {v.name for v in VIEWS_SERVICE_REQUESTS_V1}
    assert len(CURRENT_VIEWS) == 11
    assert refresh_statements() == refresh_statements(CURRENT_VIEWS)
    assert all(any(n in stmt for stmt in refresh_statements()) for n in names)


async def _admin_headers(db, auth_headers, role):
    admin = await UserFactory.create(db, role="admin")
    admin.admin_role = AdminRole(role)
    await db.flush()
    return auth_headers(str(admin.id), "admin")


@pytest.mark.parametrize("role", ["admin", "ops"])
async def test_endpoint_as_of_is_the_views_refresh_time(client, db_session, auth_headers, role):
    """FAILURE CAUGHT: as_of taken from the clock instead of
    ``mv_analytics_meta.refreshed_at``, or ``weeks`` not passed through."""
    headers = await _admin_headers(db_session, auth_headers, role)
    await refresh_views(db_session)
    refreshed_at, _ = await AnalyticsService(db_session)._meta()

    resp = await client.get("/api/v1/admin/analytics/service-requests?weeks=4", headers=headers)

    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert datetime.fromisoformat(body["as_of"]) == refreshed_at
    assert len(body["weekly"]) == 4
    assert set(body) == {
        "as_of",
        "pending",
        "totals",
        "weekly",
        "top_categories",
        "spam_flagged_sps",
    }


async def test_support_is_403(client, db_session, auth_headers):
    headers = await _admin_headers(db_session, auth_headers, "support")
    resp = await client.get("/api/v1/admin/analytics/service-requests", headers=headers)
    assert resp.status_code == 403
