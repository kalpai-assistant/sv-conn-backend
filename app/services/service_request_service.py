"""SVC-436: the quota and spam-ban rules for SP service requests.

SVC-438 adds ``submit`` (the SP app's ``POST /providers/me/service-requests``,
which calls ``can_sp_submit_request``) and ``pending_summary`` (a lock-free read
for the form's states).

Two helpers, both called by later stories, never by a route directly:

* ``can_sp_submit_request``: SA3 calls it before inserting a request. SA3 maps
  ``SP_REQUEST_BANNED`` to 423 and ``REQUEST_QUOTA_EXCEEDED`` to 429. The rate
  limiter also returns 429, so a client must tell them apart by ``code``.
* ``trigger_spam_check_on_rejection``: SA5-SA7 call it after writing a
  rejection. It runs on rejection, not on submission, so an SP is never banned
  mid-submit. Only plain rejections count toward it (SVC-508).

SVC-508 adds ``active_sp_ban``, the SP's active ban as the admin sees it (the
request detail and the SP page). An admin's clear
(``AdminServiceRequestActions.clear_ban``) sets ``cleared_at``, which ends the
ban and starts a fresh window here.

**Locking.** Both lock the SP's ``provider_profiles`` row (``FOR UPDATE``), so
two concurrent submits can't both see 4 PENDING and make 6, and two concurrent
rejections can't both insert a ban. The lock lasts only until the *caller's*
transaction ends. The caller must do its write (insert the request, or write the
rejection) in the same transaction as the helper, and commit after it.

The thresholds are constants, not config: they are a product decision to review,
not an ops knob.

"now" is Postgres ``now()``, read once per call. That is the transaction's start
time, so every comparison and the new ``banned_until`` use one clock.
"""

import uuid
from dataclasses import asdict
from datetime import datetime, timedelta
from typing import NamedTuple

from fastapi import status
from sqlalchemy import and_, case, func, or_, select, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased

from app.exceptions import AppException, ProviderNotFound
from app.models.category import Category
from app.models.provider_profile import ProviderProfile
from app.models.provider_service import ProviderService as ProviderServiceModel
from app.models.service import Service
from app.models.service_request import ServiceRequest, ServiceRequestStatus
from app.models.sp_request_ban import SpRequestBan
from app.schemas.admin_service_request import AdminSpActiveBan
from app.schemas.catalog_similarity import SimilarityHitResponse
from app.schemas.service_request import (
    ServiceRequestSubmit,
    ServiceRequestSummary,
    SpServiceRequestListItem,
)
from app.services.catalog_similarity import CatalogSimilarityDetector
from app.services.marketplace_events import record_server_event

MAX_PENDING_REQUESTS = 5
BAN_REJECTED_COUNT = 10
BAN_MIN_RESOLVED = 5
# A ban needs rejected / resolved > 7/10, compared in integers so exactly 70%
# can never round into a ban.
BAN_RATE_NUMERATOR = 7
BAN_RATE_DENOMINATOR = 10
BAN_DAYS = 30

SP_REQUEST_BANNED = "SP_REQUEST_BANNED"
REQUEST_QUOTA_EXCEEDED = "REQUEST_QUOTA_EXCEEDED"

# SVC-508: only a plain rejection counts toward the spam ban. A rejection with a
# recommendation means "this already exists", not spam, so it counts as resolved
# but not as rejected. Deliberately not REJECTED_STATUSES: that tuple is also the
# admin list's "rejected" filter, which keeps both kinds.
_BAN_COUNTED = [ServiceRequestStatus.REJECTED_WITH_REASON.value]

# SVC-438: submit refuses a catalog service this close, unless the SP confirmed
# "mine is different". Much stricter than the detector's inline 0.3 / 0.4.
DUPLICATE_SCORE = 0.8
# The duplicate check asks the detector for this many hits before keeping the
# catalog ones, so other SPs' pending requests can't crowd a catalog hit out of
# the top 5. similarity() scans every row anyway (same idea as SVC-440's
# SIMILARITY_FETCH_LIMIT).
DUPLICATE_FETCH_LIMIT = 50
DUPLICATE_HITS_SHOWN = 3

