"""SVC-441: approve a service request.

Real Postgres. The route commits and other files commit rows, so every test
makes its own SP, category and names, and reads rows by its own ids. The upsert
plan (which failure each test locks) is in the PR body.
"""

import asyncio
import uuid
from datetime import UTC, datetime, timedelta
from decimal import Decimal

import pytest
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.models.admin_action import AdminAction
from app.models.category import Category
from app.models.provider_profile import KYCStatus, ProviderProfile
from app.models.provider_service import ProviderService as ProviderServiceModel
from app.models.service import Service
from app.models.service_request import ServiceRequest, ServiceRequestStatus
from app.models.service_variant import ServiceVariant
from app.models.sp_request_ban import SpRequestBan
from app.models.sp_service_pricing import SpServicePricing
from app.models.user import User
from app.schemas.admin_service_request import ServiceRequestApproveBody
from app.services.admin_audit import AuditActor
from app.services.admin_service_request_actions import AdminServiceRequestActions
from app.services.admin_service_request_service import ServiceRequestNotPending
from app.services.commission import legacy_split
from tests.conftest import TEST_DATABASE_URL
from tests.test_admin_console_auth import _admin, _session
from tests.test_admin_service_requests import _category, _request, _service, _sp, _tag

A = "/api/v1/admin/service-requests"


def _body(category: Category, **overrides) -> dict:
    body = {
        "name": f"Window cleaning {_tag()}",
        "description": "Clean indoor and outdoor windows",
        "category_id": str(category.id),
        "price_unit": "PER_VISIT",
        "base_price": 299,
        "duration_minutes": 60,
        "commission_pct": 30,
    }
    body.update(overrides)
    return body


async def _setup(db, kyc: KYCStatus = KYCStatus.VERIFIED):
    admin = await _admin(db)
    sp, category = await _sp(db), await _category(db)
    await _set_kyc(db, sp, kyc)
    request = await _request(db, sp, category)
    await db.commit()
    return admin, sp, category, request


async def _set_kyc(db, sp: User, kyc: KYCStatus) -> None:
    profile = await db.scalar(select(ProviderProfile).where(ProviderProfile.user_id == sp.id))
    profile.kyc_status = kyc
    await db.flush()


async def _approve(client, admin, request_id, body):
    return await client.post(f"{A}/{request_id}/approve", headers=_session(admin), json=body)


async def _reread(db, request_id) -> ServiceRequest:
    return await db.scalar(
        select(ServiceRequest)
        .where(ServiceRequest.id == request_id)
        .execution_options(populate_existing=True)
    )


async def _services_named(db, category_id, name) -> list[Service]:
    rows = await db.scalars(
        select(Service).where(Service.category_id == category_id, Service.name == name)
    )
    return list(rows.all())


async def _variants(db, service_id) -> list[ServiceVariant]:
    rows = await db.scalars(
        select(ServiceVariant)
        .where(ServiceVariant.service_id == service_id)
        .execution_options(populate_existing=True)
    )
    return list(rows.all())


async def _sp_rows(db, sp_id) -> list[ProviderServiceModel]:
    rows = await db.scalars(
        select(ProviderServiceModel).where(ProviderServiceModel.provider_id == sp_id)
    )
    return list(rows.all())


async def _audit_rows(db, target_id) -> list[AdminAction]:
    rows = await db.scalars(select(AdminAction).where(AdminAction.target_id == str(target_id)))
    return list(rows.all())


async def _pricing_rows(db, sp_id) -> list[SpServicePricing]:
    rows = await db.scalars(select(SpServicePricing).where(SpServicePricing.sp_id == sp_id))
    return list(rows.all())


# -- the happy path ---------------------------------------------------------------


