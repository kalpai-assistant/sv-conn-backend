"""SVC-438: an SP submits a service request, and reads its pending summary.

Real Postgres with pg_trgm. Every test makes its own categories, SPs and
services, and asserts only on its own ids.

The submit route commits. Single-session tests swap ``db_session.commit`` for a
flush (``no_commit``), so their rows roll back with the fixture. The lock tests
need real overlap between transactions, so they run on their own engine and
committing sessions, and clean up their own rows.
"""

import asyncio
import uuid
from datetime import UTC, datetime, timedelta
from decimal import Decimal

import pytest
from sqlalchemy import delete, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from app.database import get_db
from app.dependencies import get_redis
from app.main import create_app
from app.models.category import Category
from app.models.marketplace_event import MarketplaceEvent
from app.models.provider_profile import ProviderProfile
from app.models.service import Service
from app.models.service_request import ServiceRequest, ServiceRequestStatus
from app.models.sp_request_ban import SpRequestBan
from app.models.user import User
from app.routers.catalog import get_similarity_detector
from app.services.service_request_service import (
    MAX_PENDING_REQUESTS,
    REQUEST_QUOTA_EXCEEDED,
    SERVICE_REQUEST_INVALID,
    SERVICE_REQUEST_LIKELY_DUPLICATE,
    SP_REQUEST_BANNED,
    ServiceRequestService,
)
from tests.conftest import TEST_DATABASE_URL
from tests.factories.user_factory import UserFactory

URL = "/api/v1/providers/me/service-requests"
SUMMARY = f"{URL}/summary"
SIMILARITY = "/api/v1/catalog/similarity"
# A description nothing else shares, so scores come from names only.
DESCRIPTION = "  Clean indoor and outdoor windows, up to the 2nd floor.  "


@pytest.fixture
def no_commit(db_session, monkeypatch):
    """The route's commit becomes a flush, so the test's rows roll back."""
    monkeypatch.setattr(db_session, "commit", db_session.flush)


def _tag() -> str:
    return uuid.uuid4().hex[:10]


async def _category(
    db: AsyncSession, parent: Category | None = None, is_active: bool = True
) -> Category:
    slug = f"svc438-{_tag()}"
    row = Category(
        name=slug, slug=slug, parent_id=parent.id if parent else None, is_active=is_active
    )
    db.add(row)
    await db.flush()
    return row


async def _service(db: AsyncSession, category: Category, name: str) -> Service:
    row = Service(category_id=category.id, name=name, base_price=Decimal("499.00"))
    db.add(row)
    await db.flush()
    return row


async def _sp(db: AsyncSession) -> User:
    user = await UserFactory.create(db, role="provider")
    db.add(ProviderProfile(user_id=user.id))
    await db.flush()
    return user


async def _pending(
    db: AsyncSession, sp: User, category: Category, name: str | None = None, n: int = 1
) -> list[ServiceRequest]:
    rows = [
        ServiceRequest(
            sp_id=sp.id,
            proposed_name=name or f"Proposal {_tag()}",
            proposed_description="Something else entirely.",
            proposed_category_id=category.id,
            proposed_price=Decimal("299.00"),
            proposed_price_unit="PER_VISIT",
        )
        for _ in range(n)
    ]
    db.add_all(rows)
    await db.flush()
    return rows


async def _ban(db: AsyncSession, sp: User, until: datetime, cleared: bool = False) -> None:
    db.add(
        SpRequestBan(
            sp_id=sp.id,
            banned_until=until,
            reason="test",
            cleared_at=datetime.now(UTC) if cleared else None,
        )
    )
    await db.flush()


def _body(category: Category, name: str = "Balcony grill painting", **extra) -> dict:
    return {
        "proposed_name": f"  {name}  ",
        "proposed_description": DESCRIPTION,
        "proposed_category_id": str(category.id),
        "proposed_price": "649.50",
        "proposed_price_unit": "PER_SQFT",
        **extra,
    }


async def _rows(db: AsyncSession, sp: User) -> list[ServiceRequest]:
    return list(
        (await db.execute(select(ServiceRequest).where(ServiceRequest.sp_id == sp.id)))
        .scalars()
        .all()
    )


async def _count(db: AsyncSession, sp: User) -> int:
    return len(await _rows(db, sp))


# -- submit ---------------------------------------------------------------------


