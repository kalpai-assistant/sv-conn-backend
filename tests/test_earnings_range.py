"""
SVC-507: the onboarding earnings range,
``GET /providers/onboarding/earnings-range?service_id=&pincode=``, and the
subscribe gate it needed opened.

- Corpus: ``booking_items.provider_payout`` per SP for the service, on earned
  bookings (COMPLETED, not REFUNDED), by first COMPLETED log row inside
  ``[max(live_at, now - 90d), now)``, address pincode in the city's prefixes.
  Not ``locked_price``, not tips.
- Maths: per SP ``sum × 30 / window_days``; 25th / 75th percentile across SPs
  by linear interpolation; whole rupees, half up.
- ``low`` (always 0/0): fewer than 5 SPs, under 14 days since live_at, an
  unknown pincode prefix, an unknown or inactive service.
- 400 ``INVALID_PARAMS`` on a missing or malformed param; provider only.
- Cache: an hour per (service, city); a Redis error never fails the request.
- Gate: an unverified SP may subscribe, and is still matched nowhere.
"""

import uuid
from datetime import UTC, datetime, timedelta
from decimal import Decimal

import pytest
from pydantic import ValidationError
from sqlalchemy import delete, update

from app.config import Settings, get_settings
from app.models.address import Address
from app.models.booking import Booking, BookingStatus, PaymentMethod, PaymentStatus
from app.models.booking_item import BookingItem
from app.models.booking_status_log import BookingStatusLog
from app.models.provider_profile import KYCStatus, ProviderProfile
from app.models.provider_service import ProviderService as ProviderServiceModel
from app.models.service import Service
from app.services.earnings_range_service import (
    EarningsRangeService,
    cache_key,
    city_for_pincode,
    earnings_range,
)
from app.services.provider_matching import broadcast_recipients_stmt
from tests.factories.booking_factory import BookingFactory
from tests.factories.user_factory import UserFactory
from tests.test_service_ranking import HERE, LAT, LNG, _service, _sp

URL = "/api/v1/providers/onboarding/earnings-range"
NOW = datetime(2027, 1, 15, 6, 30, tzinfo=UTC)
BLR = "560037"  # Bangalore
PUNE = "411014"


@pytest.fixture(autouse=True)
async def _clean_cache(redis_client):
    yield
    keys = [k async for k in redis_client.scan_iter("earnings_range:*")]
    if keys:
        await redis_client.delete(*keys)


@pytest.fixture
def live_since(monkeypatch):
    """Set MARKETPLACE_PRICING_LIVE_AT to ``days`` before ``at``."""

    def _set(days: float, at: datetime = NOW) -> None:
        monkeypatch.setattr(
            get_settings(), "MARKETPLACE_PRICING_LIVE_AT", at - timedelta(days=days)
        )

    return _set


@pytest.fixture
async def consumer(db_session):
    return await UserFactory.create(db_session, role="consumer")


async def _sp_user(db):
    user = await UserFactory.create(db, role="provider")
    db.add(ProviderProfile(user_id=user.id, kyc_status=KYCStatus.VERIFIED))
    await db.flush()
    return user


async def _job(
    db,
    sp,
    consumer,
    service,
    payout,
    *,
    completed_at: datetime,
    pincode: str | None = BLR,
    status: BookingStatus = BookingStatus.COMPLETED,
    payment_status: PaymentStatus = PaymentStatus.PAID,
    payment_method: PaymentMethod = PaymentMethod.ONLINE,
    extra_service=None,
    extra_payout=0,
    locked_price=None,
    tip=0,
):
    """One booking for ``sp`` whose item for ``service`` pays ``payout``, with
    its COMPLETED log row at ``completed_at`` (none if not COMPLETED)."""
    address = Address(user_id=consumer.id, label="home", full_address="x", pincode=pincode)
    db.add(address)
    await db.flush()
    ids = [service.id] + ([extra_service.id] if extra_service is not None else [])
    booking = await BookingFactory.create(
        db,
        consumer_id=consumer.id,
        provider_id=sp.id,
        item_service_ids=ids,
        address_id=address.id,
        status=status,
        payment_status=payment_status,
        payment_method=payment_method,
        service_amount=float(payout + extra_payout) * 2,
        provider_payout=float(payout + extra_payout),
    )
    await db.execute(
        update(BookingItem)
        .where(BookingItem.booking_id == booking.id, BookingItem.service_id == service.id)
        .values(provider_payout=Decimal(payout))
    )
    if extra_service is not None:
        await db.execute(
            update(BookingItem)
            .where(
                BookingItem.booking_id == booking.id,
                BookingItem.service_id == extra_service.id,
            )
            .values(provider_payout=Decimal(extra_payout))
        )
    values = {"tip_amount": Decimal(tip)}
    if locked_price is not None:
        values["locked_price"] = Decimal(locked_price)
    await db.execute(update(Booking).where(Booking.id == booking.id).values(**values))
    if status == BookingStatus.COMPLETED:
        log = BookingStatusLog(
            booking_id=booking.id,
            from_status=BookingStatus.IN_PROGRESS.value,
            to_status=BookingStatus.COMPLETED.value,
            changed_by=sp.id,
        )
        db.add(log)
        await db.flush()
        log.created_at = completed_at
    await db.flush()
    return booking