@pytest.mark.parametrize(
    ("price", "pct", "commission"),
    [(299, 30, "89.70"), ("299.99", "33.33", "99.99"), (500, 0, "0.00")],
    ids=["30pct", "half-up", "zero"],
)
async def test_approve_creates_service_with_standard_variant_at_the_given_pct(
    client, db_session, price, pct, commission
):
    """FAILURE CAUGHT: the service created without the approved fields, a second
    or missing variant, or the variant left at create_service's legacy 20% split
    instead of the admin's percent. 33.33% of ₹299.99 = 99.9866… → 99.99 half up."""
    admin, _, category, request = await _setup(db_session)
    body = _body(
        category, base_price=price, commission_pct=pct, duration_minutes=90, price_unit="PER_SQFT"
    )
    body["min_qty"] = 100

    r = await _approve(client, admin, request.id, body)
    assert r.status_code == 200, r.text

    [service] = await _services_named(db_session, category.id, body["name"])
    assert service.is_active
    assert (
        service.description,
        service.base_price,
        service.duration_minutes,
        service.price_unit,
        service.min_qty,
    ) == (body["description"], Decimal(str(price)), 90, "PER_SQFT", 100)

    [variant] = await _variants(db_session, service.id)
    assert (variant.label, variant.is_active) == ("Standard", True)
    assert variant.base_price == Decimal(str(price))
    assert variant.platform_commission == Decimal(commission)
    assert variant.platform_commission + variant.provider_payout == variant.base_price


async def test_approve_resolves_the_request_with_db_clock_and_returns_detail(client, db_session):
    """FAILURE CAUGHT: status, created_service_id or resolved_by not set;
    resolved_at from Python's clock (the audit row's created_at is now() in the
    same transaction, so they match only if it came from the DB); or the route
    returning the pre-change detail (PENDING, similar lists, no service name)."""
    admin, _, category, request = await _setup(db_session)
    await _service(db_session, category, f"Window & glass cleaning {_tag()}")
    await db_session.commit()
    body = _body(category)

    r = await _approve(client, admin, request.id, body)
    assert r.status_code == 200, r.text

    row = await _reread(db_session, request.id)
    [service] = await _services_named(db_session, category.id, body["name"])
    assert row.status == ServiceRequestStatus.APPROVED.value
    assert row.created_service_id == service.id
    assert row.resolved_by == admin.id
    [audit] = [a for a in await _audit_rows(db_session, request.id)]
    assert row.resolved_at == audit.created_at

    detail = r.json()
    assert detail["status"] == "APPROVED"
    assert detail["created_service_id"] == str(service.id)
    assert detail["created_service_name"] == body["name"]
    assert detail["resolved_at"] is not None
    assert (detail["similar_services"], detail["similar_pending"]) == ([], [])


# -- the proposing SP -------------------------------------------------------------


@pytest.mark.parametrize("kyc", list(KYCStatus), ids=lambda k: k.value)
async def test_approve_adds_the_service_to_the_proposing_sp_whatever_their_kyc(
    client, db_session, kyc
):
    """FAILURE CAUGHT: the SP row gated on KYC (e.g. through subscribe_to_service,
    a 403 for an unverified SP), or a price row created for them (decision 4:
    their price stays off until they set it)."""
    admin, sp, category, request = await _setup(db_session, kyc)

    r = await _approve(client, admin, request.id, _body(category))
    assert r.status_code == 200, r.text

    [row] = await _sp_rows(db_session, sp.id)
    assert row.service_id == uuid.UUID(r.json()["created_service_id"])
    assert await _pricing_rows(db_session, sp.id) == []
    [audit] = await _audit_rows(db_session, request.id)
    assert (audit.details["sp_added"], audit.details["sp_kyc_status"]) == (True, kyc.value)


@pytest.mark.parametrize("account", ["deactivated", "deleted"])
async def test_approve_skips_the_sp_row_for_a_deactivated_or_deleted_account(
    client, db_session, account
):
    """FAILURE CAUGHT: a dead account given a service, or the whole approve
    refused because of it. The service is still created."""
    admin, sp, category, request = await _setup(db_session)
    user = await db_session.get(User, sp.id)
    if account == "deactivated":
        user.is_active = False
    else:
        user.deleted_at = datetime.now(UTC)
    await db_session.commit()
    body = _body(category)

    r = await _approve(client, admin, request.id, body)
    assert r.status_code == 200, r.text

    assert len(await _services_named(db_session, category.id, body["name"])) == 1
    assert await _sp_rows(db_session, sp.id) == []
    [audit] = await _audit_rows(db_session, request.id)
    assert audit.details["sp_added"] is False
    assert r.json()["sp"]["is_active"] is False