async def test_submit_creates_pending_row_for_caller_with_stripped_text(
    client, db_session, auth_headers, no_commit
):
    """FAILURE CAUGHT: the route trusts a body ``sp_id``, skips the schema's
    strip, or inserts a status other than PENDING (an SP files as another SP,
    or skips review)."""
    sp, other = await _sp(db_session), await _sp(db_session)
    category = await _category(db_session)

    r = await client.post(
        URL,
        json={**_body(category), "sp_id": str(other.id), "status": "APPROVED"},
        headers=auth_headers(str(sp.id), "provider"),
    )

    assert r.status_code == 201, r.text
    (row,) = await _rows(db_session, sp)
    assert await _count(db_session, other) == 0
    assert row.status == ServiceRequestStatus.PENDING.value
    assert row.proposed_name == "Balcony grill painting"
    assert row.proposed_description == DESCRIPTION.strip()
    assert row.proposed_category_id == category.id
    assert row.proposed_price == Decimal("649.50")
    assert row.proposed_price_unit == "PER_SQFT"
    body = r.json()
    assert body["id"] == str(row.id)
    assert body["sp_id"] == str(sp.id)
    assert body["status"] == "PENDING"
    assert body["proposed_price"] == 649.5


async def test_submit_response_omits_resolved_by(client, db_session, auth_headers, no_commit):
    """FAILURE CAUGHT: the response model swapped back to ServiceRequestResponse,
    which hands SPs the user id of the admin who resolved their request."""
    sp = await _sp(db_session)
    category = await _category(db_session)

    r = await client.post(URL, json=_body(category), headers=auth_headers(str(sp.id), "provider"))

    assert r.status_code == 201, r.text
    assert "resolved_by" not in r.json()


async def test_submit_refuses_non_provider_with_403_and_inserts_nothing(
    client, db_session, auth_headers, no_commit
):
    """FAILURE CAUGHT: the role dependency dropped, so consumers can file
    catalog requests."""
    consumer = await UserFactory.create(db_session, role="consumer")
    category = await _category(db_session)

    r = await client.post(URL, json=_body(category), headers=auth_headers(str(consumer.id)))

    assert r.status_code == 403
    assert await _count(db_session, consumer) == 0


async def test_banned_sp_gets_423_with_banned_until_and_nothing_inserted(
    client, db_session, auth_headers, no_commit
):
    """FAILURE CAUGHT: the ban mapped to the wrong status, ``banned_until`` lost
    (the app can't show the date), or the insert run despite the ban."""
    sp = await _sp(db_session)
    category = await _category(db_session)
    until = datetime.now(UTC) + timedelta(days=12)
    await _ban(db_session, sp, until)

    r = await client.post(URL, json=_body(category), headers=auth_headers(str(sp.id), "provider"))

    assert r.status_code == 423, r.text
    assert r.json()["code"] == SP_REQUEST_BANNED
    assert datetime.fromisoformat(r.json()["details"]["banned_until"]) == until
    assert await _count(db_session, sp) == 0


async def test_sixth_pending_gets_429_quota_code_and_nothing_inserted(
    client, db_session, auth_headers, no_commit
):
    """FAILURE CAUGHT: the quota's 429 sent without its code (the app can't
    tell it from the rate limit), or the insert run anyway."""
    sp = await _sp(db_session)
    category = await _category(db_session)
    await _pending(db_session, sp, category, n=MAX_PENDING_REQUESTS)

    r = await client.post(URL, json=_body(category), headers=auth_headers(str(sp.id), "provider"))

    assert r.status_code == 429, r.text
    assert r.json()["code"] == REQUEST_QUOTA_EXCEEDED
    assert await _count(db_session, sp) == MAX_PENDING_REQUESTS


async def test_rate_limited_submit_is_429_without_the_quota_code(
    client, db_session, auth_headers, redis_client, no_commit
):
    """FAILURE CAUGHT: the submit rate limit missing, or its 429 indistinguishable
    from the quota's (the app shows "5 pending" to an SP with none)."""
    sp = await _sp(db_session)
    category = await _category(db_session)
    await redis_client.set(f"rl:service_request_submit:{sp.id}", 20, ex=3600)

    r = await client.post(URL, json=_body(category), headers=auth_headers(str(sp.id), "provider"))

    assert r.status_code == 429, r.text
    assert "code" not in r.json()
    assert r.headers["X-RateLimit-Limit"] == "20"
    assert await _count(db_session, sp) == 0