async def _sps_earning(db, consumer, service, payouts, *, ago=timedelta(days=3), at=NOW, **kw):
    """One SP per payout, each with one job ``ago`` before ``at``."""
    for payout in payouts:
        sp = await _sp_user(db)
        await _job(db, sp, consumer, service, payout, completed_at=at - ago, **kw)


async def _range(db, redis_client, service, city="bangalore"):
    return (
        await EarningsRangeService(db, redis_client).compute(service.id, city, now=NOW)
    ).model_dump()


# --- the maths ----------------------------------------------------------------


def test_quartiles_interpolate_between_ranks():
    """FAILURE CAUGHT: nearest-rank (or numpy-less "index = n/4") percentiles,
    which on 10 uneven earners give 3000/34000 instead of 3500/30750."""
    values = [1000, 2000, 3000, 5000, 8000, 13000, 21000, 34000, 55000, 89000]
    got = earnings_range([Decimal(v) for v in reversed(values)])  # order-independent
    assert got.model_dump() == {"low": 3500, "high": 30750, "confidence": "high"}


def test_rupees_round_half_up():
    """FAILURE CAUGHT: Python's banker's rounding (or int truncation) shaving a
    rupee off: p25 of [0, 1, 2, 3, 4] × 0.5 → 0.5 must be 1, p75 1.5 → 2."""
    got = earnings_range([Decimal("0.5") * v for v in range(5)])
    assert (got.low, got.high) == (1, 2)


def test_pincode_resolves_by_prefix_and_an_unknown_one_is_none():
    """FAILURE CAUGHT: an unmapped pincode falling through to some default
    city, so Delhi SPs are shown Bangalore money."""
    assert city_for_pincode("560001") == "bangalore"
    assert city_for_pincode("411001") == "pune"
    assert city_for_pincode("110001") is None


@pytest.mark.parametrize(
    "prefixes",
    [{"a": ["56"], "b": ["560"]}, {"a": ["560", "5601"]}, {"a": ["56x"]}, {"a": ["5600011"]}],
)
def test_overlapping_or_malformed_prefixes_are_refused_at_startup(prefixes):
    """FAILURE CAUGHT: a config where one pincode matches two cities (first
    match wins, silently) or a prefix that can never match."""
    with pytest.raises(ValidationError):
        Settings(EARNINGS_CITY_PINCODE_PREFIXES=prefixes)


def test_a_live_at_without_a_utc_offset_is_refused_at_startup():
    """FAILURE CAUGHT: a naive MARKETPLACE_PRICING_LIVE_AT from the env
    (``2026-11-29T18:33``) making every request a 500 on the aware-vs-naive
    comparison, instead of failing the deploy."""
    with pytest.raises(ValidationError):
        Settings(MARKETPLACE_PRICING_LIVE_AT=datetime(2026, 11, 29, 18, 33))


# --- the corpus (service.compute at a fixed NOW) ------------------------------


async def test_ten_sps_give_their_25_75_range(db_session, redis_client, consumer, live_since):
    """FAILURE CAUGHT: the SQL grouping or the 30-day normalisation going wrong
    end to end (window exactly 30 days, so monthly = the sum)."""
    live_since(30)
    service = await _service(db_session)
    await _sps_earning(
        db_session,
        consumer,
        service,
        [1000, 2000, 3000, 5000, 8000, 13000, 21000, 34000, 55000, 89000],
    )
    assert await _range(db_session, redis_client, service) == {
        "low": 3500,
        "high": 30750,
        "confidence": "high",
    }