# -- refusals ---------------------------------------------------------------------


RESOLVED = [
    ServiceRequestStatus.APPROVED,
    ServiceRequestStatus.REJECTED_WITH_REASON,
    ServiceRequestStatus.REJECTED_WITH_RECOMMENDATION,
]


async def _assert_nothing_written(db, request, sp, category, name, status="PENDING"):
    assert await _services_named(db, category.id, name) == []
    assert (
        await db.scalar(
            select(func.count())
            .select_from(ServiceVariant)
            .join(Service, Service.id == ServiceVariant.service_id)
            .where(Service.name == name)
        )
        == 0
    )
    assert await _sp_rows(db, sp.id) == []
    assert await _audit_rows(db, request.id) == []
    assert (
        await db.scalar(
            select(func.count())
            .select_from(AdminAction)
            .where(
                AdminAction.action == "service.create",
                AdminAction.after_json["name"].astext == name,
            )
        )
        == 0
    )
    assert (await _reread(db, request.id)).status == status


@pytest.mark.parametrize("current", RESOLVED, ids=lambda s: s.value)
async def test_approve_on_a_resolved_request_is_409_and_writes_nothing(client, db_session, current):
    """FAILURE CAUGHT: the PENDING guard missing on approve, so a second admin
    creates a duplicate service over the first admin's resolution."""
    admin = await _admin(db_session)
    sp, category = await _sp(db_session), await _category(db_session)
    request = await _request(db_session, sp, category, status=current)
    await db_session.commit()
    body = _body(category)

    r = await _approve(client, admin, request.id, body)
    assert r.status_code == 409, r.text
    assert r.json()["code"] == "SERVICE_REQUEST_NOT_PENDING"
    assert r.json()["details"] == {"status": current.value}
    await _assert_nothing_written(db_session, request, sp, category, body["name"], current.value)


async def test_approve_unknown_request_is_404(client, db_session):
    """FAILURE CAUGHT: a missing row crashing with a 500 instead of the queue's 404."""
    admin, category = await _admin(db_session), await _category(db_session)
    await db_session.commit()

    r = await _approve(client, admin, uuid.uuid4(), _body(category))
    assert r.status_code == 404, r.text
    assert r.json()["code"] == "SERVICE_REQUEST_NOT_FOUND"


async def _with_subcategory(db, category):
    db.add(Category(name=f"Sub {_tag()}", slug=f"sub-{_tag()}", parent_id=category.id))
    await db.flush()


async def _inactive(db, category):
    category.is_active = False
    await db.flush()


REFUSALS = {
    "has-subcategories": (_with_subcategory, {}, 422, "category_id"),
    "inactive-category": (_inactive, {}, 422, "category_id"),
    "duration-14": (None, {"duration_minutes": 14}, 422, "duration_minutes"),
    "duration-481": (None, {"duration_minutes": 481}, 422, "duration_minutes"),
    "sqft-without-min-qty": (None, {"price_unit": "PER_SQFT"}, 422, "min_qty"),
    "visit-with-min-qty": (None, {"min_qty": 5}, 422, "min_qty"),
    "pct-minus-1": (None, {"commission_pct": -1}, 422, "commission_pct"),
    "pct-100": (None, {"commission_pct": 100}, 422, "commission_pct"),
    "pct-3dp": (None, {"commission_pct": "30.001"}, 422, "commission_pct"),
    "name-taken": ("taken", {}, 409, "name"),
}


