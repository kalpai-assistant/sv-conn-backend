"""SVC-440: the admin service request review queue (/admin/service-requests).

Real Postgres with pg_trgm. Other files commit rows (and ``_admin`` commits
whatever was flushed before it), so the admin is made first, every name carries
a random tag, list reads are filtered to this test's own ids, and every
similarity test makes its own category. ``created_at`` is set by hand: rows
flushed in one transaction share ``now()``.
"""

import uuid
from datetime import UTC, datetime, timedelta
from decimal import Decimal

import pytest
from sqlalchemy import event

from app.models.category import Category
from app.models.provider_profile import ProviderProfile
from app.models.service import Service
from app.models.service_request import ServiceRequest, ServiceRequestStatus
from app.models.user import AdminRole, User
from tests.factories.user_factory import UserFactory
from tests.test_admin_console_auth import _admin, _session

A = "/api/v1/admin/service-requests"
T0 = datetime(2026, 11, 1, 12, 0, tzinfo=UTC)

# The request under review, and a description nothing else shares, so scores
# come from names only.
REVIEWED_NAME = "Window cleaning"
REVIEWED_DESCRIPTION = "Clean indoor and outdoor windows, up to the 2nd floor."
OTHER_DESCRIPTION = "Sofa shampoo and stain removal."


def _tag() -> str:
    return uuid.uuid4().hex[:10]


async def _category(db, name: str | None = None) -> Category:
    tag = _tag()
    row = Category(name=name or f"Cat440 {tag}", slug=f"cat440-{tag}")
    db.add(row)
    await db.flush()
    return row


async def _service(db, category: Category, name: str, price: str = "499.00", unit="PER_VISIT"):
    row = Service(category_id=category.id, name=name, base_price=Decimal(price), price_unit=unit)
    db.add(row)
    await db.flush()
    return row


async def _sp(
    db, business_name: str | None = None, name: str | None = "SP Person", phone: str | None = None
) -> User:
    user = await UserFactory.create(db, role="provider", name=name, phone=phone)
    db.add(ProviderProfile(user_id=user.id, business_name=business_name))
    await db.flush()
    return user


async def _request(
    db,
    sp: User,
    category: Category,
    name: str | None = None,
    *,
    status: ServiceRequestStatus = ServiceRequestStatus.PENDING,
    created_at: datetime = T0,
    description: str = OTHER_DESCRIPTION,
    **fields,
) -> ServiceRequest:
    row = ServiceRequest(
        sp_id=sp.id,
        proposed_name=name or f"Proposal {_tag()}",
        proposed_description=description,
        proposed_category_id=category.id,
        proposed_price=Decimal("299.00"),
        proposed_price_unit="PER_VISIT",
        status=status.value,
        created_at=created_at,
        **fields,
    )
    db.add(row)
    await db.flush()
    return row


async def _list(client, headers, **params) -> list[dict]:
    r = await client.get(A, headers=headers, params=params)
    assert r.status_code == 200, r.text
    return r.json()


async def _all_pages(client, headers, **params) -> list[dict]:
    rows, page = [], 1
    while True:
        batch = await _list(client, headers, page=page, per_page=200, **params)
        rows += batch
        if len(batch) < 200:
            return rows
        page += 1


def _own(rows: list[dict], *requests: ServiceRequest) -> list[str]:
    """This test's ids, in the order the API returned them."""
    mine = {str(r.id) for r in requests}
    return [row["id"] for row in rows if row["id"] in mine]


async def _detail(client, headers, request: ServiceRequest) -> dict:
    r = await client.get(f"{A}/{request.id}", headers=headers)
    assert r.status_code == 200, r.text
    return r.json()


# -- list: filters, count, sorts, pages ----------------------------------------


