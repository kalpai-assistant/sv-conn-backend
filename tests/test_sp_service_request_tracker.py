"""SVC-439: the SP app's request tracker — list, seen, dismiss, adopt — and the
summary's unseen count.

Real Postgres. The routes commit; ``no_commit`` turns that into a flush, so each
test's rows roll back with the fixture. Every test makes its own SP, category and
services and asserts only on its own ids. The upsert plan (which failure each
test locks) is in the PR body.
"""

import uuid
from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import func, select

from app.models.provider_profile import KYCStatus, ProviderProfile
from app.models.provider_service import ProviderService as ProviderServiceModel
from app.models.service_request import ServiceRequest, ServiceRequestStatus
from app.models.sp_service_pricing import SpServicePricing
from tests.factories.user_factory import UserFactory
from tests.test_admin_service_requests import _category, _request, _service, _sp, _tag

URL = "/api/v1/providers/me/service-requests"
SUMMARY = f"{URL}/summary"
SEEN = f"{URL}/seen"
S = ServiceRequestStatus


@pytest.fixture
def no_commit(db_session, monkeypatch):
    """The route's commit becomes a flush, so the test's rows roll back."""
    monkeypatch.setattr(db_session, "commit", db_session.flush)


def _h(auth_headers, sp) -> dict:
    return auth_headers(str(sp.id), "provider")


async def _reread(db, request_id) -> ServiceRequest:
    return await db.scalar(
        select(ServiceRequest)
        .where(ServiceRequest.id == request_id)
        .execution_options(populate_existing=True)
    )


async def _subscriptions(db, sp, service) -> int:
    return await db.scalar(
        select(func.count())
        .select_from(ProviderServiceModel)
        .where(
            ProviderServiceModel.provider_id == sp.id,
            ProviderServiceModel.service_id == service.id,
        )
    )


async def _recommended(db, sp, *, active: bool = True, **fields):
    category = await _category(db)
    service = await _service(db, category, f"Suggested {_tag()}")
    service.is_active = active
    request = await _request(db, sp, category, status=S.REJECTED_WITH_RECOMMENDATION, **fields)
    request.recommended_service_id = service.id
    request.resolved_at = datetime.now(UTC)
    await db.flush()
    return request, service


# -- list -------------------------------------------------------------------------


async def test_list_is_callers_only_newest_first_with_service_names(
    client, db_session, auth_headers
):
    """FAILURE CAUGHT: the list missing its sp_id filter (another SP's requests
    leak), the order flipped, or the created / recommended names not joined."""
    sp, other = await _sp(db_session), await _sp(db_session)
    category = await _category(db_session)
    created = await _service(db_session, category, f"Created {_tag()}")
    suggested = await _service(db_session, category, f"Suggested {_tag()}")
    t0 = datetime(2026, 11, 1, tzinfo=UTC)
    old = await _request(
        db_session, sp, category, status=S.APPROVED, created_at=t0, created_service_id=created.id
    )
    new = await _request(
        db_session,
        sp,
        category,
        status=S.REJECTED_WITH_RECOMMENDATION,
        created_at=t0 + timedelta(days=1),
        recommended_service_id=suggested.id,
    )
    await _request(db_session, other, category)

    r = await client.get(URL, headers=_h(auth_headers, sp))

    assert r.status_code == 200, r.text
    rows = r.json()
    assert [row["id"] for row in rows] == [str(new.id), str(old.id)]
    assert rows[0]["recommended_service_name"] == suggested.name
    assert rows[0]["recommended_service_active"] is True
    assert rows[0]["created_service_name"] is None
    assert rows[1]["created_service_name"] == created.name
    assert rows[1]["created_service_active"] is True


async def test_list_flags_inactive_services_and_hides_resolved_by(client, db_session, auth_headers):
    """FAILURE CAUGHT: a switched-off service still reported active (the app
    would offer an action for a service nobody can book), or resolved_by (which
    admin) leaking to the SP."""
    sp = await _sp(db_session)
    request, service = await _recommended(db_session, sp, active=False)
    admin = await UserFactory.create(db_session, role="admin")
    request.resolved_by = admin.id
    await db_session.flush()

    r = await client.get(URL, headers=_h(auth_headers, sp))

    [row] = r.json()
    assert row["recommended_service_name"] == service.name
    assert row["recommended_service_active"] is False
    assert "resolved_by" not in row
    assert str(admin.id) not in r.text


