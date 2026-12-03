"""SVC-504: admin call-masking pool endpoints.

Three endpoints, one router, one role gate (``require_role("admin")``). The
records viewer (SVC-505) and DNC manager (SVC-506) land here too; this file
owns the pool half.

Covered:

* GET /admin/call-masking/pool
    - shape: numbers list + total + in_use + cap
    - a freshly-added number shows up with the right fields
    - a mapping-backed row shows ``current_mapping`` and bumps ``in_use``
* POST /admin/call-masking/pool
    - happy path: inserts, 201, row shape
    - cap: CALL_MASKING_POOL_MAX refuses with 409
    - duplicate e164: 409
* PATCH /admin/call-masking/pool/{id}
    - disable flips status; allocator skip is inherited from SVC-449's filter
    - unknown id → 404
* RBAC: non-admin (consumer / provider) → 403 on every route

Shared test DB persists committed rows across tests (per the conftest
pattern — see ``test_call_masking_allocation._unique_e164``), so every
assertion here is additive: we check "the row I just added shows up",
never "the pool is empty".
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import delete, select

from app.config import get_settings
from app.models.address import Address
from app.models.booking import BookingStatus
from app.models.call_mapping import CallMapping
from app.models.virtual_number_pool import VirtualNumberPool, VirtualNumberStatus
from tests.factories.booking_factory import BookingFactory
from tests.factories.user_factory import UserFactory

pytestmark = pytest.mark.asyncio

# Mumbai point, borrowed from test_call_masking_allocation. The FK on
# bookings.consumer_address_id is what fails without an address.
ADDRESS_POINT = "POINT(72.8777 19.0760)"


@pytest.fixture(autouse=True)
async def _clear_pool_after_test(db_session):
    """Wipe virtual_number_pool + call_mappings after each test.

    Real HTTP tests commit through the endpoint, and the db_session
    rollback at teardown doesn't catch committed rows. Without this
    cleanup, numbers this file seeds leak into later files — notably
    test_call_masking_allocation, whose allocator picks the oldest
    added_at, i.e. ours — and its `mapping.virtual_number_id == number.id`
    assertion flips. Mirrors the hard-release reset other files do by
    hand with `_unique_e164`, but centralised.
    """
    yield
    # Order matters: mappings FK pool + bookings; wipe mappings first so
    # the next test's BookingFactory + pool seeds start clean. Tests here
    # don't seed anything else we need to drop.
    await db_session.execute(delete(CallMapping))
    await db_session.execute(delete(VirtualNumberPool))
    await db_session.commit()


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _unique_e164() -> str:
    """UUID-derived E.164 so seeded rows never collide across tests.

    The shared test DB persists committed rows between tests (conftest
    rollback only catches uncommitted work); real HTTP tests commit. Same
    pattern as test_call_masking_allocation.
    """
    n = uuid.uuid4().int % 10**9
    return f"+9180{n:010d}"[:16]


async def _seed_number(
    db,
    *,
    e164: str | None = None,
    status: VirtualNumberStatus = VirtualNumberStatus.ACTIVE,
    notes: str | None = None,
) -> VirtualNumberPool:
    row = VirtualNumberPool(e164=e164 or _unique_e164(), status=status, notes=notes)
    db.add(row)
    await db.commit()
    await db.refresh(row)
    return row


async def _seed_booking_with_mapping(db, *, virtual_number: VirtualNumberPool) -> CallMapping:
    """Create a consumer + provider + address + booking, then map it onto
    ``virtual_number``. BookingFactory needs real consumer/provider rows and
    the booking needs an address FK — minimum deps to satisfy
    ``call_mappings.booking_id``.
    """
    consumer = await UserFactory.create(db, role="consumer")
    provider = await UserFactory.create(db, role="provider")
    address = Address(
        user_id=consumer.id,
        label="home",
        full_address="12 MG Road",
        location=ADDRESS_POINT,
    )
    db.add(address)
    await db.flush()
    booking = await BookingFactory.create(
        db,
        consumer_id=consumer.id,
        provider_id=provider.id,
        address_id=address.id,
        status=BookingStatus.ACCEPTED,
    )

    now = datetime.now(UTC)
    mapping = CallMapping(
        virtual_number_id=virtual_number.id,
        virtual_number_e164=virtual_number.e164,
        booking_id=booking.id,
        customer_phone_e164=consumer.phone,
        sp_phone_e164=provider.phone,
        allocated_at=now,
        expires_at=now + timedelta(days=7),
    )
    db.add(mapping)
    await db.commit()
    await db.refresh(mapping)
    return mapping


# ---------------------------------------------------------------------------
# GET /admin/call-masking/pool
# ---------------------------------------------------------------------------


async def test_list_pool_shape(client, auth_headers, db_session):
    admin = await UserFactory.create(db_session, role="admin")

    resp = await client.get(
        "/api/v1/admin/call-masking/pool",
        headers=auth_headers(str(admin.id), "admin"),
    )

    assert resp.status_code == 200, resp.text
    body = resp.json()
    # Shape only — the shared test DB may already have rows from other tests.
    assert isinstance(body["numbers"], list)
    assert body["total"] == len(body["numbers"])
    assert body["in_use"] >= 0
    assert body["in_use"] <= body["total"]
    assert body["cap"] == get_settings().CALL_MASKING_POOL_MAX


async def test_list_pool_shows_a_seeded_idle_row(client, auth_headers, db_session):
    admin = await UserFactory.create(db_session, role="admin")
    seeded = await _seed_number(db_session)

    resp = await client.get(
        "/api/v1/admin/call-masking/pool",
        headers=auth_headers(str(admin.id), "admin"),
    )
    assert resp.status_code == 200, resp.text
    row = next((n for n in resp.json()["numbers"] if n["e164"] == seeded.e164), None)
    assert row is not None, "seeded number must appear in the pool response"
    assert row["status"] == "active"
    assert row["current_mapping"] is None
    assert row["calls_24h"] == 0


async def test_list_pool_shows_current_mapping_and_bumps_in_use(client, auth_headers, db_session):
    admin = await UserFactory.create(db_session, role="admin")
    busy = await _seed_number(db_session)
    before = await client.get(
        "/api/v1/admin/call-masking/pool",
        headers=auth_headers(str(admin.id), "admin"),
    )
    assert before.status_code == 200, before.text
    in_use_before = before.json()["in_use"]

    await _seed_booking_with_mapping(db_session, virtual_number=busy)

    after = await client.get(
        "/api/v1/admin/call-masking/pool",
        headers=auth_headers(str(admin.id), "admin"),
    )
    assert after.status_code == 200, after.text
    body = after.json()
    row = next((n for n in body["numbers"] if n["e164"] == busy.e164), None)
    assert row is not None
    assert row["current_mapping"] is not None
    assert row["current_mapping"]["booking_id"]
    assert body["in_use"] == in_use_before + 1


# ---------------------------------------------------------------------------
# POST /admin/call-masking/pool
# ---------------------------------------------------------------------------


async def test_add_number_happy_path(client, auth_headers, db_session):
    admin = await UserFactory.create(db_session, role="admin")
    e164 = _unique_e164()

    resp = await client.post(
        "/api/v1/admin/call-masking/pool",
        headers=auth_headers(str(admin.id), "admin"),
        json={"e164": e164, "notes": "primary Mumbai pool"},
    )

    assert resp.status_code == 201, resp.text
    body = resp.json()
    assert body["e164"] == e164
    assert body["status"] == "active"
    assert body["notes"] == "primary Mumbai pool"

    row = (
        await db_session.execute(select(VirtualNumberPool).where(VirtualNumberPool.e164 == e164))
    ).scalar_one()
    assert row.status == VirtualNumberStatus.ACTIVE


async def test_add_number_duplicate_e164_rejected(client, auth_headers, db_session):
    admin = await UserFactory.create(db_session, role="admin")
    seeded = await _seed_number(db_session)

    resp = await client.post(
        "/api/v1/admin/call-masking/pool",
        headers=auth_headers(str(admin.id), "admin"),
        json={"e164": seeded.e164},
    )

    assert resp.status_code == 409, resp.text


async def test_add_number_cap_rejected(client, auth_headers, db_session, monkeypatch):
    # Count live rows now; set the cap to that count so the next add trips it.
    # Cheaper than seeding 50 rows and immune to leaked pool rows.
    live = (
        await db_session.execute(
            select(VirtualNumberPool).where(VirtualNumberPool.status != VirtualNumberStatus.RETIRED)
        )
    ).all()
    live_count = len(live)
    monkeypatch.setattr(get_settings(), "CALL_MASKING_POOL_MAX", live_count)
    admin = await UserFactory.create(db_session, role="admin")

    resp = await client.post(
        "/api/v1/admin/call-masking/pool",
        headers=auth_headers(str(admin.id), "admin"),
        json={"e164": _unique_e164()},
    )

    assert resp.status_code == 409, resp.text
    assert "cap" in resp.json()["detail"].lower()


# ---------------------------------------------------------------------------
# PATCH /admin/call-masking/pool/{id}
# ---------------------------------------------------------------------------


async def test_disable_number_flips_status(client, auth_headers, db_session):
    admin = await UserFactory.create(db_session, role="admin")
    row = await _seed_number(db_session)

    resp = await client.patch(
        f"/api/v1/admin/call-masking/pool/{row.id}",
        headers=auth_headers(str(admin.id), "admin"),
        json={"status": "disabled", "notes": "Exotel maintenance"},
    )

    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["status"] == "disabled"
    assert body["notes"] == "Exotel maintenance"

    await db_session.refresh(row)
    assert row.status == VirtualNumberStatus.DISABLED


async def test_update_number_unknown_id_404(client, auth_headers, db_session):
    admin = await UserFactory.create(db_session, role="admin")

    resp = await client.patch(
        f"/api/v1/admin/call-masking/pool/{uuid.uuid4()}",
        headers=auth_headers(str(admin.id), "admin"),
        json={"status": "disabled"},
    )

    assert resp.status_code == 404, resp.text


# ---------------------------------------------------------------------------
# RBAC: non-admin blocked on every route
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("role", ["consumer", "provider"])
async def test_non_admin_forbidden_on_list(client, auth_headers, db_session, role):
    user = await UserFactory.create(db_session, role=role)

    resp = await client.get(
        "/api/v1/admin/call-masking/pool",
        headers=auth_headers(str(user.id), role),
    )

    assert resp.status_code == 403, resp.text


async def test_non_admin_forbidden_on_add(client, auth_headers, db_session):
    user = await UserFactory.create(db_session, role="consumer")

    resp = await client.post(
        "/api/v1/admin/call-masking/pool",
        headers=auth_headers(str(user.id), "consumer"),
        json={"e164": _unique_e164()},
    )

    assert resp.status_code == 403, resp.text


async def test_non_admin_forbidden_on_patch(client, auth_headers, db_session):
    user = await UserFactory.create(db_session, role="consumer")
    row = await _seed_number(db_session)

    resp = await client.patch(
        f"/api/v1/admin/call-masking/pool/{row.id}",
        headers=auth_headers(str(user.id), "consumer"),
        json={"status": "disabled"},
    )

    assert resp.status_code == 403, resp.text
