"""
Provider service-subscription integration tests (SVC-23).
Covers POST /providers/me/services and DELETE /providers/me/services/{id}.
"""

from uuid import uuid4

import pytest
from sqlalchemy import func, select

from app.models.category import Category
from app.models.professional import Professional
from app.models.provider_profile import KYCStatus, ProviderProfile
from app.models.provider_service import ProviderService as ProviderServiceModel
from app.models.service import Service
from tests.factories.user_factory import UserFactory


async def _seed_service(db) -> Service:
    """Insert an active Category + Service and return the Service."""
    suffix = uuid4()
    category = Category(
        name=f"Plumbing {suffix}",
        slug=f"plumbing-{suffix}",
        is_active=True,
        sort_order=1,
    )
    db.add(category)
    await db.flush()

    service = Service(
        category_id=category.id,
        name="Basic Pipe Fix",
        base_price=100.0,
        duration_minutes=60,
        is_active=True,
    )
    db.add(service)
    await db.flush()
    return service


async def _seed_provider(db, kyc_status: KYCStatus = KYCStatus.VERIFIED):
    """Create a provider User and matching ProviderProfile with given KYC status."""
    user = await UserFactory.create(db, role="provider")
    profile = ProviderProfile(user_id=user.id, kyc_status=kyc_status)
    db.add(profile)
    await db.flush()
    return user, profile


@pytest.mark.asyncio
async def test_subscribe_success(client, auth_headers, db_session):
    """Verified provider subscribes → 201, row appears in provider_services."""
    user, _ = await _seed_provider(db_session, kyc_status=KYCStatus.VERIFIED)
    service = await _seed_service(db_session)

    response = await client.post(
        "/api/v1/providers/me/services",
        json={"service_id": str(service.id)},
        headers=auth_headers(str(user.id), "provider"),
    )

    assert response.status_code == 201
    data = response.json()
    assert data["provider_id"] == str(user.id)
    assert data["service_id"] == str(service.id)

    result = await db_session.execute(
        select(ProviderServiceModel).where(
            ProviderServiceModel.provider_id == user.id,
            ProviderServiceModel.service_id == service.id,
        )
    )
    assert result.scalar_one_or_none() is not None


@pytest.mark.asyncio
async def test_subscribe_unverified_kyc(client, auth_headers, db_session):
    """SVC-507: a provider with PENDING KYC can pick services (onboarding asks
    for them before KYC).

    FAILURE CAUGHT: the KYC gate coming back, which locks the services step on
    a first run (beta has KYC auto-approve off). That it doesn't open dispatch
    is locked in test_earnings_range.py."""
    user, _ = await _seed_provider(db_session, kyc_status=KYCStatus.PENDING)
    service = await _seed_service(db_session)

    response = await client.post(
        "/api/v1/providers/me/services",
        json={"service_id": str(service.id)},
        headers=auth_headers(str(user.id), "provider"),
    )

    assert response.status_code == 201, response.text
    row = await db_session.scalar(
        select(ProviderServiceModel).where(
            ProviderServiceModel.provider_id == user.id,
            ProviderServiceModel.service_id == service.id,
        )
    )
    assert row is not None


@pytest.mark.asyncio
async def test_subscribe_no_profile(client, auth_headers, db_session):
    """SVC-507: a provider with no profile row yet gets one, with its
    Pro-for-self, exactly as ``GET /providers/me`` would make it.

    FAILURE CAUGHT: the services step (now first in onboarding) racing
    ``GET /providers/me`` and failing with PROVIDER_PROFILE_NOT_FOUND, or the
    subscribe making a second profile / no Pro-for-self."""
    user = await UserFactory.create(db_session, role="provider")
    service = await _seed_service(db_session)

    response = await client.post(
        "/api/v1/providers/me/services",
        json={"service_id": str(service.id)},
        headers=auth_headers(str(user.id), "provider"),
    )

    assert response.status_code == 201, response.text
    profiles = (
        await db_session.scalars(select(ProviderProfile).where(ProviderProfile.user_id == user.id))
    ).all()
    assert len(profiles) == 1
    assert profiles[0].kyc_status == KYCStatus.PENDING
    pros = (
        await db_session.scalars(
            select(Professional).where(
                Professional.service_provider_id == user.id, Professional.user_id == user.id
            )
        )
    ).all()
    assert len(pros) == 1

    # The profile GET /providers/me then reads is that same row.
    me = await client.get("/api/v1/providers/me", headers=auth_headers(str(user.id), "provider"))
    assert me.status_code == 200
    assert (
        await db_session.scalar(
            select(func.count())
            .select_from(ProviderProfile)
            .where(ProviderProfile.user_id == user.id)
        )
        == 1
    )