async def test_each_status_filter_returns_only_its_statuses(client, db_session):
    """FAILURE CAUGHT: ``rejected`` mapped to one rejected kind only, so
    REJECTED_WITH_RECOMMENDATION vanishes from the tab, or a filter leaking
    another status."""
    headers = _session(await _admin(db_session))
    sp, category = await _sp(db_session), await _category(db_session)
    by_status = {
        s: await _request(db_session, sp, category, status=s) for s in ServiceRequestStatus
    }
    P, A_, RR, RC = (
        ServiceRequestStatus.PENDING,
        ServiceRequestStatus.APPROVED,
        ServiceRequestStatus.REJECTED_WITH_REASON,
        ServiceRequestStatus.REJECTED_WITH_RECOMMENDATION,
    )
    expected = {
        "pending": {P},
        "approved": {A_},
        "rejected": {RR, RC},
        "all": {P, A_, RR, RC},
    }
    for status_filter, statuses in expected.items():
        rows = await _all_pages(client, headers, status=status_filter)
        assert set(_own(rows, *by_status.values())) == {str(by_status[s].id) for s in statuses}
        assert {row["status"] for row in rows} <= {s.value for s in statuses}
    # No status means pending.
    default = await _all_pages(client, headers)
    assert _own(default, *by_status.values()) == [str(by_status[P].id)]


async def test_count_matches_the_list_across_pages(client, db_session):
    """FAILURE CAUGHT: list and count built from different queries, so the
    sidebar badge says N while the pages hold M."""
    headers = _session(await _admin(db_session))
    sp, category = await _sp(db_session), await _category(db_session)
    for i in range(3):
        await _request(db_session, sp, category, created_at=T0 + timedelta(minutes=i))
    deleted = await _sp(db_session)
    deleted.deleted_at = T0
    await _request(db_session, deleted, category)
    await db_session.flush()

    for status_filter in ("pending", "approved", "rejected", "all"):
        r = await client.get(f"{A}/count", headers=headers, params={"status": status_filter})
        assert r.status_code == 200
        rows = await _all_pages(client, headers, status=status_filter)
        assert r.json() == {"count": len(rows)}
        assert len({row["id"] for row in rows}) == len(rows)
    # Small pages add up to the same rows as one big page.
    count = (await client.get(f"{A}/count", headers=headers)).json()["count"]
    paged, page = [], 1
    while len(paged) < count:
        batch = await _list(client, headers, page=page, per_page=2)
        assert batch, "ran out of pages before reaching the count"
        paged += batch
        page += 1
    assert [row["id"] for row in paged] == [row["id"] for row in await _all_pages(client, headers)]


async def test_newest_sort_orders_by_created_at_then_id(client, db_session):
    """FAILURE CAUGHT: the default order dropped or reversed, or no id
    tie-break, so rows with the same created_at swap between pages. Six ties,
    inserted in random-id order: without the tie-break they come back in id
    order by luck only 1 time in 720."""
    headers = _session(await _admin(db_session))
    sp, category = await _sp(db_session), await _category(db_session)
    old = await _request(db_session, sp, category, created_at=T0)
    new = await _request(db_session, sp, category, created_at=T0 + timedelta(days=1))
    ties = [
        await _request(db_session, sp, category, created_at=T0 + timedelta(hours=1))
        for _ in range(6)
    ]
    # UUIDs compare by bytes in Postgres, the same order as their lowercase hex.
    by_id = sorted(ties, key=lambda r: str(r.id))

    expected = [str(new.id), *(str(r.id) for r in by_id), str(old.id)]
    for params in ({}, {"sort": "newest"}):
        rows = await _all_pages(client, headers, **params)
        assert _own(rows, old, new, *ties) == expected