async def test_three_sps_is_low(db_session, redis_client, consumer, live_since):
    """FAILURE CAUGHT: the N < 5 threshold not applied, so one outlier sets a
    quartile shown to every new SP."""
    live_since(30)
    service = await _service(db_session)
    await _sps_earning(db_session, consumer, service, [1000, 2000, 90000])
    assert await _range(db_session, redis_client, service) == {
        "low": 0,
        "high": 0,
        "confidence": "low",
    }


async def test_an_empty_bucket_is_low(db_session, redis_client, live_since):
    """FAILURE CAUGHT: a crash (IndexError) on no SPs at all, the launch-day
    state of every bucket."""
    live_since(30)
    service = await _service(db_session)
    assert await _range(db_session, redis_client, service) == {
        "low": 0,
        "high": 0,
        "confidence": "low",
    }


async def test_under_14_days_live_is_low_whatever_the_count(
    db_session, redis_client, consumer, live_since
):
    """FAILURE CAUGHT: the maturity rule missing, so a week of data is
    multiplied up into a "monthly" figure."""
    live_since(13)
    service = await _service(db_session)
    await _sps_earning(db_session, consumer, service, [1000, 2000, 3000, 4000, 5000, 6000])
    assert (await _range(db_session, redis_client, service))["confidence"] == "low"


async def test_each_sp_is_normalised_to_30_days(db_session, redis_client, consumer, live_since):
    """FAILURE CAUGHT: a raw window sum shown as "per month": over a 60-day
    window, 600..3000 must read as 300..1500 a month."""
    live_since(60)
    service = await _service(db_session)
    await _sps_earning(db_session, consumer, service, [600, 1200, 1800, 2400, 3000])
    assert await _range(db_session, redis_client, service) == {
        "low": 600,
        "high": 1200,
        "confidence": "high",
    }


async def test_window_is_capped_at_90_days(db_session, redis_client, consumer, live_since):
    """FAILURE CAUGHT: the window running from live_at for ever (old earnings
    never age out), or the divisor still being days since live_at once the
    90-day cap applies."""
    live_since(200)
    service = await _service(db_session)
    await _sps_earning(db_session, consumer, service, [900, 1800, 2700, 3600, 4500])
    # 100 days ago: outside the 90-day window, would double the low SPs.
    await _sps_earning(db_session, consumer, service, [99999] * 5, ago=timedelta(days=100))
    assert await _range(db_session, redis_client, service) == {
        "low": 600,  # 1800 × 30 / 90
        "high": 1200,  # 3600 × 30 / 90
        "confidence": "high",
    }


async def test_item_payout_counts_not_locked_price_or_tip(
    db_session, redis_client, consumer, live_since
):
    """FAILURE CAUGHT: summing ``bookings.locked_price`` (the customer's price),
    ``bookings.provider_payout`` (the whole cart) or the tip into a service's
    earnings. Each SP's cart pays 1000 for this service, 5000 for another one,
    has a locked price of 20000 and a 300 tip: only the 1000 is this service's."""
    live_since(30)
    service = await _service(db_session)
    other = await _service(db_session)
    await _sps_earning(
        db_session,
        consumer,
        service,
        [1000] * 5,
        extra_service=other,
        extra_payout=5000,
        locked_price=20000,
        tip=300,
    )
    assert await _range(db_session, redis_client, service) == {
        "low": 1000,
        "high": 1000,
        "confidence": "high",
    }


async def test_only_earned_bookings_in_window_and_city_count(
    db_session, redis_client, consumer, live_since
):
    """FAILURE CAUGHT: a scope leak. Five SPs earn 1000 inside the scope; a
    sixth SP's jobs are each outside it in one way (before live_at, refunded,
    not completed, a Pune address, no pincode). Counting any of them makes 6
    SPs and moves the 75th percentile."""
    live_since(30)
    service = await _service(db_session)
    await _sps_earning(db_session, consumer, service, [1000] * 5)
    outsider = await _sp_user(db_session)
    for kw in (
        {"completed_at": NOW - timedelta(days=31)},
        {"completed_at": NOW - timedelta(days=1), "payment_status": PaymentStatus.REFUNDED},
        {"completed_at": NOW - timedelta(days=1), "status": BookingStatus.IN_PROGRESS},
        {"completed_at": NOW - timedelta(days=1), "pincode": PUNE},
        {"completed_at": NOW - timedelta(days=1), "pincode": None},
    ):
        await _job(db_session, outsider, consumer, service, 90000, **kw)
    assert await _range(db_session, redis_client, service) == {
        "low": 1000,
        "high": 1000,
        "confidence": "high",
    }
    # And the Pune job is Pune's: one SP there, so low.
    assert (await _range(db_session, redis_client, service, "pune"))["confidence"] == "low"