SUBMITTED_EVENT = "service_request.submitted"

SERVICE_REQUEST_INVALID = "SERVICE_REQUEST_INVALID"
SERVICE_REQUEST_LIKELY_DUPLICATE = "SERVICE_REQUEST_LIKELY_DUPLICATE"

# SVC-439: the SP tracker's error codes. NOT_FOUND is the admin routes' code
# too; another SP's request is "not found", so its existence never leaks.
SERVICE_REQUEST_NOT_FOUND = "SERVICE_REQUEST_NOT_FOUND"
SERVICE_REQUEST_NOT_RESOLVED = "SERVICE_REQUEST_NOT_RESOLVED"
SERVICE_REQUEST_NOT_RECOMMENDATION = "SERVICE_REQUEST_NOT_RECOMMENDATION"
SERVICE_REQUEST_ALREADY_ADOPTED = "SERVICE_REQUEST_ALREADY_ADOPTED"
RECOMMENDED_SERVICE_INACTIVE = "RECOMMENDED_SERVICE_INACTIVE"

# SVC-439: a dismissed request moves to the tracker's Archived section this long
# after the dismiss. An adopted one moves at once.
ARCHIVE_AFTER_DISMISS = timedelta(days=7)

_CreatedService = aliased(Service)
_RecommendedService = aliased(Service)


class ServiceRequestBanned(AppException):
    def __init__(self, banned_until: datetime):
        super().__init__(
            "You're temporarily blocked from new service requests",
            status_code=status.HTTP_423_LOCKED,
            code=SP_REQUEST_BANNED,
            details={"banned_until": banned_until.isoformat()},
        )


class ServiceRequestQuotaExceeded(AppException):
    """429 like the rate limiter; a client tells them apart by ``code``."""

    def __init__(self):
        super().__init__(
            f"You have {MAX_PENDING_REQUESTS} pending requests",
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            code=REQUEST_QUOTA_EXCEEDED,
            details={"max_pending": MAX_PENDING_REQUESTS},
        )


class ServiceRequestInvalid(AppException):
    def __init__(self, field: str, message: str):
        super().__init__(
            message,
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            code=SERVICE_REQUEST_INVALID,
            details={"field": field},
        )


class ServiceRequestLikelyDuplicate(AppException):
    def __init__(self, hits: list[dict]):
        super().__init__(
            "Looks like this service might already exist",
            status_code=status.HTTP_409_CONFLICT,
            code=SERVICE_REQUEST_LIKELY_DUPLICATE,
            details={"hits": hits},
        )


class SpServiceRequestNotFound(AppException):
    def __init__(self):
        super().__init__(
            "Service request not found",
            status_code=status.HTTP_404_NOT_FOUND,
            code=SERVICE_REQUEST_NOT_FOUND,
        )


class SpServiceRequestConflict(AppException):
    def __init__(self, message: str, code: str):
        super().__init__(message, status_code=status.HTTP_409_CONFLICT, code=code)


class RecommendedServiceInactive(AppException):
    def __init__(self):
        super().__init__(
            "The suggested service is no longer offered",
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            code=RECOMMENDED_SERVICE_INACTIVE,
        )


class SubmitCheck(NamedTuple):
    """``allowed, reason, banned_until = ...``. ``reason`` is None when allowed.
    ``banned_until`` is set only for ``SP_REQUEST_BANNED``, for the 423 body."""

    allowed: bool
    reason: str | None
    banned_until: datetime | None = None