@pytest.mark.parametrize("case", REFUSALS, ids=list(REFUSALS))
async def test_refused_approve_writes_nothing(client, db_session, case):
    """FAILURE CAUGHT: a refusal raised after something was flushed and not rolled
    back: a half-approved state with a service, a variant, an SP row or an audit
    row and the request still PENDING. Name-taken and sub-categories are raised
    inside create_service, after the request lock, so they prove the rollback."""
    prepare, overrides, status, field = REFUSALS[case]
    admin, sp, category, request = await _setup(db_session)
    body = _body(category, **overrides)
    if prepare == "taken":
        await _service(db_session, category, body["name"].upper())
    elif prepare is not None:
        await prepare(db_session, category)
    await db_session.commit()

    r = await _approve(client, admin, request.id, body)
    assert r.status_code == status, r.text
    assert r.json()["code"] == ("CATALOG_NAME_TAKEN" if status == 409 else "CATALOG_INVALID")
    assert r.json()["details"]["field"] == field
    if prepare == "taken":
        # Only the pre-existing service, under its own (upper-case) name.
        assert await _services_named(db_session, category.id, body["name"]) == []
        assert await _sp_rows(db_session, sp.id) == []
        assert await _audit_rows(db_session, request.id) == []
        assert (await _reread(db_session, request.id)).status == "PENDING"
    else:
        await _assert_nothing_written(db_session, request, sp, category, body["name"])


@pytest.mark.parametrize("extra", [{"is_sensitive": True}, {"icon_key": "cleaning"}])
async def test_approve_refuses_extra_fields(client, db_session, extra):
    """FAILURE CAUGHT: the body losing extra="forbid", so the dropped "Make
    sensitive?" tick (or an icon) is silently accepted and ignored."""
    admin, sp, category, request = await _setup(db_session)
    body = _body(category, **extra)

    r = await _approve(client, admin, request.id, body)
    assert r.status_code == 422, r.text
    await _assert_nothing_written(db_session, request, sp, category, body["name"])


@pytest.mark.parametrize("missing", ["duration_minutes", "commission_pct"])
async def test_approve_requires_duration_and_commission(client, db_session, missing):
    """FAILURE CAUGHT: a server default quietly picked for the commission (money)
    or the duration when the console doesn't send one."""
    admin, sp, category, request = await _setup(db_session)
    body = _body(category)
    del body[missing]

    r = await _approve(client, admin, request.id, body)
    assert r.status_code == 422, r.text
    await _assert_nothing_written(db_session, request, sp, category, body["name"])


async def test_second_approve_of_the_same_request_is_409_and_one_service_exists(db_session):
    """FAILURE CAUGHT: the FOR UPDATE on the request removed, so a double click
    (or two admins) both pass the PENDING check and create two services.

    Two sessions of their own on committed data (db_session's open transaction
    is invisible to them). A holds its transaction open after approving until B
    has started, so B really waits on the lock; a plain gather would pass with
    the lock removed."""
    admin, sp, category, request = await _setup(db_session)
    await db_session.commit()
    engine = create_async_engine(TEST_DATABASE_URL)
    sessions = async_sessionmaker(engine, expire_on_commit=False)
    body = ServiceRequestApproveBody(**_body(category))
    actor = AuditActor(admin_id=admin.id)
    a_done, b_started = asyncio.Event(), asyncio.Event()

    async def first():
        async with sessions() as s:
            await AdminServiceRequestActions(s).approve(actor, request.id, body)
            a_done.set()
            await b_started.wait()
            await asyncio.sleep(0.5)  # B reaches the lock and blocks on it.
            await s.commit()

    async def second():
        await a_done.wait()
        async with sessions() as s:
            b_started.set()
            try:
                await AdminServiceRequestActions(s).approve(actor, request.id, body)
            except ServiceRequestNotPending as refused:
                return refused
            return None

    try:
        _, refused = await asyncio.wait_for(asyncio.gather(first(), second()), timeout=30)
    finally:
        await engine.dispose()
    assert isinstance(refused, ServiceRequestNotPending)
    assert len(await _services_named(db_session, category.id, body.name)) == 1
    assert len(await _sp_rows(db_session, sp.id)) == 1