async def test_archived_is_adopted_or_dismissed_over_7_days(client, db_session, auth_headers):
    """FAILURE CAUGHT: a wrong-sign or wrong-column archive rule: dismissed 6
    days ago archived, 8 days ago not, or adopted not archived."""
    sp = await _sp(db_session)
    category = await _category(db_session)
    now = datetime.now(UTC)
    six = await _request(
        db_session,
        sp,
        category,
        status=S.REJECTED_WITH_REASON,
        sp_dismissed_at=now - timedelta(days=6),
    )
    eight = await _request(
        db_session,
        sp,
        category,
        status=S.REJECTED_WITH_REASON,
        sp_dismissed_at=now - timedelta(days=8),
    )
    adopted, _ = await _recommended(db_session, sp, adopted_at=now)
    fresh = await _request(db_session, sp, category, status=S.APPROVED)

    r = await client.get(URL, headers=_h(auth_headers, sp))

    archived = {row["id"]: row["archived"] for row in r.json()}
    assert archived == {
        str(six.id): False,
        str(eight.id): True,
        str(adopted.id): True,
        str(fresh.id): False,
    }


@pytest.mark.parametrize(
    ("method", "path"),
    [
        ("get", ""),
        ("post", "/seen"),
        ("post", f"/{uuid.uuid4()}/dismiss"),
        ("post", f"/{uuid.uuid4()}/adopt-recommendation"),
    ],
)
async def test_tracker_routes_refuse_a_consumer_with_403(
    client, db_session, auth_headers, method, path
):
    """FAILURE CAUGHT: a new route declared without require_role("provider")."""
    consumer = await UserFactory.create(db_session, role="consumer")

    r = await getattr(client, method)(f"{URL}{path}", headers=auth_headers(str(consumer.id)))

    assert r.status_code == 403


@pytest.mark.parametrize(("method", "path"), [("get", ""), ("post", "/seen")])
async def test_provider_without_profile_gets_404_provider_not_found(
    client, db_session, auth_headers, no_commit, method, path
):
    """FAILURE CAUGHT: the SP check dropped, so a provider token with no
    provider_profiles row gets an empty 200 instead of PROVIDER_NOT_FOUND."""
    user = await UserFactory.create(db_session, role="provider")

    r = await getattr(client, method)(f"{URL}{path}", headers=_h(auth_headers, user))

    assert r.status_code == 404
    assert r.json()["code"] == "PROVIDER_NOT_FOUND"


# -- seen + the badge -------------------------------------------------------------


async def test_seen_stamps_only_callers_resolved_rows_and_zeroes_the_badge(
    client, db_session, auth_headers, no_commit
):
    """FAILURE CAUGHT: /seen stamping PENDING rows (their later resolution would
    never badge) or another SP's rows, or the summary count not going N → 0."""
    sp, other = await _sp(db_session), await _sp(db_session)
    category = await _category(db_session)
    pending = await _request(db_session, sp, category)
    approved = await _request(db_session, sp, category, status=S.APPROVED)
    rejected = await _request(db_session, sp, category, status=S.REJECTED_WITH_REASON)
    theirs = await _request(db_session, other, category, status=S.APPROVED)

    before = await client.get(SUMMARY, headers=_h(auth_headers, sp))
    r = await client.post(SEEN, headers=_h(auth_headers, sp))
    after = await client.get(SUMMARY, headers=_h(auth_headers, sp))

    assert before.json()["unseen_resolved_count"] == 2
    assert r.status_code == 200, r.text
    assert r.json() == {"unseen_resolved_count": 0}
    assert after.json()["unseen_resolved_count"] == 0
    assert (await _reread(db_session, approved.id)).sp_seen_at is not None
    assert (await _reread(db_session, rejected.id)).sp_seen_at is not None
    assert (await _reread(db_session, pending.id)).sp_seen_at is None
    assert (await _reread(db_session, theirs.id)).sp_seen_at is None


async def test_a_request_resolved_after_seen_counts_again(
    client, db_session, auth_headers, no_commit
):
    """FAILURE CAUGHT: the badge keyed on "visited ever" instead of per-row
    sp_seen_at, so a resolution after a visit shows no badge."""
    sp = await _sp(db_session)
    category = await _category(db_session)
    request = await _request(db_session, sp, category)
    await client.post(SEEN, headers=_h(auth_headers, sp))

    request.status = S.APPROVED.value
    await db_session.flush()
    r = await client.get(SUMMARY, headers=_h(auth_headers, sp))

    assert r.json()["unseen_resolved_count"] == 1


# -- dismiss ----------------------------------------------------------------------


async def test_dismiss_stamps_and_a_repeat_keeps_the_first_time(
    client, db_session, auth_headers, no_commit
):
    """FAILURE CAUGHT: a repeat dismiss moving the 7-day archive clock forward,
    so a row could be kept out of Archived forever."""
    sp = await _sp(db_session)
    category = await _category(db_session)
    request = await _request(db_session, sp, category, status=S.REJECTED_WITH_REASON)
    first_time = datetime.now(UTC) - timedelta(days=3)

    r1 = await client.post(f"{URL}/{request.id}/dismiss", headers=_h(auth_headers, sp))
    assert r1.status_code == 200, r1.text
    assert r1.json()["dismissed_at"] is not None
    row = await _reread(db_session, request.id)
    row.sp_dismissed_at = first_time
    await db_session.flush()

    r2 = await client.post(f"{URL}/{request.id}/dismiss", headers=_h(auth_headers, sp))

    assert r2.status_code == 200, r2.text
    assert (await _reread(db_session, request.id)).sp_dismissed_at == first_time
    assert r2.json()["status"] == S.REJECTED_WITH_REASON.value