async def test_sp_sort_uses_the_display_name_fallback(client, db_session):
    """FAILURE CAUGHT: sorting on business_name alone, so SPs without one sort
    together instead of by name or phone; a blank business name treated as a
    name; and case-sensitive order ("b" after "Z")."""
    headers = _session(await _admin(db_session))
    category = await _category(db_session)
    tag = _tag()
    # Display names: "aa<tag> biz", "AB<tag> person", "+9160000..." (phone), "ac<tag> person".
    with_business = await _sp(db_session, business_name=f"aa{tag} biz", name="zz person")
    name_only = await _sp(db_session, business_name=None, name=f"AB{tag} person")
    phone_only = await _sp(db_session, business_name=None, name=None)
    blank_business = await _sp(db_session, business_name="", name=f"ac{tag} person")

    r_phone = await _request(db_session, phone_only, category)
    r_biz = await _request(db_session, with_business, category)
    r_blank = await _request(db_session, blank_business, category)
    r_name_old = await _request(db_session, name_only, category, created_at=T0)
    r_name_new = await _request(db_session, name_only, category, created_at=T0 + timedelta(hours=1))

    rows = await _all_pages(client, headers, sort="sp")
    own = [
        row
        for row in rows
        if row["id"] in {str(r.id) for r in (r_phone, r_biz, r_blank, r_name_old, r_name_new)}
    ]
    assert [row["sp_display_name"] for row in own] == [
        phone_only.phone,  # "+" sorts before letters
        f"aa{tag} biz",
        f"AB{tag} person",
        f"AB{tag} person",
        f"ac{tag} person",
    ]
    # Same SP: newest first.
    assert [row["id"] for row in own[2:4]] == [str(r_name_new.id), str(r_name_old.id)]


async def test_category_sort_then_newest(client, db_session):
    """FAILURE CAUGHT: category sort without newest-first inside a category,
    or sorting on the category id instead of its name."""
    headers = _session(await _admin(db_session))
    sp = await _sp(db_session)
    tag = _tag()
    later = await _category(db_session, name=f"zz440 {tag}")
    earlier = await _category(db_session, name=f"AA440 {tag}")
    z = await _request(db_session, sp, later)
    a_old = await _request(db_session, sp, earlier, created_at=T0)
    a_new = await _request(db_session, sp, earlier, created_at=T0 + timedelta(hours=1))

    rows = await _all_pages(client, headers, sort="category")
    assert _own(rows, z, a_old, a_new) == [str(a_new.id), str(a_old.id), str(z.id)]


async def test_pagination_bounds(client, db_session):
    """FAILURE CAUGHT: page=0 / per_page=0 / per_page>200 accepted (a negative
    offset or an unbounded page), or an off-by-one offset that repeats or skips
    a row between pages."""
    headers = _session(await _admin(db_session))
    sp, category = await _sp(db_session), await _category(db_session)
    for i in range(3):
        await _request(db_session, sp, category, created_at=T0 + timedelta(days=30 + i))

    for params in ({"page": 0}, {"per_page": 0}, {"per_page": 201}):
        assert (await client.get(A, headers=headers, params=params)).status_code == 422
    assert len(await _list(client, headers, per_page=200)) <= 200
    first = await _list(client, headers, page=1, per_page=1)
    second = await _list(client, headers, page=2, per_page=1)
    two = await _list(client, headers, page=1, per_page=2)
    assert [row["id"] for row in first + second] == [row["id"] for row in two]


async def test_unknown_status_or_sort_is_422(client, db_session):
    """FAILURE CAUGHT: a typo'd filter silently returning the unfiltered list."""
    headers = _session(await _admin(db_session))
    for params in ({"status": "PENDING"}, {"status": "rejected_with_reason"}, {"sort": "oldest"}):
        assert (await client.get(A, headers=headers, params=params)).status_code == 422
    r = await client.get(f"{A}/count", headers=headers, params={"status": "nope"})
    assert r.status_code == 422


async def test_deleted_sp_left_out_of_list_and_count_but_detail_returns_it(client, db_session):
    """FAILURE CAUGHT: the deleted-account rule missing from the list or the
    count (the badge counts a request nobody can see), or wrongly applied to the
    detail."""
    headers = _session(await _admin(db_session))
    category = await _category(db_session)
    sp = await _sp(db_session, business_name="Deleted provider")
    request = await _request(db_session, sp, category)
    before = (await client.get(f"{A}/count", headers=headers)).json()["count"]
    assert _own(await _all_pages(client, headers), request) == [str(request.id)]

    sp.deleted_at = datetime.now(UTC)
    await db_session.flush()

    assert (await client.get(f"{A}/count", headers=headers)).json()["count"] == before - 1
    assert _own(await _all_pages(client, headers, status="all"), request) == []
    body = await _detail(client, headers, request)
    assert body["id"] == str(request.id)
    assert body["sp"]["display_name"] == "Deleted provider"