@pytest.mark.asyncio
async def test_subscribe_duplicate(client, auth_headers, db_session):
    """Already-subscribed provider → 409."""
    user, _ = await _seed_provider(db_session, kyc_status=KYCStatus.VERIFIED)
    service = await _seed_service(db_session)
    db_session.add(ProviderServiceModel(provider_id=user.id, service_id=service.id))
    await db_session.flush()

    response = await client.post(
        "/api/v1/providers/me/services",
        json={"service_id": str(service.id)},
        headers=auth_headers(str(user.id), "provider"),
    )

    assert response.status_code == 409


@pytest.mark.asyncio
async def test_subscribe_service_not_found(client, auth_headers, db_session):
    """Non-existent service_id → 404. (Coverage gap not in ticket.)"""
    user, _ = await _seed_provider(db_session, kyc_status=KYCStatus.VERIFIED)

    response = await client.post(
        "/api/v1/providers/me/services",
        json={"service_id": str(uuid4())},
        headers=auth_headers(str(user.id), "provider"),
    )

    assert response.status_code == 404


@pytest.mark.asyncio
async def test_unsubscribe_success(client, auth_headers, db_session):
    """Existing subscription → DELETE returns 204 and row is gone."""
    user, _ = await _seed_provider(db_session, kyc_status=KYCStatus.VERIFIED)
    service = await _seed_service(db_session)
    db_session.add(ProviderServiceModel(provider_id=user.id, service_id=service.id))
    await db_session.flush()

    response = await client.delete(
        f"/api/v1/providers/me/services/{service.id}",
        headers=auth_headers(str(user.id), "provider"),
    )

    assert response.status_code == 204
    assert response.content == b""

    result = await db_session.execute(
        select(ProviderServiceModel).where(
            ProviderServiceModel.provider_id == user.id,
            ProviderServiceModel.service_id == service.id,
        )
    )
    assert result.scalar_one_or_none() is None


@pytest.mark.asyncio
async def test_unsubscribe_not_found(client, auth_headers, db_session):
    """Unsubscribing from a service the provider never subscribed to → 404."""
    user, _ = await _seed_provider(db_session, kyc_status=KYCStatus.VERIFIED)
    service = await _seed_service(db_session)

    response = await client.delete(
        f"/api/v1/providers/me/services/{service.id}",
        headers=auth_headers(str(user.id), "provider"),
    )

    assert response.status_code == 404


# ------------------------------------------------------------------
# GET /providers/me/services — list current subscriptions (SVC-138)
# ------------------------------------------------------------------


@pytest.mark.asyncio
async def test_list_my_services_returns_subscriptions(client, auth_headers, db_session):
    """A provider with two subscriptions gets both back."""
    user, _ = await _seed_provider(db_session, kyc_status=KYCStatus.VERIFIED)
    s1 = await _seed_service(db_session)
    s2 = await _seed_service(db_session)
    db_session.add_all(
        [
            ProviderServiceModel(provider_id=user.id, service_id=s1.id),
            ProviderServiceModel(provider_id=user.id, service_id=s2.id),
        ]
    )
    await db_session.flush()

    response = await client.get(
        "/api/v1/providers/me/services",
        headers=auth_headers(str(user.id), "provider"),
    )

    assert response.status_code == 200
    returned = {row["service_id"] for row in response.json()}
    assert returned == {str(s1.id), str(s2.id)}


