"""SVC-442: an admin rejects a service request, with a reason or by pointing the
SP at an existing service, and the picker's catalog search. SVC-441: an admin
approves one. Contract in ADMIN.md.

**One transaction per reject, in this order.** Lock the request row, refuse
(404 / 409 / 422) before writing anything, write the resolution, flush, then run
SVC-436's spam check, then audit; the route commits. The spam check reads the
SP's resolved requests, so it must see this one, and it locks the SP's
``provider_profiles`` row until the commit. Lock order is the request row, then
the SP row; a submit locks only the SP row, so the two can't deadlock.

``resolved_at`` is Postgres ``now()``, not the Python clock, because the spam
check's window compares ``resolved_at`` with ``now()``.

No SP push here: SVC-439 owns every resolution push and adds it to these paths.

**Approve (SVC-441), one transaction:** lock the request (404 / 409), check the
commission percent with the variant editor's rule, create the service through the
catalog's own ``create_service`` (its checks, its Standard variant, its
``service.create`` audit row), re-split that variant at the admin's percent, add
the service to the proposing SP, resolve, audit; the route commits. Every refusal
raises before the commit, so nothing is written. ``create_service`` itself is
unchanged: the catalog screen's own "New service" keeps the legacy split.

The SP row is inserted directly, not through ``subscribe_to_service``, so an SP
whose KYC isn't verified still gets it (Vipul, option B): bookings and offers
only reach verified SPs anyway. A deactivated or deleted account gets nothing;
the service is still created. No ``sp_service_pricing`` row (option C): the SP
sets their price in the SP app, like any other service. No spam check: it is
for rejections only.

**Clear ban (SVC-508), one transaction:** lock the SP's ``provider_profiles`` row
(404 ``PROVIDER_NOT_FOUND`` if none), the same lock the spam check takes, so a
rejection landing at the same moment can't re-ban mid-clear; read every active
ban ``FOR UPDATE`` (409 ``SP_BAN_NOT_ACTIVE`` if none); set ``cleared_at`` to
Postgres ``now()`` and ``cleared_by``; audit each; the route commits. There is
normally one active row (a second trigger extends it), but every active one is
cleared, so the SP is never left banned after a 200. ``cleared_at`` is what
``_last_ban_end`` reads, so the next ban counts only requests resolved after it.

**Search** uses ``word_similarity()``, not the SVC-437 detector's
``similarity()``: a typed prefix scores high against one word of a name
("win" vs "Window cleaning" is 0.75; ``similarity()`` gives 0.18). A multi-word
query ranks by its best-matching word, so "deep clean sofa" can put a deep
clean above Sofa cleaning; accepted. The catalog is a few hundred rows, so the
query scans rather than using the trigram index (``<%`` would need a session
threshold setting to use it).
"""

import uuid

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.category import Category
from app.models.provider_profile import ProviderProfile
from app.models.provider_service import ProviderService as ProviderServiceModel
from app.models.service import Service
from app.models.service_request import ServiceRequest, ServiceRequestStatus
from app.models.service_variant import ServiceVariant
from app.models.sp_request_ban import SpRequestBan
from app.models.user import User
from app.schemas.admin_catalog import AdminServiceCreate
from app.schemas.admin_service_request import (
    AdminServiceSearchHit,
    AdminSpBanCleared,
    ServiceRequestApproveBody,
)
from app.services.admin_audit import AuditActor, audit_admin_action, snapshot
from app.services.admin_catalog_service import AdminCatalogService
from app.services.admin_service_request_service import (
    RecommendedServiceInvalid,
    ServiceRequestNotFound,
    ServiceRequestNotPending,
    SpBanNotActive,
    sp_account_active,
)

# The variant editor's percent rule (0 ≤ pct < 100, 2 dp). A private helper there;
# imported, not copied, so the two can't drift.
from app.services.admin_variant_service import _commission_pct
from app.services.commission import split_at_pct
from app.services.service_request_service import ServiceRequestService, _active

# Measured on the real catalog (363 names): 0.5 drops real hits ("sofa shampoo"
# → Sofa cleaning is 0.42), 0.3 floods ("ac" → 75 rows). A product number, not config.
SERVICE_SEARCH_MIN_SCORE = 0.4
SERVICE_SEARCH_MIN_CHARS = 2
# Longer than any service name (String(200) is the column; real ones are < 60).
SERVICE_SEARCH_MAX_CHARS = 100