# -- detail ---------------------------------------------------------------------


async def test_detail_splits_similar_hits_by_source_with_prices_and_sp_names(client, db_session):
    """FAILURE CAUGHT: catalog and pending hits mixed in one list, a catalog
    hit's price or unit missing or taken from another service, the other SP's
    display name missing, or the score order lost."""
    headers = _session(await _admin(db_session))
    category = await _category(db_session)
    requester = await _sp(db_session, business_name="Rakesh Services")
    other = await _sp(db_session, business_name="Spark Services")
    exact = await _service(db_session, category, "Window cleaning", "499.00", "PER_VISIT")
    close = await _service(db_session, category, "Glass window cleaning", "1499.50", "PER_ITEM")
    pending = await _request(db_session, other, category, "Windows cleaner pro")
    reviewed = await _request(
        db_session,
        requester,
        category,
        REVIEWED_NAME,
        description=REVIEWED_DESCRIPTION,
        created_at=T0 + timedelta(days=2),
    )

    body = await _detail(client, headers, reviewed)

    assert body["status"] == "PENDING"
    assert body["proposed_name"] == REVIEWED_NAME
    assert body["proposed_description"] == REVIEWED_DESCRIPTION
    assert body["proposed_price"] == 299.0
    assert body["proposed_price_unit"] == "PER_VISIT"
    assert body["category_id"] == str(category.id)
    assert body["category_name"] == category.name
    assert body["sp"] == {
        "user_id": str(requester.id),
        "display_name": "Rakesh Services",
        "business_name": "Rakesh Services",
        "name": "SP Person",
        "phone": requester.phone,
        "kyc_status": "pending",
        "is_active": True,
        "active_ban": None,
    }
    services = body["similar_services"]
    assert [s["service_id"] for s in services] == [str(exact.id), str(close.id)]
    assert services[0]["score"] > services[1]["score"]
    assert services[1] == {
        "service_id": str(close.id),
        "service_name": "Glass window cleaning",
        "category_name": category.name,
        "score": services[1]["score"],
        "base_price": 1499.5,
        "price_unit": "PER_ITEM",
    }
    assert (services[0]["base_price"], services[0]["price_unit"]) == (499.0, "PER_VISIT")
    assert body["similar_pending"] == [
        {
            "request_id": str(pending.id),
            "proposed_name": "Windows cleaner pro",
            "category_name": category.name,
            "score": body["similar_pending"][0]["score"],
            "sp_display_name": "Spark Services",
        }
    ]
    assert 0 < body["similar_pending"][0]["score"] < 1


async def test_detail_caps_each_section_at_five(client, db_session):
    """FAILURE CAUGHT: the per-section cap removed, or applied before the split
    so one source fills all ten slots and the other starves."""
    headers = _session(await _admin(db_session))
    category = await _category(db_session)
    requester, other = await _sp(db_session), await _sp(db_session)
    for i in range(7):
        await _service(db_session, category, f"Window cleaning {i}")
        await _request(db_session, other, category, f"Window cleaning plan {i}")
    reviewed = await _request(
        db_session, requester, category, REVIEWED_NAME, description=REVIEWED_DESCRIPTION
    )

    body = await _detail(client, headers, reviewed)

    assert len(body["similar_services"]) == 5
    assert len(body["similar_pending"]) == 5
    for section in ("similar_services", "similar_pending"):
        scores = [hit["score"] for hit in body[section]]
        assert scores == sorted(scores, reverse=True)