@pytest.mark.parametrize("case", ["unknown", "inactive", "has_children"])
async def test_category_unknown_inactive_or_with_children_is_422_and_nothing_inserted(
    client, db_session, auth_headers, no_commit, case
):
    """FAILURE CAUGHT: a category check that only tests existence, letting a
    request into a category where SVC-441 can never create the service."""
    sp = await _sp(db_session)
    if case == "unknown":
        category = Category(id=uuid.uuid4(), name="x", slug=f"x-{_tag()}")
    elif case == "inactive":
        category = await _category(db_session, is_active=False)
    else:
        category = await _category(db_session)
        await _category(db_session, parent=category)

    r = await client.post(URL, json=_body(category), headers=auth_headers(str(sp.id), "provider"))

    assert r.status_code == 422, r.text
    assert r.json()["code"] == SERVICE_REQUEST_INVALID
    assert r.json()["details"] == {"field": "proposed_category_id"}
    assert await _count(db_session, sp) == 0


# -- duplicate check --------------------------------------------------------------


async def test_near_identical_catalog_service_is_409_with_hits_and_nothing_inserted(
    client, db_session, auth_headers, no_commit
):
    """FAILURE CAUGHT: the server-side duplicate check dropped, or filtered to
    the wrong source, so a near-copy of a catalog service reaches the queue."""
    sp = await _sp(db_session)
    category = await _category(db_session)
    service = await _service(db_session, category, "Window cleaning")

    r = await client.post(
        URL,
        json=_body(category, "Window cleanings"),
        headers=auth_headers(str(sp.id), "provider"),
    )

    assert r.status_code == 409, r.text
    assert r.json()["code"] == SERVICE_REQUEST_LIKELY_DUPLICATE
    hits = r.json()["details"]["hits"]
    assert [h["service_id"] for h in hits] == [str(service.id)]
    assert hits[0]["source"] == "catalog"
    assert hits[0]["request_id"] is None
    assert hits[0]["score"] >= 0.8
    assert hits[0]["category_name"] == category.name
    assert await _count(db_session, sp) == 0


async def test_409_lists_at_most_three_hits_best_first(client, db_session, auth_headers, no_commit):
    """FAILURE CAUGHT: the 409 body uncapped or unsorted, so the app's dialog
    shows a long list with the closest match buried."""
    sp = await _sp(db_session)
    category = await _category(db_session)
    exact = await _service(db_session, category, "Window cleaning")
    # 0.89, 0.83, 0.83, 0.83: all >= 0.8, none tying the exact match.
    for name in ("Window cleaning s", "Windows cleaning", "Window cleanings", "Windowe cleaning"):
        await _service(db_session, category, name)

    r = await client.post(
        URL, json=_body(category, "Window cleaning"), headers=auth_headers(str(sp.id), "provider")
    )

    assert r.status_code == 409, r.text
    hits = r.json()["details"]["hits"]
    assert len(hits) == 3
    assert hits[0]["service_id"] == str(exact.id)
    assert [h["score"] for h in hits] == sorted((h["score"] for h in hits), reverse=True)


async def test_catalog_duplicate_is_found_behind_five_better_pending_hits(
    client, db_session, auth_headers, no_commit
):
    """FAILURE CAUGHT: the duplicate check reading only the screen's top 5, so
    five near-identical pending requests from other SPs crowd the catalog hit
    out and a near-copy is let through (tracking Q2)."""
    sp = await _sp(db_session)
    category = await _category(db_session)
    service = await _service(db_session, category, "Window cleanings")  # 0.83
    for _ in range(5):
        await _pending(db_session, await _sp(db_session), category, "Window cleaning")  # 1.0

    r = await client.post(
        URL, json=_body(category, "Window cleaning"), headers=auth_headers(str(sp.id), "provider")
    )

    assert r.status_code == 409, r.text
    assert [h["service_id"] for h in r.json()["details"]["hits"]] == [str(service.id)]


async def test_confirmed_unique_submits_past_a_duplicate(
    client, db_session, auth_headers, no_commit
):
    """FAILURE CAUGHT: ``confirmed_unique`` ignored, so an SP whose service
    really is different is stuck in the 409 loop."""
    sp = await _sp(db_session)
    category = await _category(db_session)
    await _service(db_session, category, "Window cleaning")

    r = await client.post(
        URL,
        json=_body(category, "Window cleaning", confirmed_unique=True),
        headers=auth_headers(str(sp.id), "provider"),
    )

    assert r.status_code == 201, r.text
    assert await _count(db_session, sp) == 1