class ServiceRequestService:
    def __init__(self, db: AsyncSession):
        self.db = db

    async def can_sp_submit_request(self, sp_id: uuid.UUID) -> SubmitCheck:
        """Can this SP submit a new request? An active ban comes first, then the
        pending quota.

        Locks the SP's ``provider_profiles`` row until the caller's transaction
        ends, so the caller must insert the request in that same transaction.
        Raises ``ProviderNotFound`` if ``sp_id`` is not an SP.
        """
        await self._lock_sp(sp_id)
        now = await self._now()

        banned_until = await self._active_ban_until(sp_id, now)
        if banned_until is not None:
            return SubmitCheck(False, SP_REQUEST_BANNED, banned_until)

        pending = await self.db.scalar(
            select(func.count())
            .select_from(ServiceRequest)
            .where(
                ServiceRequest.sp_id == sp_id,
                ServiceRequest.status == ServiceRequestStatus.PENDING.value,
            )
        )
        if pending >= MAX_PENDING_REQUESTS:
            return SubmitCheck(False, REQUEST_QUOTA_EXCEEDED)
        return SubmitCheck(True, None)

    async def submit(
        self,
        sp_id: uuid.UUID,
        body: ServiceRequestSubmit,
        detector: CatalogSimilarityDetector,
    ) -> ServiceRequest:
        """SVC-438: file a PENDING request for this SP, or raise.

        In order, in the caller's transaction: lock + ban (423) + quota (429),
        then the category (422), then the duplicate check (409, skipped by
        ``confirmed_unique``), then the insert and its
        ``service_request.submitted`` event (SVC-443). The SP row stays locked until
        the caller commits, so parallel submits can't pass the quota together.
        The caller commits.
        """
        check = await self.can_sp_submit_request(sp_id)
        if check.reason == SP_REQUEST_BANNED:
            raise ServiceRequestBanned(check.banned_until)
        if not check.allowed:
            raise ServiceRequestQuotaExceeded()

        await self._check_request_category(body.proposed_category_id)

        # SVC-443: run the detector on every submit, also a confirmed one, so
        # the submitted event can record what the SP app showed for this text.
        hits = await detector.find_similar(
            body.proposed_name,
            body.proposed_description,
            category_id=body.proposed_category_id,
            limit=DUPLICATE_FETCH_LIMIT,
            requesting_sp_id=sp_id,
        )
        if not body.confirmed_unique:
            duplicates = [h for h in hits if h.source == "catalog" and h.score >= DUPLICATE_SCORE][
                :DUPLICATE_HITS_SHOWN
            ]
            if duplicates:
                raise ServiceRequestLikelyDuplicate(
                    [SimilarityHitResponse(**asdict(h)).model_dump(mode="json") for h in duplicates]
                )

        request = ServiceRequest(
            sp_id=sp_id,
            proposed_name=body.proposed_name,
            proposed_description=body.proposed_description,
            proposed_category_id=body.proposed_category_id,
            proposed_price=body.proposed_price,
            proposed_price_unit=body.proposed_price_unit.value,
            status=ServiceRequestStatus.PENDING.value,
        )
        self.db.add(request)
        await self.db.flush()
        await self.db.refresh(request)
        # SVC-443: the similarity hit rate's data. The detector sorts every hit
        # and the SP app shows its top 3, so the first 3 here are what it showed
        # for the final text. Same transaction: a rolled-back submit leaves none.
        await record_server_event(
            self.db,
            SUBMITTED_EVENT,
            sp_id=sp_id,
            user_id=sp_id,
            payload={
                "service_request_id": str(request.id),
                "shown_hits": len(hits[:DUPLICATE_HITS_SHOWN]),
                "top_score": hits[0].score if hits else None,
                "confirmed_unique": body.confirmed_unique,
            },
        )
        return request

    async def pending_summary(self, sp_id: uuid.UUID) -> ServiceRequestSummary:
        """SVC-438: pending count, the limit and any active ban, for the SP
        app's form states. A plain read: takes no lock, so it never queues
        behind a submit. Raises ``ProviderNotFound`` if ``sp_id`` is not an SP.
        """
        await self._require_sp(sp_id)
        now = await self._now()
        is_pending = ServiceRequest.status == ServiceRequestStatus.PENDING.value
        pending, unseen = (
            await self.db.execute(
                select(
                    func.count().filter(is_pending),
                    # SVC-439: the badge.
                    func.count().filter(~is_pending, ServiceRequest.sp_seen_at.is_(None)),
                ).where(ServiceRequest.sp_id == sp_id)
            )
        ).one()
        return ServiceRequestSummary(
            pending_count=pending,
            max_pending=MAX_PENDING_REQUESTS,
            banned_until=await self._active_ban_until(sp_id, now),
            unseen_resolved_count=unseen,
        )

    # -- SVC-439: the SP app's tracker -------------------------------------

    async def list_for_sp(self, sp_id: uuid.UUID) -> list[SpServiceRequestListItem]:
        """The SP's requests, newest first, with the names and active flags of
        the created and recommended services. One query. Raises
        ``ProviderNotFound`` if ``sp_id`` is not an SP."""
        await self._require_sp(sp_id)
        return await self._items(ServiceRequest.sp_id == sp_id)

    async def mark_seen(self, sp_id: uuid.UUID) -> int:
        """Stamp ``sp_seen_at`` on the SP's resolved, unseen requests. Idempotent.
        Returns the unseen count afterwards (0). The caller commits."""
        await self._require_sp(sp_id)
        await self.db.execute(
            update(ServiceRequest)
            .where(
                ServiceRequest.sp_id == sp_id,
                ServiceRequest.status != ServiceRequestStatus.PENDING.value,
                ServiceRequest.sp_seen_at.is_(None),
            )
            .values(sp_seen_at=func.now())
            .execution_options(synchronize_session=False)
        )
        return 0

    async def dismiss(self, sp_id: uuid.UUID, request_id: uuid.UUID) -> SpServiceRequestListItem:
        """Stamp ``sp_dismissed_at`` on a resolved request; a repeat keeps the
        first stamp. 404 if it isn't this SP's, 409 while PENDING. The caller
        commits."""
        request = await self._own_locked(sp_id, request_id)
        if request.status == ServiceRequestStatus.PENDING.value:
            raise SpServiceRequestConflict(
                "A pending request can't be dismissed", SERVICE_REQUEST_NOT_RESOLVED
            )
        if request.sp_dismissed_at is None:
            request.sp_dismissed_at = await self._now()
            await self.db.flush()
        (item,) = await self._items(ServiceRequest.id == request_id)
        return item

    async def adopt_recommendation(self, sp_id: uuid.UUID, request_id: uuid.UUID) -> uuid.UUID:
        """ "Use this instead": add the admin's recommended service to the SP and
        stamp ``adopted_at``. Returns that service's id.

        Inserts ``provider_services`` directly, like SVC-441's approve, not via
        ``subscribe_to_service``: it resolves the SP's own request, so it works
        before KYC is verified (Jira 14999 #5). Already subscribed → no insert.
        No price row (the SP prices per variant) and no ``status`` change
        (SVC-443's approval metrics read it). 404 if it isn't this SP's; 409
        unless REJECTED_WITH_RECOMMENDATION and not yet adopted; 422 if the
        recommended service is switched off. The caller commits.
        """
        request = await self._own_locked(sp_id, request_id)
        if request.status != ServiceRequestStatus.REJECTED_WITH_RECOMMENDATION.value:
            raise SpServiceRequestConflict(
                "This request has no suggested service", SERVICE_REQUEST_NOT_RECOMMENDATION
            )
        if request.adopted_at is not None:
            raise SpServiceRequestConflict(
                "The suggested service was already added", SERVICE_REQUEST_ALREADY_ADOPTED
            )
        service_id = request.recommended_service_id
        is_active = await self.db.scalar(select(Service.is_active).where(Service.id == service_id))
        if not is_active:
            raise RecommendedServiceInactive()

        await self.db.execute(
            pg_insert(ProviderServiceModel)
            .values(id=uuid.uuid4(), provider_id=sp_id, service_id=service_id)
            .on_conflict_do_nothing(constraint="uix_provider_service")
        )
        request.adopted_at = await self._now()
        await self.db.flush()
        return service_id

    async def _items(self, *where) -> list[SpServiceRequestListItem]:
        """Tracker rows matching ``where``, newest first: one SELECT, the two
        service names and active flags joined in (no N+1)."""
        now = await self._now()
        rows = (
            await self.db.execute(
                select(
                    ServiceRequest,
                    _CreatedService.name,
                    _CreatedService.is_active,
                    _RecommendedService.name,
                    _RecommendedService.is_active,
                )
                .outerjoin(_CreatedService, _CreatedService.id == ServiceRequest.created_service_id)
                .outerjoin(
                    _RecommendedService,
                    _RecommendedService.id == ServiceRequest.recommended_service_id,
                )
                .where(*where)
                .order_by(ServiceRequest.created_at.desc(), ServiceRequest.id.desc())
            )
        ).all()
        return [
            _list_item(request, now, created_name, created_active, rec_name, rec_active)
            for request, created_name, created_active, rec_name, rec_active in rows
        ]

    async def _require_sp(self, sp_id: uuid.UUID) -> None:
        exists = await self.db.scalar(
            select(ProviderProfile.id).where(ProviderProfile.user_id == sp_id)
        )
        if exists is None:
            raise ProviderNotFound(sp_id)

    async def _own_locked(self, sp_id: uuid.UUID, request_id: uuid.UUID) -> ServiceRequest:
        """The SP's own request, row-locked so a double tap can't adopt twice."""
        request = (
            await self.db.execute(
                select(ServiceRequest)
                .where(ServiceRequest.id == request_id, ServiceRequest.sp_id == sp_id)
                .with_for_update()
            )
        ).scalar_one_or_none()
        if request is None:
            raise SpServiceRequestNotFound()
        return request

    async def _check_request_category(self, category_id: uuid.UUID) -> None:
        """A request may name ``category_id``: it exists, is active and has no
        sub-categories, the rule SVC-441 creates the service under
        (``AdminCatalogService._check_service_category``: any child counts).
        A plain read; the admin's create re-checks under its own lock."""
        field = "proposed_category_id"
        is_active = await self.db.scalar(
            select(Category.is_active).where(Category.id == category_id)
        )
        if is_active is None:
            raise ServiceRequestInvalid(field, "No such category")
        if not is_active:
            raise ServiceRequestInvalid(field, "That category is inactive")
        has_children = await self.db.scalar(
            select(select(Category.id).where(Category.parent_id == category_id).exists())
        )
        if has_children:
            raise ServiceRequestInvalid(field, "That category has sub-categories; pick one of them")

    async def trigger_spam_check_on_rejection(self, sp_id: uuid.UUID) -> SpRequestBan | None:
        """Re-check the SP's record after a rejection was written, and ban the SP
        if it crosses a threshold. Returns the ban row (new or extended), or None.

        Only requests resolved after the SP's most recent *ended* ban count, so a
        ban that ended (cleared, or expired) gives a fresh start. Within that
        window, ban if rejected >= 10, or if resolved >= 5 and
        rejected / resolved > 0.7. Rejected = REJECTED_WITH_REASON only (SVC-508);
        resolved = APPROVED + both REJECTED_*, so a recommendation lowers the
        rate. PENDING never counts.

        A new ban runs 30 days. If a ban is already active, its ``banned_until``
        moves to the later of the two, and no row is added.

        Locks the SP's ``provider_profiles`` row until the caller's transaction
        ends, so the caller must have written the rejection in that same
        transaction. Raises ``ProviderNotFound`` if ``sp_id`` is not an SP.
        """
        await self._lock_sp(sp_id)
        now = await self._now()

        window_start = await self._last_ban_end(sp_id, now)
        is_rejected = ServiceRequest.status.in_(_BAN_COUNTED)
        conditions = [
            ServiceRequest.sp_id == sp_id,
            ServiceRequest.status != ServiceRequestStatus.PENDING.value,
        ]
        if window_start is not None:
            conditions.append(ServiceRequest.resolved_at > window_start)
        resolved, rejected = (
            await self.db.execute(
                select(
                    func.count(),
                    func.count().filter(is_rejected),
                ).where(*conditions)
            )
        ).one()

        reason = _ban_reason(resolved, rejected)
        if reason is None:
            return None

        new_until = now + timedelta(days=BAN_DAYS)
        active = (
            await self.db.execute(
                select(SpRequestBan)
                .where(SpRequestBan.sp_id == sp_id, *_active(now))
                .order_by(SpRequestBan.banned_until.desc())
                .limit(1)
                .with_for_update()
            )
        ).scalar_one_or_none()
        if active is not None:
            active.banned_until = max(active.banned_until, new_until)
            await self.db.flush()
            return active

        ban = SpRequestBan(sp_id=sp_id, banned_until=new_until, reason=reason)
        self.db.add(ban)
        await self.db.flush()
        return ban

    async def _lock_sp(self, sp_id: uuid.UUID) -> None:
        locked = await self.db.scalar(
            select(ProviderProfile.id).where(ProviderProfile.user_id == sp_id).with_for_update()
        )
        if locked is None:
            raise ProviderNotFound(sp_id)

    async def _now(self) -> datetime:
        return await self.db.scalar(select(func.now()))

    async def _active_ban_until(self, sp_id: uuid.UUID, now: datetime) -> datetime | None:
        return await self.db.scalar(
            select(func.max(SpRequestBan.banned_until)).where(
                SpRequestBan.sp_id == sp_id, *_active(now)
            )
        )

    async def _last_ban_end(self, sp_id: uuid.UUID, now: datetime) -> datetime | None:
        """When the SP's most recent ended ban ended, or None if none has.

        A ban ends at whichever comes first: the admin's clear, or
        ``banned_until``. A clear made after the ban had already expired doesn't
        move the end later, so the rejections between the two still count.
        """
        ended_at = case(
            (
                SpRequestBan.cleared_at.is_not(None),
                func.least(SpRequestBan.cleared_at, SpRequestBan.banned_until),
            ),
            else_=SpRequestBan.banned_until,
        )
        return await self.db.scalar(
            select(func.max(ended_at)).where(
                SpRequestBan.sp_id == sp_id,
                or_(SpRequestBan.cleared_at.is_not(None), SpRequestBan.banned_until <= now),
            )
        )