async def test_pending_hit_not_crowded_out_by_better_catalog_hits(client, db_session):
    """FAILURE CAUGHT: the detector asked for a small limit (10, or its default
    5) before the split, so 11 better catalog hits push every pending overlap
    out and the ⚠ duplicate-of-pending case never shows (tracking, Q2)."""
    headers = _session(await _admin(db_session))
    category = await _category(db_session)
    requester, other = await _sp(db_session), await _sp(db_session)
    for i in range(11):
        await _service(db_session, category, f"Window cleaning {i}")
    pending = await _request(db_session, other, category, "Windows cleaner pro")
    reviewed = await _request(
        db_session, requester, category, REVIEWED_NAME, description=REVIEWED_DESCRIPTION
    )

    body = await _detail(client, headers, reviewed)

    assert len(body["similar_services"]) == 5
    assert min(s["score"] for s in body["similar_services"]) > body["similar_pending"][0]["score"]
    assert [p["request_id"] for p in body["similar_pending"]] == [str(pending.id)]


async def test_requesters_own_requests_not_in_similar_pending(client, db_session):
    """FAILURE CAUGHT: ``requesting_sp_id`` not passed to the detector, so the
    SP's own other pending requests show as "from other SPs"."""
    headers = _session(await _admin(db_session))
    category = await _category(db_session)
    requester, other = await _sp(db_session), await _sp(db_session)
    await _request(db_session, requester, category, "Window cleaning deluxe")
    others = await _request(db_session, other, category, "Windows cleaner pro")
    reviewed = await _request(
        db_session, requester, category, REVIEWED_NAME, description=REVIEWED_DESCRIPTION
    )

    body = await _detail(client, headers, reviewed)

    assert [p["request_id"] for p in body["similar_pending"]] == [str(others.id)]


async def test_deleted_sps_pending_request_not_in_similar_pending(client, db_session):
    """FAILURE CAUGHT: a deleted SP's pending request shown as an overlap
    (tracking, Q3), or the cap applied before the drop so the section loses a
    live hit it had room for."""
    headers = _session(await _admin(db_session))
    category = await _category(db_session)
    requester, live, gone = await _sp(db_session), await _sp(db_session), await _sp(db_session)
    gone.deleted_at = datetime.now(UTC)
    # Five of the deleted SP's requests outscore the live one.
    for i in range(5):
        await _request(db_session, gone, category, f"Window cleaning {i}")
    kept = await _request(db_session, live, category, "Windows cleaner pro")
    reviewed = await _request(
        db_session, requester, category, REVIEWED_NAME, description=REVIEWED_DESCRIPTION
    )

    body = await _detail(client, headers, reviewed)

    assert [p["request_id"] for p in body["similar_pending"]] == [str(kept.id)]


@pytest.mark.parametrize(
    "status",
    [
        ServiceRequestStatus.APPROVED,
        ServiceRequestStatus.REJECTED_WITH_REASON,
        ServiceRequestStatus.REJECTED_WITH_RECOMMENDATION,
    ],
)
async def test_resolved_request_has_no_similar_hits_and_shows_resolution_names(
    client, db_session, status
):
    """FAILURE CAUGHT: similar hits computed for a resolved request (an approved
    one matches its own new service), or the recommended / created service names
    not resolved from their ids."""
    admin = await _admin(db_session)
    headers = _session(admin)
    category = await _category(db_session)
    requester, other = await _sp(db_session), await _sp(db_session)
    service = await _service(db_session, category, "Window cleaning")
    await _request(db_session, other, category, "Windows cleaner pro")
    fields = {"resolved_at": T0 + timedelta(days=1), "resolved_by": admin.id}
    if status == ServiceRequestStatus.APPROVED:
        fields["created_service_id"] = service.id
    elif status == ServiceRequestStatus.REJECTED_WITH_RECOMMENDATION:
        fields["recommended_service_id"] = service.id
    else:
        fields["rejection_reason"] = "Too vague."
    reviewed = await _request(
        db_session,
        requester,
        category,
        REVIEWED_NAME,
        status=status,
        description=REVIEWED_DESCRIPTION,
        **fields,
    )

    body = await _detail(client, headers, reviewed)

    assert body["status"] == status.value
    assert body["similar_services"] == []
    assert body["similar_pending"] == []
    assert body["resolved_at"].startswith("2026-11-02T12:00:00")
    assert "resolved_by" not in body
    approved = status == ServiceRequestStatus.APPROVED
    recommended = status == ServiceRequestStatus.REJECTED_WITH_RECOMMENDATION
    assert body["created_service_name"] == ("Window cleaning" if approved else None)
    assert body["created_service_id"] == (str(service.id) if approved else None)
    assert body["recommended_service_name"] == ("Window cleaning" if recommended else None)
    assert body["recommended_service_id"] == (str(service.id) if recommended else None)
    assert body["rejection_reason"] == (
        "Too vague." if status == ServiceRequestStatus.REJECTED_WITH_REASON else None
    )