@pytest.mark.parametrize("case", ["banned", "quota", "category"])
async def test_confirmed_unique_never_skips_ban_quota_or_category(
    client, db_session, auth_headers, no_commit, case
):
    """FAILURE CAUGHT: ``confirmed_unique`` short-circuits the whole check
    chain instead of only the duplicate step."""
    sp = await _sp(db_session)
    category = await _category(db_session)
    expected = {"banned": 423, "quota": 429, "category": 422}[case]
    if case == "banned":
        await _ban(db_session, sp, datetime.now(UTC) + timedelta(days=3))
    elif case == "quota":
        await _pending(db_session, sp, category, n=MAX_PENDING_REQUESTS)
    else:
        await _category(db_session, parent=category)
    before = await _count(db_session, sp)

    r = await client.post(
        URL,
        json=_body(category, confirmed_unique=True),
        headers=auth_headers(str(sp.id), "provider"),
    )

    assert r.status_code == expected, r.text
    assert await _count(db_session, sp) == before


async def test_pending_request_hit_above_threshold_does_not_block(
    client, db_session, auth_headers, no_commit
):
    """FAILURE CAUGHT: the 409 filter forgets ``source == "catalog"``, so another
    SP asking first blocks a legitimate request (the admin queue handles two
    SPs asking for the same thing)."""
    sp = await _sp(db_session)
    category = await _category(db_session)
    await _pending(db_session, await _sp(db_session), category, "Window cleaning")

    r = await client.post(
        URL, json=_body(category, "Window cleaning"), headers=auth_headers(str(sp.id), "provider")
    )

    assert r.status_code == 201, r.text


async def test_below_threshold_catalog_hit_does_not_block(
    client, db_session, auth_headers, no_commit
):
    """FAILURE CAUGHT: the block compared against the detector's inline 0.3
    instead of 0.8, so a loose match ("Deep cleaning" vs "AC cleaning", 0.53)
    stops an SP from submitting."""
    sp = await _sp(db_session)
    category = await _category(db_session)
    await _service(db_session, category, "AC cleaning")

    r = await client.post(
        URL, json=_body(category, "Deep cleaning"), headers=auth_headers(str(sp.id), "provider")
    )

    assert r.status_code == 201, r.text


# -- summary --------------------------------------------------------------------


async def test_summary_counts_only_callers_pending(client, db_session, auth_headers):
    """FAILURE CAUGHT: a count missing the ``sp_id`` or status filter, so the
    app's "slots left" is wrong."""
    sp, other = await _sp(db_session), await _sp(db_session)
    category = await _category(db_session)
    await _pending(db_session, sp, category, n=3)
    (resolved,) = await _pending(db_session, sp, category)
    resolved.status = ServiceRequestStatus.APPROVED.value
    await _pending(db_session, other, category, n=2)
    await db_session.flush()

    r = await client.get(SUMMARY, headers=auth_headers(str(sp.id), "provider"))

    assert r.status_code == 200, r.text
    assert r.json() == {
        "pending_count": 3,
        "max_pending": 5,
        "banned_until": None,
        # SVC-439: the resolved row is unseen.
        "unseen_resolved_count": 1,
    }


async def test_summary_banned_until_set_while_active_null_after_it_ends(
    client, db_session, auth_headers
):
    """FAILURE CAUGHT: the summary reads the newest ban row instead of the
    active one, so an ended or cleared ban still disables the form."""
    active_sp, ended_sp = await _sp(db_session), await _sp(db_session)
    until = datetime.now(UTC) + timedelta(days=9)
    await _ban(db_session, active_sp, until)
    await _ban(db_session, ended_sp, datetime.now(UTC) - timedelta(days=1))
    await _ban(db_session, ended_sp, datetime.now(UTC) + timedelta(days=20), cleared=True)

    active = await client.get(SUMMARY, headers=auth_headers(str(active_sp.id), "provider"))
    ended = await client.get(SUMMARY, headers=auth_headers(str(ended_sp.id), "provider"))

    assert datetime.fromisoformat(active.json()["banned_until"]) == until
    assert ended.json()["banned_until"] is None


async def test_summary_refuses_non_provider(client, db_session, auth_headers):
    """FAILURE CAUGHT: the summary open to any signed-in user."""
    consumer = await UserFactory.create(db_session, role="consumer")

    r = await client.get(SUMMARY, headers=auth_headers(str(consumer.id)))

    assert r.status_code == 403


# -- the lock, for real ---------------------------------------------------------