def _list_item(
    request: ServiceRequest,
    now: datetime,
    created_name: str | None,
    created_active: bool | None,
    rec_name: str | None,
    rec_active: bool | None,
) -> SpServiceRequestListItem:
    dismissed = request.sp_dismissed_at
    archived = request.adopted_at is not None or (
        dismissed is not None and dismissed < now - ARCHIVE_AFTER_DISMISS
    )
    return SpServiceRequestListItem(
        id=request.id,
        proposed_name=request.proposed_name,
        status=request.status,
        rejection_reason=request.rejection_reason,
        created_at=request.created_at,
        resolved_at=request.resolved_at,
        created_service_id=request.created_service_id,
        created_service_name=created_name,
        created_service_active=created_active,
        recommended_service_id=request.recommended_service_id,
        recommended_service_name=rec_name,
        recommended_service_active=rec_active,
        seen_at=request.sp_seen_at,
        dismissed_at=dismissed,
        adopted_at=request.adopted_at,
        archived=archived,
    )


async def active_sp_ban(db: AsyncSession, sp_id: uuid.UUID) -> AdminSpActiveBan | None:
    """The SP's active request ban, or None (SVC-508). With more than one active
    row (shouldn't happen: a second trigger extends), the one that ends last."""
    now = await db.scalar(select(func.now()))
    row = (
        await db.execute(
            select(SpRequestBan.banned_until, SpRequestBan.reason)
            .where(SpRequestBan.sp_id == sp_id, *_active(now))
            .order_by(SpRequestBan.banned_until.desc())
            .limit(1)
        )
    ).first()
    return AdminSpActiveBan(banned_until=row[0], reason=row[1]) if row else None


def _active(now: datetime):
    return (and_(SpRequestBan.banned_until > now, SpRequestBan.cleared_at.is_(None)),)


def _ban_reason(resolved: int, rejected: int) -> str | None:
    if rejected >= BAN_REJECTED_COUNT:
        return f"Spam detection: {rejected} rejected requests"
    if (
        resolved >= BAN_MIN_RESOLVED
        and rejected * BAN_RATE_DENOMINATOR > resolved * BAN_RATE_NUMERATOR
    ):
        return f"Spam detection: {rejected} of {resolved} resolved requests rejected"
    return None
