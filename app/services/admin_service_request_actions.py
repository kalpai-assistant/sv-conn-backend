"""SVC-442: an admin rejects a service request, with a reason or by pointing the
SP at an existing service, and the picker's catalog search. Contract in ADMIN.md.

**One transaction per reject, in this order.** Lock the request row, refuse
(404 / 409 / 422) before writing anything, write the resolution, flush, then run
SVC-436's spam check, then audit; the route commits. The spam check reads the
SP's resolved requests, so it must see this one, and it locks the SP's
``provider_profiles`` row until the commit. Lock order is the request row, then
the SP row; a submit locks only the SP row, so the two can't deadlock.

``resolved_at`` is Postgres ``now()``, not the Python clock, because the spam
check's window compares ``resolved_at`` with ``now()``.

No SP push here: SVC-439 owns every resolution push and adds it to these paths.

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
from app.models.service import Service
from app.models.service_request import ServiceRequest, ServiceRequestStatus
from app.schemas.admin_service_request import AdminServiceSearchHit
from app.services.admin_audit import AuditActor, audit_admin_action, snapshot
from app.services.admin_service_request_service import (
    RecommendedServiceInvalid,
    ServiceRequestNotFound,
    ServiceRequestNotPending,
)
from app.services.service_request_service import ServiceRequestService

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
        request.resolved_by = actor.admin_id
        request.resolved_at = await self.db.scalar(select(func.now()))
        await self.db.flush()

        ban = await ServiceRequestService(self.db).trigger_spam_check_on_rejection(request.sp_id)
        details = {"ban": {"banned_until": ban.banned_until, "reason": ban.reason}} if ban else {}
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