async def test_cash_jobs_count(db_session, redis_client, consumer, live_since):
    """FAILURE CAUGHT: reusing the payout (owed) filter, which drops cash jobs
    and understates what SPs earn (tracking Q-D: cash counts)."""
    live_since(30)
    service = await _service(db_session)
    await _sps_earning(db_session, consumer, service, [1000] * 5, payment_method=PaymentMethod.CASH)
    assert (await _range(db_session, redis_client, service))["confidence"] == "high"


async def test_an_inactive_service_is_low(db_session, redis_client, consumer, live_since):
    """FAILURE CAUGHT: a switched-off service still advertising earnings."""
    live_since(30)
    service = await _service(db_session)
    await _sps_earning(db_session, consumer, service, [1000] * 5)
    await db_session.execute(
        update(Service).where(Service.id == service.id).values(is_active=False)
    )
    assert (await _range(db_session, redis_client, service))["confidence"] == "low"


# --- the endpoint -------------------------------------------------------------


@pytest.fixture
async def provider_headers(db_session, auth_headers):
    sp = await UserFactory.create(db_session, role="provider")
    return auth_headers(str(sp.id), "provider")


async def test_endpoint_returns_the_range(
    client, db_session, consumer, provider_headers, live_since
):
    """FAILURE CAUGHT: the route not wired to the service (or the clock), seen
    from the app: live 30 days before the real now."""
    now = datetime.now(UTC)
    live_since(30, at=now)
    service = await _service(db_session)
    for payout in (1000, 2000, 3000, 4000, 5000):
        sp = await _sp_user(db_session)
        await _job(db_session, sp, consumer, service, payout, completed_at=now - timedelta(days=2))
    resp = await client.get(
        URL, params={"service_id": str(service.id), "pincode": BLR}, headers=provider_headers
    )
    assert resp.status_code == 200, resp.text
    # The window is a hair over 30 days by the time the request runs.
    assert resp.json() == {"low": 2000, "high": 4000, "confidence": "high"}


async def test_unknown_city_or_service_is_low_not_an_error(
    client, db_session, provider_headers, live_since
):
    """FAILURE CAUGHT: a 404/500 the app would have to special-case; tracking
    Q-C: both are low 0/0 so the app shows its placeholder."""
    live_since(30, at=datetime.now(UTC))
    service = await _service(db_session)
    for params in (
        {"service_id": str(service.id), "pincode": "110001"},
        {"service_id": str(uuid.uuid4()), "pincode": BLR},
    ):
        resp = await client.get(URL, params=params, headers=provider_headers)
        assert resp.status_code == 200, resp.text
        assert resp.json() == {"low": 0, "high": 0, "confidence": "low"}


async def test_a_made_up_service_id_writes_no_cache_key(
    client, provider_headers, redis_client, live_since
):
    """FAILURE CAUGHT: every random UUID a caller sends leaving an hour-long
    Redis key behind (unbounded keys from one client)."""
    live_since(30, at=datetime.now(UTC))
    made_up = uuid.uuid4()
    resp = await client.get(
        URL, params={"service_id": str(made_up), "pincode": BLR}, headers=provider_headers
    )
    assert resp.json()["confidence"] == "low"
    assert await redis_client.exists(cache_key(made_up, "bangalore")) == 0


@pytest.mark.parametrize(
    "params",
    [
        {"pincode": BLR},
        {"service_id": "not-a-uuid", "pincode": BLR},
        {"service_id": "SERVICE"},
        {"service_id": "SERVICE", "pincode": "56003"},
        {"service_id": "SERVICE", "pincode": "5600377"},
        {"service_id": "SERVICE", "pincode": "56003a"},
    ],
)
async def test_a_missing_or_malformed_param_is_400(client, provider_headers, params):
    """FAILURE CAUGHT: FastAPI's default 422, or a malformed pincode quietly
    treated as an unknown city."""
    params = {k: (str(uuid.uuid4()) if v == "SERVICE" else v) for k, v in params.items()}
    resp = await client.get(URL, params=params, headers=provider_headers)
    assert resp.status_code == 400, resp.text
    assert resp.json()["code"] == "INVALID_PARAMS"


async def test_a_consumer_is_refused(client, db_session, auth_headers, consumer):
    """FAILURE CAUGHT: the endpoint open to any logged-in user."""
    resp = await client.get(
        URL,
        params={"service_id": str(uuid.uuid4()), "pincode": BLR},
        headers=auth_headers(str(consumer.id), "consumer"),
    )
    assert resp.status_code == 403