async def test_unknown_id_is_404(client, db_session):
    """FAILURE CAUGHT: a missing request 500ing on an empty row, or a 200 with
    an empty body."""
    headers = _session(await _admin(db_session, AdminRole.SUPPORT))
    r = await client.get(f"{A}/{uuid.uuid4()}", headers=headers)
    assert r.status_code == 404
    assert r.json()["code"] == "SERVICE_REQUEST_NOT_FOUND"


async def test_detail_statement_count_does_not_grow_with_hits(client, db_session):
    """FAILURE CAUGHT: a price or SP-name lookup per hit (N+1) instead of one
    query for each."""
    headers = _session(await _admin(db_session))
    statements: list[str] = []

    def count(conn, cursor, statement, *args):
        statements.append(statement)

    async def run(hits: int) -> int:
        category = await _category(db_session)
        requester = await _sp(db_session)
        for i in range(hits):
            await _service(db_session, category, f"Window cleaning {i}")
            await _request(db_session, await _sp(db_session), category, f"Window cleaning plan {i}")
        reviewed = await _request(
            db_session, requester, category, REVIEWED_NAME, description=REVIEWED_DESCRIPTION
        )
        statements.clear()
        body = await _detail(client, headers, reviewed)
        assert len(body["similar_services"]) == len(body["similar_pending"]) == hits
        return len(statements)

    engine = db_session.bind.sync_engine
    event.listen(engine, "before_cursor_execute", count)
    try:
        one, five = await run(1), await run(5)
    finally:
        event.remove(engine, "before_cursor_execute", count)
    assert one == five
    prices = [s for s in statements if "base_price" in s and "FROM services" in s]
    assert len(prices) == 1, statements


async def test_no_token_401_and_provider_403(client, db_session, auth_headers):
    """FAILURE CAUGHT: the router-level role dependency dropped, so the queue
    answers without a token or to an SP (the shared gating test sends neither)."""
    provider = await _sp(db_session)
    for path in (A, f"{A}/count", f"{A}/{uuid.uuid4()}"):
        assert (await client.get(path)).status_code == 401
        r = await client.get(path, headers=auth_headers(str(provider.id), "provider"))
        assert r.status_code == 403


async def test_approved_detail_and_row_carry_the_created_services_category(client, db_session):
    """FAILURE CAUGHT (SVC-508): an approved request without the created service's
    category (the admin can't tell where it landed when approve moved it), or the
    proposed category shown under that name; and a non-approved request with
    anything but null there."""
    headers = _session(await _admin(db_session))
    sp = await _sp(db_session)
    proposed, final = await _category(db_session), await _category(db_session)
    service = await _service(db_session, final, f"Window cleaning {_tag()}")
    approved = await _request(
        db_session,
        sp,
        proposed,
        status=ServiceRequestStatus.APPROVED,
        created_service_id=service.id,
    )
    pending = await _request(db_session, sp, proposed)

    body = await _detail(client, headers, approved)
    assert body["category_name"] == proposed.name
    assert body["created_service_category_id"] == str(final.id)
    assert body["created_service_category_name"] == final.name
    open_body = await _detail(client, headers, pending)
    assert open_body["created_service_category_id"] is None
    assert open_body["created_service_category_name"] is None

    rows = {r["id"]: r for r in await _all_pages(client, headers, status="all")}
    assert rows[str(approved.id)]["created_service_category_name"] == final.name
    assert rows[str(approved.id)]["category_name"] == proposed.name
    assert rows[str(pending.id)]["created_service_category_name"] is None
