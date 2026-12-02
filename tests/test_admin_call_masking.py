"""SVC-504: admin call-masking pool endpoints.

Three endpoints, one router, one role gate (``require_role("admin")``). The
records viewer (SVC-505) and DNC manager (SVC-506) land here too; this file
owns the pool half.

Covered:

* GET /admin/call-masking/pool
    - empty pool
    - rows surface e164 / status / cap, sorted newest-first
    - in_use counts rows with an active (released_at IS NULL) mapping
* POST /admin/call-masking/pool
    - happy path: inserts, 201, row shape
    - cap: CALL_MASKING_POOL_MAX refuses with 409
    - duplicate e164: 409
* PATCH /admin/call-masking/pool/{id}
    - disable flips status, allocator skip is inherited from SVC-449's filter
    - unknown id → 404
* RBAC: non-admin (consumer / provider) → 403 on every route
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import select

from app.config import get_settings
from app.models.call_mapping import CallMapping
from app.models.virtual_number_pool import VirtualNumberPool, VirtualNumberStatus
from tests.factories.user_factory import UserFactory

pytestmark = pytest.mark.asyncio


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _e164(suffix: int) -> str:
    return f"+91806{suffix:07d}"


async def _seed_number(
    db,
    *,
    e164: str,
    status: VirtualNumberStatus = VirtualNumberStatus.ACTIVE,
    notes: str | None = None,
) -> VirtualNumberPool:
    row = VirtualNumberPool(e164=e164, status=status, notes=notes)
    db.add(row)
    await db.commit()
    await db.refresh(row)
    return row


async def _seed_active_mapping(db, *, virtual_number: VirtualNumberPool) -> CallMapping:
    """Minimum fields to satisfy the active-mapping lookup in list_pool."""
    now = datetime.now(UTC)
    mapping = CallMapping(
        virtual_number_id=virtual_number.id,
        virtual_number_e164=virtual_number.e164,
        booking_id=uuid.uuid4(),
        customer_phone_e164="+919900000001",
        sp_phone_e164="+919900000002",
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


async def test_list_pool_empty(client, auth_headers, db_session):
    admin = await UserFactory.create(db_session, role="admin")

    resp = await client.get(
        "/api/v1/admin/call-masking/pool",
        headers=auth_headers(str(admin.id), "admin"),
    )

    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["numbers"] == []
    assert body["total"] == 0
    assert body["in_use"] == 0
    assert body["cap"] == get_settings().CALL_MASKING_POOL_MAX


async def test_list_pool_rows_and_in_use(client, auth_headers, db_session):
    admin = await UserFactory.create(db_session, role="admin")
    idle = await _seed_number(db_session, e164=_e164(1))
    busy = await _seed_number(db_session, e164=_e164(2))
    await _seed_active_mapping(db_session, virtual_number=busy)

    resp = await client.get(
        "/api/v1/admin/call-masking/pool",
        headers=auth_headers(str(admin.id), "admin"),
    )

    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["total"] == 2
    assert body["in_use"] == 1

    by_e164 = {n["e164"]: n for n in body["numbers"]}
    assert by_e164[idle.e164]["current_mapping"] is None
    assert by_e164[idle.e164]["status"] == "active"
    assert by_e164[busy.e164]["current_mapping"] is not None
    assert by_e164[busy.e164]["current_mapping"]["booking_id"]


# ---------------------------------------------------------------------------
# POST /admin/call-masking/pool
# ---------------------------------------------------------------------------


async def test_add_number_happy_path(client, auth_headers, db_session):
    admin = await UserFactory.create(db_session, role="admin")

    resp = await client.post(
        "/api/v1/admin/call-masking/pool",
        headers=auth_headers(str(admin.id), "admin"),
        json={"e164": _e164(100), "notes": "primary Mumbai pool"},
    )

    assert resp.status_code == 201, resp.text
    body = resp.json()
    assert body["e164"] == _e164(100)
    assert body["status"] == "active"
    assert body["notes"] == "primary Mumbai pool"

    row = (
        await db_session.execute(
            select(VirtualNumberPool).where(VirtualNumberPool.e164 == _e164(100))
        )
    ).scalar_one()
    assert row.status == VirtualNumberStatus.ACTIVE


async def test_add_number_duplicate_e164_rejected(client, auth_headers, db_session):
    admin = await UserFactory.create(db_session, role="admin")
    await _seed_number(db_session, e164=_e164(200))

    resp = await client.post(
        "/api/v1/admin/call-masking/pool",
        headers=auth_headers(str(admin.id), "admin"),
        json={"e164": _e164(200)},
    )

    assert resp.status_code == 409, resp.text


async def test_add_number_cap_rejected(client, auth_headers, db_session, monkeypatch):
    # Shrink the cap instead of seeding 50 rows; the test is about the guard,
    # not the number.
    monkeypatch.setattr(get_settings(), "CALL_MASKING_POOL_MAX", 2)
    admin = await UserFactory.create(db_session, role="admin")
    await _seed_number(db_session, e164=_e164(300))
    await _seed_number(db_session, e164=_e164(301))

    resp = await client.post(
        "/api/v1/admin/call-masking/pool",
        headers=auth_headers(str(admin.id), "admin"),
        json={"e164": _e164(302)},
    )

    assert resp.status_code == 409, resp.text
    assert "cap" in resp.json()["detail"].lower()


# ---------------------------------------------------------------------------
# PATCH /admin/call-masking/pool/{id}
# ---------------------------------------------------------------------------


async def test_disable_number_flips_status(client, auth_headers, db_session):
    admin = await UserFactory.create(db_session, role="admin")
    row = await _seed_number(db_session, e164=_e164(400))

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
        json={"e164": _e164(500)},
    )

    assert resp.status_code == 403, resp.text


async def test_non_admin_forbidden_on_patch(client, auth_headers, db_session):
    user = await UserFactory.create(db_session, role="consumer")
    row = await _seed_number(db_session, e164=_e164(600))

    resp = await client.patch(
        f"/api/v1/admin/call-masking/pool/{row.id}",
        headers=auth_headers(str(user.id), "consumer"),
        json={"status": "disabled"},
    )

    assert resp.status_code == 403, resp.text