class AdminServiceRequestActions:
    def __init__(self, db: AsyncSession):
        self.db = db

    async def reject(self, actor: AuditActor, request_id: uuid.UUID, reason: str) -> ServiceRequest:
        request = await self._locked_pending(request_id)
        before = snapshot("service_request", request)
        request.status = ServiceRequestStatus.REJECTED_WITH_REASON.value
        request.rejection_reason = reason
        await self._resolve(actor, request, "service_request.reject", before, reason=reason)
        return request

    async def reject_with_recommendation(
        self, actor: AuditActor, request_id: uuid.UUID, service_id: uuid.UUID
    ) -> ServiceRequest:
        request = await self._locked_pending(request_id)
        is_active = await self.db.scalar(select(Service.is_active).where(Service.id == service_id))
        if not is_active:
            raise RecommendedServiceInvalid()
        before = snapshot("service_request", request)
        request.status = ServiceRequestStatus.REJECTED_WITH_RECOMMENDATION.value
        request.recommended_service_id = service_id
        await self._resolve(actor, request, "service_request.reject_recommend", before, reason=None)
        return request

    async def approve(
        self, actor: AuditActor, request_id: uuid.UUID, body: ServiceRequestApproveBody
    ) -> ServiceRequest:
        request = await self._locked_pending(request_id)
        pct = _commission_pct(body.commission_pct)
        before = snapshot("service_request", request)

        service = await AdminCatalogService(self.db).create_service(
            actor,
            AdminServiceCreate(
                category_id=body.category_id,
                name=body.name,
                description=body.description,
                base_price=body.base_price,
                duration_minutes=body.duration_minutes,
                price_unit=body.price_unit,
                min_qty=body.min_qty,
            ),
        )
        # create_service added exactly one variant, at the legacy split.
        variant = await self.db.scalar(
            select(ServiceVariant).where(ServiceVariant.service_id == service.id)
        )
        variant.platform_commission, variant.provider_payout = split_at_pct(variant.base_price, pct)

        user_active, deleted_at, kyc_status = (
            await self.db.execute(
                select(User.is_active, User.deleted_at, ProviderProfile.kyc_status)
                .join(ProviderProfile, ProviderProfile.user_id == User.id)
                .where(User.id == request.sp_id)
            )
        ).one()
        sp_added = sp_account_active(user_active, deleted_at)
        if sp_added:
            self.db.add(ProviderServiceModel(provider_id=request.sp_id, service_id=service.id))

        request.status = ServiceRequestStatus.APPROVED.value
        request.created_service_id = service.id
        await self._stamp_resolved(actor, request)
        await self._audit_resolution(
            actor,
            request,
            "service_request.approve",
            before,
            reason=None,
            details={
                "service_id": str(service.id),
                "commission_pct": pct,
                "sp_added": sp_added,
                "sp_kyc_status": kyc_status,
            },
        )
        return request

    async def clear_ban(self, actor: AuditActor, sp_user_id: uuid.UUID) -> AdminSpBanCleared:
        service = ServiceRequestService(self.db)
        await service._lock_sp(sp_user_id)
        now = await self.db.scalar(select(func.now()))
        bans = list(
            (
                await self.db.execute(
                    select(SpRequestBan)
                    .where(SpRequestBan.sp_id == sp_user_id, *_active(now))
                    .order_by(SpRequestBan.banned_until.desc())
                    .with_for_update()
                )
            ).scalars()
        )
        if not bans:
            raise SpBanNotActive()
        for ban in bans:
            before = snapshot("sp_request_ban", ban)
            ban.cleared_at = now
            ban.cleared_by = actor.admin_id
            await self.db.flush()
            await audit_admin_action(
                self.db,
                actor,
                action="sp_request_ban.clear",
                target_type="sp_request_ban",
                target_id=ban.id,
                before=before,
                after=snapshot("sp_request_ban", ban),
                sp_user_id=sp_user_id,
            )
        latest = bans[0]
        return AdminSpBanCleared(
            sp_user_id=sp_user_id,
            ban_id=latest.id,
            banned_until=latest.banned_until,
            reason=latest.reason,
            cleared_at=now,
            cleared_by=actor.admin_id,
        )

    async def search_services(self, q: str, limit: int) -> list[AdminServiceSearchHit]:
        q = q.strip()
        if len(q) < SERVICE_SEARCH_MIN_CHARS:
            return []
        score = func.word_similarity(q, Service.name)
        rows = await self.db.execute(
            select(Service.id, Service.name, Category.name, Service.base_price, Service.price_unit)
            .join(Category, Category.id == Service.category_id)
            .where(Service.is_active.is_(True), score >= SERVICE_SEARCH_MIN_SCORE)
            .order_by(score.desc(), Service.name, Service.id)
            .limit(limit)
        )
        return [
            AdminServiceSearchHit(
                service_id=service_id,
                service_name=name,
                category_name=category_name,
                base_price=float(price),
                price_unit=unit,
            )
            for service_id, name, category_name, price, unit in rows
        ]

    async def _locked_pending(self, request_id: uuid.UUID) -> ServiceRequest:
        request = await self.db.scalar(
            select(ServiceRequest)
            .where(ServiceRequest.id == request_id)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
        if request is None:
            raise ServiceRequestNotFound()
        if request.status != ServiceRequestStatus.PENDING.value:
            raise ServiceRequestNotPending(request.status)
        return request

    async def _resolve(
        self,
        actor: AuditActor,
        request: ServiceRequest,
        action: str,
        before: dict | None,
        *,
        reason: str | None,
    ) -> None:
        """A rejection: stamp, flush, spam check, audit, in that order."""
        await self._stamp_resolved(actor, request)
        ban = await ServiceRequestService(self.db).trigger_spam_check_on_rejection(request.sp_id)
        details = {"ban": {"banned_until": ban.banned_until, "reason": ban.reason}} if ban else {}
        await self._audit_resolution(actor, request, action, before, reason=reason, details=details)

    async def _stamp_resolved(self, actor: AuditActor, request: ServiceRequest) -> None:
        request.resolved_by = actor.admin_id
        request.resolved_at = await self.db.scalar(select(func.now()))
        await self.db.flush()

    async def _audit_resolution(
        self,
        actor: AuditActor,
        request: ServiceRequest,
        action: str,
        before: dict | None,
        *,
        reason: str | None,
        details: dict,
    ) -> None:
        await audit_admin_action(
            self.db,
            actor,
            action=action,
            target_type="service_request",
            target_id=request.id,
            reason=reason,
            details=details,
            sp_user_id=request.sp_id,
            before=before,
            after=snapshot("service_request", request),
        )
