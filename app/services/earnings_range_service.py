"""What SPs offering a service in a city earn a month (SVC-507).

Shown on provider onboarding right after the SP picks its services: "AC Repair
providers in Bangalore earn ₹30,000–₹45,000/month". Kept apart from the route so
a later "how am I doing vs others in my area" view reuses it.

**The corpus.** ``booking_items.provider_payout`` for the service, per SP
(``bookings.provider_id``), on bookings the SP has *earned* by the same rule as
its own earnings screen (``ProviderService._earned_filter``: COMPLETED, not
REFUNDED; cash jobs count). Not ``bookings.locked_price``, which is the
customer's pre-discount price and booking-level, so it can't be split per
service in a cart. Tips are booking-level too, so they're left out.

**When.** A booking counts by its first COMPLETED status-log row
(``ProviderService._first_completed``, as the payout dashboard and the earnings
screen do), inside ``[max(MARKETPLACE_PRICING_LIVE_AT, now - 90d), now)``.
Earlier earnings were made at fixed platform prices. Under 14 days since that
instant, the answer is ``low`` whatever the count.

**Where.** There is no city field anywhere. A city is a set of pincode prefixes
(``EARNINGS_CITY_PINCODE_PREFIXES``), matched against the booking address's
``pincode``. The query's pincode (from the device) resolves to a city the same
way; an unknown prefix is ``low``. An address without a pincode counts nowhere.

**The maths.** Per SP: ``sum × 30 / window_days`` (a month of earnings). Then the
25th and 75th percentile across SPs, interpolated linearly (as Postgres
``percentile_cont``), rounded half up to whole rupees. Fewer than 5 SPs is
``low``: below that a single outlier moves a quartile. Every ``low`` answer is
0/0, so a figure built on thin data never leaves the server.

**The cache.** The answer per ``(service_id, city)``, an hour, in Redis. Nothing
clears it. A Redis error on read or write is logged and the request is computed
uncached (the market-insights pattern).
"""

import json
import logging
import uuid
from datetime import UTC, datetime, timedelta
from decimal import ROUND_HALF_UP, Decimal

from redis.asyncio import Redis
from sqlalchemy import func, or_, select, true
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import get_settings
from app.models.address import Address
from app.models.booking import Booking
from app.models.booking_item import BookingItem
from app.models.service import Service
from app.schemas.earnings_range import EarningsRangeResponse
from app.services.provider_service import ProviderService

logger = logging.getLogger(__name__)
settings = get_settings()

CACHE_TTL_SECONDS = 3600
MIN_SP_COUNT = 5
MIN_DAYS_LIVE = 14
WINDOW_DAYS = 90
LOW_PERCENTILE, HIGH_PERCENTILE = Decimal("0.25"), Decimal("0.75")

LOW = EarningsRangeResponse(low=0, high=0, confidence="low")


def cache_key(service_id: uuid.UUID, city: str) -> str:
    return f"earnings_range:{service_id}:{city}"


def city_for_pincode(pincode: str) -> str | None:
    """The city whose prefix the pincode starts with, or None. The settings
    validator makes sure at most one does."""
    for city, prefixes in settings.EARNINGS_CITY_PINCODE_PREFIXES.items():
        if any(pincode.startswith(prefix) for prefix in prefixes):
            return city
    return None


def percentile(sorted_values: list[Decimal], p: Decimal) -> Decimal:
    """Linear interpolation between the closest ranks, as Postgres
    ``percentile_cont`` and numpy's default: rank ``p × (n − 1)``."""
    rank = p * (len(sorted_values) - 1)
    lo = int(rank)  # floor, rank >= 0
    hi = min(lo + 1, len(sorted_values) - 1)
    return sorted_values[lo] + (sorted_values[hi] - sorted_values[lo]) * (rank - lo)


def rupees(value: Decimal) -> int:
    return int(value.quantize(Decimal(1), rounding=ROUND_HALF_UP))


def earnings_range(monthly: list[Decimal]) -> EarningsRangeResponse:
    """The 25/75 range of the SPs' monthly earnings, or ``LOW`` below 5 SPs."""
    if len(monthly) < MIN_SP_COUNT:
        return LOW
    values = sorted(monthly)
    return EarningsRangeResponse(
        low=rupees(percentile(values, LOW_PERCENTILE)),
        high=rupees(percentile(values, HIGH_PERCENTILE)),
        confidence="high",
    )


class EarningsRangeService:
    def __init__(self, db: AsyncSession, redis: Redis):
        self.db = db
        self.redis = redis

    async def get_range(
        self, service_id: uuid.UUID, pincode: str, *, now: datetime | None = None
    ) -> EarningsRangeResponse:
        city = city_for_pincode(pincode)
        if city is None:
            return LOW
        # Checked before the cache, so made-up service ids write no keys.
        if not await self._is_active(service_id):
            return LOW

        key = cache_key(service_id, city)
        try:
            cached = await self.redis.get(key)
            if cached is not None:
                return EarningsRangeResponse.model_validate(json.loads(cached))
        except Exception as exc:  # never fail the request on the cache
            logger.warning("earnings_range.cache_read_failed key=%s error=%r", key, exc)

        result = await self.compute(service_id, city, now=now or datetime.now(UTC))
        try:
            await self.redis.set(key, result.model_dump_json(), ex=CACHE_TTL_SECONDS)
        except Exception as exc:  # never fail the request on the cache
            logger.warning("earnings_range.cache_write_failed key=%s error=%r", key, exc)
        return result

    async def compute(
        self, service_id: uuid.UUID, city: str, *, now: datetime
    ) -> EarningsRangeResponse:
        """The range from the DB, uncached."""
        live_at = settings.MARKETPLACE_PRICING_LIVE_AT
        if now - live_at < timedelta(days=MIN_DAYS_LIVE):
            return LOW
        if not await self._is_active(service_id):
            return LOW

        start = max(live_at, now - timedelta(days=WINDOW_DAYS))
        window_days = Decimal((now - start).total_seconds()) / Decimal(86400)
        sums = await self._sums_per_sp(service_id, city, start, now)
        return earnings_range([total * 30 / window_days for total in sums])

    async def _is_active(self, service_id: uuid.UUID) -> bool:
        active = await self.db.scalar(select(Service.is_active).where(Service.id == service_id))
        return bool(active)

    async def _sums_per_sp(
        self, service_id: uuid.UUID, city: str, start: datetime, end: datetime
    ) -> list[Decimal]:
        """Each SP's earnings from the service in the city in ``[start, end)``,
        SPs with nothing above zero left out."""
        prefixes = settings.EARNINGS_CITY_PINCODE_PREFIXES[city]
        first = ProviderService._first_completed()
        total = func.sum(BookingItem.provider_payout)
        rows = await self.db.scalars(
            select(total)
            .select_from(BookingItem)
            .join(Booking, Booking.id == BookingItem.booking_id)
            .join(Address, Address.id == Booking.consumer_address_id)
            .join(first, true())
            .where(
                BookingItem.service_id == service_id,
                Booking.provider_id.is_not(None),
                *ProviderService._earned_filter(),
                first.c.completed_at >= start,
                first.c.completed_at < end,
                or_(*(Address.pincode.startswith(prefix) for prefix in prefixes)),
            )
            .group_by(Booking.provider_id)
            .having(total > 0)
        )
        return list(rows.all())