async def test_dismiss_pending_is_409_and_another_sps_is_404(
    client, db_session, auth_headers, no_commit
):
    """FAILURE CAUGHT: a PENDING request dismissable (an open request hidden),
    or another SP's request dismissable or its existence revealed (403)."""
    sp, other = await _sp(db_session), await _sp(db_session)
    category = await _category(db_session)
    pending = await _request(db_session, sp, category)
    theirs = await _request(db_session, other, category, status=S.REJECTED_WITH_REASON)

    r_pending = await client.post(f"{URL}/{pending.id}/dismiss", headers=_h(auth_headers, sp))
    r_theirs = await client.post(f"{URL}/{theirs.id}/dismiss", headers=_h(auth_headers, sp))

    assert r_pending.status_code == 409
    assert r_pending.json()["code"] == "SERVICE_REQUEST_NOT_RESOLVED"
    assert r_theirs.status_code == 404
    assert r_theirs.json()["code"] == "SERVICE_REQUEST_NOT_FOUND"
    assert (await _reread(db_session, theirs.id)).sp_dismissed_at is None


# -- adopt ------------------------------------------------------------------------


async def test_adopt_subscribes_an_unverified_sp_without_status_or_price_change(
    client, db_session, auth_headers, no_commit
):
    """FAILURE CAUGHT: adopt routed through subscribe_to_service (403
    PROVIDER_NOT_VERIFIED for every unverified SP), changing status (SVC-443's
    approval metrics), or creating an sp_service_pricing row."""
    sp = await _sp(db_session)
    profile = await db_session.scalar(
        select(ProviderProfile).where(ProviderProfile.user_id == sp.id)
    )
    assert profile.kyc_status != KYCStatus.VERIFIED
    request, service = await _recommended(db_session, sp)

    r = await client.post(f"{URL}/{request.id}/adopt-recommendation", headers=_h(auth_headers, sp))

    assert r.status_code == 200, r.text
    assert r.json() == {"service_id": str(service.id)}
    assert await _subscriptions(db_session, sp, service) == 1
    row = await _reread(db_session, request.id)
    assert row.adopted_at is not None
    assert row.status == S.REJECTED_WITH_RECOMMENDATION.value
    prices = await db_session.scalar(
        select(func.count()).select_from(SpServicePricing).where(SpServicePricing.sp_id == sp.id)
    )
    assert prices == 0


async def test_adopt_when_already_subscribed_stamps_without_duplicate(
    client, db_session, auth_headers, no_commit
):
    """FAILURE CAUGHT: a plain insert that hits uix_provider_service (500) for an
    SP who already offers the suggested service."""
    sp = await _sp(db_session)
    request, service = await _recommended(db_session, sp)
    db_session.add(ProviderServiceModel(provider_id=sp.id, service_id=service.id))
    await db_session.flush()

    r = await client.post(f"{URL}/{request.id}/adopt-recommendation", headers=_h(auth_headers, sp))

    assert r.status_code == 200, r.text
    assert await _subscriptions(db_session, sp, service) == 1
    assert (await _reread(db_session, request.id)).adopted_at is not None


async def test_adopt_refuses_non_recommendation_second_adopt_and_inactive_service(
    client, db_session, auth_headers, no_commit
):
    """FAILURE CAUGHT: adopt allowed on a request with no suggestion, a double
    tap adopting twice, or a switched-off service being added."""
    sp = await _sp(db_session)
    category = await _category(db_session)
    approved = await _request(db_session, sp, category, status=S.APPROVED)
    adopted, _ = await _recommended(db_session, sp, adopted_at=datetime.now(UTC))
    inactive, off_service = await _recommended(db_session, sp, active=False)

    def adopt(req):
        return client.post(f"{URL}/{req.id}/adopt-recommendation", headers=_h(auth_headers, sp))

    r_approved, r_adopted, r_inactive = (
        await adopt(approved),
        await adopt(adopted),
        await adopt(inactive),
    )

    assert (r_approved.status_code, r_approved.json()["code"]) == (
        409,
        "SERVICE_REQUEST_NOT_RECOMMENDATION",
    )
    assert (r_adopted.status_code, r_adopted.json()["code"]) == (
        409,
        "SERVICE_REQUEST_ALREADY_ADOPTED",
    )
    assert (r_inactive.status_code, r_inactive.json()["code"]) == (
        422,
        "RECOMMENDED_SERVICE_INACTIVE",
    )
    assert await _subscriptions(db_session, sp, off_service) == 0
    assert (await _reread(db_session, inactive.id)).adopted_at is None