@pytest.mark.asyncio
async def test_list_my_services_empty(client, auth_headers, db_session):
    """A provider with no subscriptions gets an empty list."""
    user, _ = await _seed_provider(db_session, kyc_status=KYCStatus.VERIFIED)

    response = await client.get(
        "/api/v1/providers/me/services",
        headers=auth_headers(str(user.id), "provider"),
    )

    assert response.status_code == 200
    assert response.json() == []


@pytest.mark.asyncio
async def test_list_my_services_isolated_per_provider(client, auth_headers, db_session):
    """Provider B must NOT see provider A's subscriptions.

    Guards the privacy invariant of the endpoint: dropping the
    `WHERE provider_id =` filter in list_subscriptions would leak every
    provider's subscriptions to everyone, and this test would catch it.
    """
    provider_a, _ = await _seed_provider(db_session, kyc_status=KYCStatus.VERIFIED)
    provider_b, _ = await _seed_provider(db_session, kyc_status=KYCStatus.VERIFIED)

    a_service = await _seed_service(db_session)
    b_service = await _seed_service(db_session)
    db_session.add_all(
        [
            ProviderServiceModel(provider_id=provider_a.id, service_id=a_service.id),
            ProviderServiceModel(provider_id=provider_b.id, service_id=b_service.id),
        ]
    )
    await db_session.flush()

    response = await client.get(
        "/api/v1/providers/me/services",
        headers=auth_headers(str(provider_b.id), "provider"),
    )

    assert response.status_code == 200
    returned = {row["service_id"] for row in response.json()}
    assert returned == {str(b_service.id)}
    assert str(a_service.id) not in returned


# ---------------------------------------------------------------------------
# SVC-257 — go-online refused when service_area_center is NULL
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_set_online_true_without_geo_rejected(client, auth_headers, db_session):
    """SVC-257: going online with NULL geo makes the provider invisible to
    the PostGIS dispatch. The endpoint must refuse with the
    SERVICE_AREA_MISSING code so the app can nudge them through the
    missing wizard step.
    """
    user, profile = await _seed_provider(db_session, kyc_status=KYCStatus.VERIFIED)
    assert profile.service_area_center is None

    response = await client.patch(
        "/api/v1/providers/me/status",
        json={"is_online": True},
        headers=auth_headers(str(user.id), "provider"),
    )

    assert response.status_code == 400, response.text
    body = response.json()
    assert body.get("code") == "SERVICE_AREA_MISSING"
    # Ensure the flag stayed False — the check must happen before the mutation.
    await db_session.refresh(profile)
    assert profile.is_online is False


@pytest.mark.asyncio
async def test_set_online_false_without_geo_allowed(client, auth_headers, db_session):
    """SVC-257 regression: going OFFLINE is always allowed, geo or no geo.
    A stuck-online provider must be able to disable themselves without first
    completing their profile.
    """
    user, profile = await _seed_provider(db_session, kyc_status=KYCStatus.VERIFIED)
    profile.is_online = True  # simulate a legacy provider who slipped through
    await db_session.flush()

    response = await client.patch(
        "/api/v1/providers/me/status",
        json={"is_online": False},
        headers=auth_headers(str(user.id), "provider"),
    )

    assert response.status_code == 200, response.text
    await db_session.refresh(profile)
    assert profile.is_online is False


@pytest.mark.asyncio
async def test_set_online_true_with_geo_succeeds(client, auth_headers, db_session):
    """SVC-257 regression: the happy path — profile with geo set can go
    online normally.
    """
    from app.utils.geo import build_point_wkt

    user, profile = await _seed_provider(db_session, kyc_status=KYCStatus.VERIFIED)
    profile.service_area_center = build_point_wkt(lat=12.97, lng=77.59)  # Bengaluru
    await db_session.flush()

    response = await client.patch(
        "/api/v1/providers/me/status",
        json={"is_online": True},
        headers=auth_headers(str(user.id), "provider"),
    )

    assert response.status_code == 200, response.text
    await db_session.refresh(profile)
    assert profile.is_online is True