async def test_approve_runs_no_spam_check(client, db_session):
    """FAILURE CAUGHT: approve wired through _resolve's spam check. This SP has 4
    rejections in the window, so a spam check counting this resolution would ban
    them (5 resolved, 80% rejected) for having a proposal accepted."""
    admin = await _admin(db_session)
    sp, category = await _sp(db_session), await _category(db_session)
    await _set_kyc(db_session, sp, KYCStatus.VERIFIED)
    for _ in range(4):
        await _request(
            db_session,
            sp,
            category,
            status=ServiceRequestStatus.REJECTED_WITH_REASON,
            resolved_at=datetime.now(UTC) - timedelta(days=1),
        )
    request = await _request(db_session, sp, category)
    await db_session.commit()

    r = await _approve(client, admin, request.id, _body(category))
    assert r.status_code == 200, r.text
    bans = await db_session.scalars(select(SpRequestBan).where(SpRequestBan.sp_id == sp.id))
    assert list(bans.all()) == []


async def test_approve_audits_the_request_and_keeps_the_service_create_row(client, db_session):
    """FAILURE CAUGHT: the service_request.approve row missing or misshaped
    (before/after, sp_user_id, details), or create_service's own service.create
    row lost when approve calls it."""
    admin, sp, category, request = await _setup(db_session, KYCStatus.SUBMITTED)
    body = _body(category, commission_pct="27.5")

    r = await _approve(client, admin, request.id, body)
    assert r.status_code == 200, r.text
    service_id = r.json()["created_service_id"]

    [audit] = await _audit_rows(db_session, request.id)
    assert (audit.action, audit.target_type, audit.sp_user_id, audit.admin_user_id) == (
        "service_request.approve",
        "service_request",
        sp.id,
        admin.id,
    )
    assert audit.reason is None
    assert audit.before_json == {
        "status": "PENDING",
        "rejection_reason": None,
        "recommended_service_id": None,
        "created_service_id": None,
        "resolved_by": None,
        "resolved_at": None,
    }
    assert audit.after_json["status"] == "APPROVED"
    assert audit.after_json["created_service_id"] == service_id
    assert audit.after_json["resolved_by"] == str(admin.id)
    assert audit.details == {
        "service_id": service_id,
        "commission_pct": 27.5,
        "sp_added": True,
        "sp_kyc_status": "submitted",
    }
    [create] = await _audit_rows(db_session, service_id)
    assert (create.action, create.after_json["name"]) == ("service.create", body["name"])


# -- the detail -------------------------------------------------------------------


@pytest.mark.parametrize(
    ("kyc", "account", "active"),
    [
        *[(k, "live", True) for k in KYCStatus],
        (KYCStatus.VERIFIED, "deactivated", False),
        (KYCStatus.VERIFIED, "deleted", False),
    ],
    ids=[*[k.value for k in KYCStatus], "deactivated", "deleted"],
)
async def test_detail_reports_sp_kyc_status_and_account_state(
    client, db_session, kyc, account, active
):
    """FAILURE CAUGHT: kyc_status or is_active missing or wrong in the detail the
    approve dialog reads, so it promises the SP a service they won't get."""
    admin, sp, _, request = await _setup(db_session, kyc)
    user = await db_session.get(User, sp.id)
    if account == "deactivated":
        user.is_active = False
    elif account == "deleted":
        user.deleted_at = datetime.now(UTC)
    await db_session.commit()

    r = await client.get(f"{A}/{request.id}", headers=_session(admin))
    assert r.status_code == 200, r.text
    assert (r.json()["sp"]["kyc_status"], r.json()["sp"]["is_active"]) == (kyc.value, active)


async def test_catalog_create_service_still_uses_the_legacy_split(client, db_session):
    """FAILURE CAUGHT: create_service itself changed to take approve's percent,
    moving the catalog screen's own "New service" off PLATFORM_COMMISSION_PERCENT
    (default 20)."""
    admin, category = await _admin(db_session), await _category(db_session)
    await db_session.commit()
    name = f"Legacy split {_tag()}"

    r = await client.post(
        "/api/v1/admin/catalog/services",
        headers=_session(admin),
        json={
            "category_id": str(category.id),
            "name": name,
            "base_price": 299,
            "price_unit": "PER_VISIT",
        },
    )
    assert r.status_code in (200, 201), r.text
    [service] = await _services_named(db_session, category.id, name)
    [variant] = await _variants(db_session, service.id)
    assert (variant.platform_commission, variant.provider_payout) == legacy_split(299)