class _Rendezvous:
    """A detector that holds each caller until all ``n`` have arrived, or
    ``wait`` seconds pass. Without the SP row lock, every submit reaches it
    together, having all read 0 pending. With the lock, they arrive one at a
    time."""

    def __init__(self, n: int, wait: float = 0.5):
        self.n, self.wait, self.arrived = n, wait, 0
        self.all_here = asyncio.Event()

    async def find_similar(self, *args, **kwargs):
        self.arrived += 1
        if self.arrived >= self.n:
            self.all_here.set()
        try:
            await asyncio.wait_for(self.all_here.wait(), self.wait)
        except TimeoutError:
            pass
        return []


async def _committing_client(sessions, redis_client, detector=None):
    """A client whose every request gets its own committing session, like
    production's get_db."""
    from httpx import ASGITransport, AsyncClient

    app = create_app()

    async def _db():
        async with sessions() as s:
            try:
                yield s
                await s.commit()
            except Exception:
                await s.rollback()
                raise

    app.dependency_overrides[get_db] = _db
    app.dependency_overrides[get_redis] = lambda: redis_client
    if detector is not None:
        app.dependency_overrides[get_similarity_detector] = lambda: detector
    return AsyncClient(transport=ASGITransport(app=app), base_url="http://test")


async def _cleanup(sessions, sp_ids, category_ids):
    async with sessions() as s:
        await s.execute(delete(ServiceRequest).where(ServiceRequest.sp_id.in_(sp_ids)))
        # SVC-443: each committed submit also writes a service_request.submitted
        # event, whose FKs would block the users delete.
        await s.execute(
            delete(MarketplaceEvent).where(
                or_(MarketplaceEvent.sp_id.in_(sp_ids), MarketplaceEvent.user_id.in_(sp_ids))
            )
        )
        await s.execute(delete(ProviderProfile).where(ProviderProfile.user_id.in_(sp_ids)))
        await s.execute(delete(User).where(User.id.in_(sp_ids)))
        await s.execute(delete(Category).where(Category.id.in_(category_ids)))
        await s.commit()


async def test_six_parallel_submits_from_zero_pending_make_exactly_five(redis_client, auth_headers):
    """FAILURE CAUGHT: the insert moved out of the locked transaction (an
    early commit, a second session, or the lock taken after the insert), so
    parallel submits all pass the quota and the SP ends with 6 pending.

    The rendezvous detector forces the overlap: with the lock removed, all 6
    wait there together and all insert."""
    engine = create_async_engine(TEST_DATABASE_URL)
    sessions = async_sessionmaker(engine, expire_on_commit=False)
    sp_id = category_id = None
    try:
        async with sessions() as setup:
            sp = await _sp(setup)
            category = await _category(setup)
            sp_id, category_id = sp.id, category.id
            await setup.commit()

        headers = auth_headers(str(sp_id), "provider")
        async with await _committing_client(sessions, redis_client, _Rendezvous(6)) as c:
            responses = await asyncio.wait_for(
                asyncio.gather(
                    *(
                        c.post(URL, json=_body(category, f"Proposal {i}"), headers=headers)
                        for i in range(6)
                    )
                ),
                timeout=60,
            )

        codes = sorted(r.status_code for r in responses)
        assert codes == [201] * 5 + [429], [r.text for r in responses]
        async with sessions() as check:
            pending = await check.scalar(
                select(func.count())
                .select_from(ServiceRequest)
                .where(ServiceRequest.sp_id == sp_id, ServiceRequest.status == "PENDING")
            )
        assert pending == 5
    finally:
        if sp_id is not None:
            await _cleanup(sessions, [sp_id], [category_id])
        await engine.dispose()


async def test_summary_does_not_wait_on_a_submit_holding_the_lock(redis_client, auth_headers):
    """FAILURE CAUGHT: the summary reusing can_sp_submit_request (FOR UPDATE),
    so opening the form queues behind any in-flight submit."""
    engine = create_async_engine(TEST_DATABASE_URL)
    sessions = async_sessionmaker(engine, expire_on_commit=False)
    sp_id = None
    try:
        async with sessions() as setup:
            sp = await _sp(setup)
            sp_id = sp.id
            await setup.commit()

        async with sessions() as submitting:
            # A submit in flight: the SP row is locked until this transaction ends.
            await ServiceRequestService(submitting).can_sp_submit_request(sp_id)

            async with await _committing_client(sessions, redis_client) as c:
                r = await asyncio.wait_for(
                    c.get(SUMMARY, headers=auth_headers(str(sp_id), "provider")), timeout=5
                )
            await submitting.rollback()

        assert r.status_code == 200, r.text
        assert r.json()["pending_count"] == 0
    finally:
        if sp_id is not None:
            await _cleanup(sessions, [sp_id], [])
        await engine.dispose()