async def test_the_answer_is_cached_per_service_and_city(
    client, db_session, consumer, provider_headers, redis_client, live_since
):
    """FAILURE CAUGHT: no cache (the window query on every onboarding), or a
    key that ignores the city or service. A second pincode in the same city
    reuses the answer; new jobs don't show until the key expires."""
    now = datetime.now(UTC)
    live_since(30, at=now)
    service = await _service(db_session)
    await _sps_earning(db_session, consumer, service, [1000] * 5, at=now)
    first = await client.get(
        URL, params={"service_id": str(service.id), "pincode": BLR}, headers=provider_headers
    )
    assert first.json()["confidence"] == "high"
    ttl = await redis_client.ttl(cache_key(service.id, "bangalore"))
    assert 3500 < ttl <= 3600

    for _ in range(5):
        sp = await _sp_user(db_session)
        await _job(db_session, sp, consumer, service, 9000, completed_at=now - timedelta(days=1))
    again = await client.get(
        URL, params={"service_id": str(service.id), "pincode": "560001"}, headers=provider_headers
    )
    assert again.json() == first.json()


class _BrokenRedis:
    async def get(self, *a, **kw):
        raise ConnectionError("redis down")

    async def set(self, *a, **kw):
        raise ConnectionError("redis down")


async def test_a_redis_outage_never_fails_the_request(db_session, consumer, live_since, caplog):
    """FAILURE CAUGHT: a Redis blip turning onboarding's range into a 500."""
    live_since(30)
    service = await _service(db_session)
    await _sps_earning(db_session, consumer, service, [1000] * 5)
    got = await EarningsRangeService(db_session, _BrokenRedis()).get_range(service.id, BLR, now=NOW)
    assert got.confidence == "high"
    assert "earnings_range.cache_read_failed" in caplog.text
    assert "earnings_range.cache_write_failed" in caplog.text


# --- the subscribe gate -------------------------------------------------------


async def test_an_unverified_subscribed_sp_is_matched_nowhere(
    client, db_session, auth_headers, redis_client
):
    """FAILURE CAUGHT: dropping the KYC check from subscribe (SVC-507) opening
    dispatch: some matching path relied on that gate instead of its own
    ``kyc_verified`` stage. An SP that is online, in the area, has a token and
    a price, subscribed through the API while PENDING, must get no broadcast
    and show on no tile or pick-your-SP sheet. Verifying the same SP makes it
    appear on all three, so the test can't pass vacuously."""
    service = await _service(db_session)
    sp = await _sp(db_session, service, point=HERE, kyc=KYCStatus.PENDING)
    await db_session.execute(
        delete(ProviderServiceModel).where(ProviderServiceModel.provider_id == sp.id)
    )
    await db_session.flush()
    resp = await client.post(
        "/api/v1/providers/me/services",
        json={"service_id": str(service.id)},
        headers=auth_headers(str(sp.id), "provider"),
    )
    assert resp.status_code == 201, resp.text

    consumer = await UserFactory.create(db_session, role="consumer")
    consumer_headers = auth_headers(str(consumer.id), "consumer")

    async def matched() -> tuple[bool, bool, bool]:
        keys = [k async for k in redis_client.scan_iter("service_from_prices:*")]
        if keys:
            await redis_client.delete(*keys)
        recipients = await db_session.scalars(
            broadcast_recipients_stmt([service.id], HERE, uuid.uuid4())
        )
        offered = sp.id in {user.id for user in recipients.all()}
        tiles = await client.get(
            "/api/v1/services/from-prices",
            params={"lat": LAT, "lng": LNG},
            headers=consumer_headers,
        )
        assert tiles.status_code == 200, tiles.text
        served = {t["service_id"]: t["served"] for t in tiles.json()}[str(service.id)]
        sheet = await client.get(
            f"/api/v1/services/{service.id}/providers",
            params={"lat": LAT, "lng": LNG},
            headers=consumer_headers,
        )
        assert sheet.status_code == 200, sheet.text
        listed = str(sp.id) in sheet.text
        return offered, served, listed

    assert await matched() == (False, False, False)

    await db_session.execute(
        update(ProviderProfile)
        .where(ProviderProfile.user_id == sp.id)
        .values(kyc_status=KYCStatus.VERIFIED)
    )
    await db_session.flush()
    assert await matched() == (True, True, True)
