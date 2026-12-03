"""The admin service request review queue (SVC-440). Read-only; the SVC-442
rejects and SVC-441's approve live in ``admin_service_request_actions.py`` and
share these exceptions.

One list and one count that can't disagree, since both read through
``_rows``. Like the KYC queue, a request whose SP account is deleted
(``users.deleted_at``) is left out of both; the detail still returns it by id.

Similar hits are computed only for a PENDING request. A resolved one shows its
resolution instead: an approved request would otherwise match its own new
service. The detector is asked for ``SIMILARITY_FETCH_LIMIT`` hits and the split
by source comes after, capped at ``SIMILAR_PER_SECTION`` each. The composite
detector ranks both sources together and keeps its top ``limit``, so a pending
hit can still be crowded out, but only by 50 better catalog hits in the same
category tree, which the catalog's size makes practically unreachable. The limit
costs nothing: ``similarity()`` scores every candidate row whatever the LIMIT.

A pending hit from a deleted SP's request is dropped, the same rule as the list,
so a section can hold fewer than ``SIMILAR_PER_SECTION``.
"""

import uuid

from fastapi import status
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased

from app.exceptions import AppException
from app.models.category import Category
from app.models.provider_profile import ProviderProfile
from app.models.service import Service
from app.models.service_request import (
    REJECTED_STATUSES,
    ServiceRequest,
    ServiceRequestStatus,
)
from app.models.user import User
from app.schemas.admin_service_request import (
    AdminServiceRequestDetail,
    AdminServiceRequestRow,
    AdminServiceRequestSp,
    AdminSimilarPendingRequest,
    AdminSimilarService,
    ServiceRequestFilter,
    ServiceRequestSort,
)
from app.services.catalog_similarity import CatalogSimilarityDetector
from app.services.service_request_service import active_sp_ban

SIMILARITY_FETCH_LIMIT = 50
SIMILAR_PER_SECTION = 5


class ServiceRequestNotFound(AppException):
    def __init__(self):
        super().__init__(
            "Service request not found",
            status_code=status.HTTP_404_NOT_FOUND,
            code="SERVICE_REQUEST_NOT_FOUND",
        )


class ServiceRequestNotPending(AppException):
    """SVC-442: someone already resolved it. ``details.status`` is what it is now."""

    def __init__(self, current_status: str):
        super().__init__(
            "This service request is already resolved",
            status_code=status.HTTP_409_CONFLICT,
            code="SERVICE_REQUEST_NOT_PENDING",
            details={"status": current_status},
        )


class RecommendedServiceInvalid(AppException):
    """SVC-442: the recommended service doesn't exist or isn't active."""

    def __init__(self):
        super().__init__(
            "Recommend an active catalog service",
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            code="RECOMMENDED_SERVICE_INVALID",
        )


class SpBanNotActive(AppException):
    """SVC-508: clear-ban on an SP with no active ban (never banned, expired, or
    already cleared)."""

    def __init__(self):
        super().__init__(
            "This SP has no active ban",
            status_code=status.HTTP_409_CONFLICT,
            code="SP_BAN_NOT_ACTIVE",
        )


# The SP's name as the console shows it. Blank strings count as missing.
SP_DISPLAY_NAME = func.coalesce(
    func.nullif(ProviderProfile.business_name, ""),
    func.nullif(User.name, ""),
    User.phone,
)


def sp_account_active(is_active: bool | None, deleted_at) -> bool:
    """SVC-441: whether approve adds the service to the SP. A deactivated or
    deleted account gets nothing; the detail shows the same answer."""
    return bool(is_active) and deleted_at is None


_RecommendedService = aliased(Service)
_CreatedService = aliased(Service)
_CreatedCategory = aliased(Category)


def _status_clause(status_filter: ServiceRequestFilter) -> list:
    if status_filter == "pending":
        return [ServiceRequest.status == ServiceRequestStatus.PENDING.value]
    if status_filter == "approved":
        return [ServiceRequest.status == ServiceRequestStatus.APPROVED.value]
    if status_filter == "rejected":
        return [ServiceRequest.status.in_([s.value for s in REJECTED_STATUSES])]
    return []


def _rows(*columns, status_filter: ServiceRequestFilter):
    """The queue's rows: shared by the list and the count."""
    return (
        select(*columns)
        .select_from(ServiceRequest)
        .join(ProviderProfile, ProviderProfile.user_id == ServiceRequest.sp_id)
        .join(User, User.id == ServiceRequest.sp_id)
        .join(Category, Category.id == ServiceRequest.proposed_category_id)
        .where(User.deleted_at.is_(None), *_status_clause(status_filter))
    )


def _order(sort: ServiceRequestSort) -> list:
    """Newest first within any grouping; the id breaks ties, so a row can't
    repeat or vanish between pages."""
    newest = [ServiceRequest.created_at.desc(), ServiceRequest.id]
    if sort == "sp":
        return [func.lower(SP_DISPLAY_NAME), *newest]
    if sort == "category":
        return [func.lower(Category.name), *newest]
    return newest


class AdminServiceRequestService:
    def __init__(self, db: AsyncSession):
        self.db = db

    async def list_rows(
        self,
        status_filter: ServiceRequestFilter,
        sort: ServiceRequestSort,
        page: int,
        per_page: int,
    ) -> list[AdminServiceRequestRow]:
        stmt = (
            _rows(
                ServiceRequest.id,
                ServiceRequest.status,
                ServiceRequest.proposed_name,
                ServiceRequest.proposed_category_id,
                Category.name,
                ServiceRequest.sp_id,
                SP_DISPLAY_NAME,
                ServiceRequest.created_at,
                _CreatedCategory.name,
                status_filter=status_filter,
            )
            .outerjoin(_CreatedService, _CreatedService.id == ServiceRequest.created_service_id)
            .outerjoin(_CreatedCategory, _CreatedCategory.id == _CreatedService.category_id)
            .order_by(*_order(sort))
            .offset((page - 1) * per_page)
            .limit(per_page)
        )
        return [
            AdminServiceRequestRow(
                id=row[0],
                status=row[1],
                proposed_name=row[2],
                category_id=row[3],
                category_name=row[4],
                sp_user_id=row[5],
                sp_display_name=row[6],
                created_at=row[7],
                created_service_category_name=row[8],
            )
            for row in (await self.db.execute(stmt)).all()
        ]

    async def count(self, status_filter: ServiceRequestFilter) -> int:
        rows = _rows(ServiceRequest.id, status_filter=status_filter).subquery()
        return await self.db.scalar(select(func.count()).select_from(rows))

    async def detail(
        self, request_id: uuid.UUID, detector: CatalogSimilarityDetector
    ) -> AdminServiceRequestDetail:
        stmt = (
            select(
                ServiceRequest,
                Category.name,
                ProviderProfile.business_name,
                User.name,
                User.phone,
                SP_DISPLAY_NAME,
                _RecommendedService.name,
                _CreatedService.name,
                _CreatedService.category_id,
                _CreatedCategory.name,
                ProviderProfile.kyc_status,
                User.is_active,
                User.deleted_at,
            )
            .select_from(ServiceRequest)
            .join(ProviderProfile, ProviderProfile.user_id == ServiceRequest.sp_id)
            .join(User, User.id == ServiceRequest.sp_id)
            .join(Category, Category.id == ServiceRequest.proposed_category_id)
            .outerjoin(
                _RecommendedService,
                _RecommendedService.id == ServiceRequest.recommended_service_id,
            )
            .outerjoin(_CreatedService, _CreatedService.id == ServiceRequest.created_service_id)
            .outerjoin(_CreatedCategory, _CreatedCategory.id == _CreatedService.category_id)
            .where(ServiceRequest.id == request_id)
        )
        found = (await self.db.execute(stmt)).first()
        if found is None:
            raise ServiceRequestNotFound()
        (
            request,
            category_name,
            business_name,
            user_name,
            phone,
            display_name,
            recommended_name,
            created_name,
            created_category_id,
            created_category_name,
            kyc_status,
            user_active,
            deleted_at,
        ) = found

        similar_services: list[AdminSimilarService] = []
        similar_pending: list[AdminSimilarPendingRequest] = []
        if request.status == ServiceRequestStatus.PENDING.value:
            similar_services, similar_pending = await self._similar(request, detector)

        return AdminServiceRequestDetail(
            id=request.id,
            status=request.status,
            proposed_name=request.proposed_name,
            proposed_description=request.proposed_description,
            proposed_price=float(request.proposed_price),
            proposed_price_unit=request.proposed_price_unit,
            category_id=request.proposed_category_id,
            category_name=category_name,
            created_at=request.created_at,
            sp=AdminServiceRequestSp(
                user_id=request.sp_id,
                display_name=display_name,
                business_name=business_name,
                name=user_name,
                phone=phone,
                kyc_status=kyc_status,
                is_active=sp_account_active(user_active, deleted_at),
                active_ban=await active_sp_ban(self.db, request.sp_id),
            ),
            rejection_reason=request.rejection_reason,
            recommended_service_id=request.recommended_service_id,
            recommended_service_name=recommended_name,
            created_service_id=request.created_service_id,
            created_service_name=created_name,
            created_service_category_id=created_category_id,
            created_service_category_name=created_category_name,
            resolved_at=request.resolved_at,
            similar_services=similar_services,
            similar_pending=similar_pending,
        )

    async def _similar(
        self, request: ServiceRequest, detector: CatalogSimilarityDetector
    ) -> tuple[list[AdminSimilarService], list[AdminSimilarPendingRequest]]:
        hits = await detector.find_similar(
            request.proposed_name,
            request.proposed_description,
            category_id=request.proposed_category_id,
            limit=SIMILARITY_FETCH_LIMIT,
            requesting_sp_id=request.sp_id,
        )
        catalog = [h for h in hits if h.source == "catalog"][:SIMILAR_PER_SECTION]
        # Not capped yet: deleted SPs' hits come out below, and the next one moves up.
        pending = [h for h in hits if h.source == "pending_request"]

        prices: dict[uuid.UUID, tuple] = {}
        if catalog:
            rows = await self.db.execute(
                select(Service.id, Service.base_price, Service.price_unit).where(
                    Service.id.in_([h.service_id for h in catalog])
                )
            )
            prices = {service_id: (price, unit) for service_id, price, unit in rows}

        names: dict[uuid.UUID, str] = {}
        if pending:
            rows = await self.db.execute(
                select(ServiceRequest.id, SP_DISPLAY_NAME)
                .select_from(ServiceRequest)
                .join(ProviderProfile, ProviderProfile.user_id == ServiceRequest.sp_id)
                .join(User, User.id == ServiceRequest.sp_id)
                .where(
                    ServiceRequest.id.in_([h.request_id for h in pending]),
                    User.deleted_at.is_(None),
                )
            )
            names = dict(rows.all())

        similar_services = [
            AdminSimilarService(
                service_id=h.service_id,
                service_name=h.service_name,
                category_name=h.category_name,
                score=h.score,
                base_price=float(prices[h.service_id][0]),
                price_unit=prices[h.service_id][1],
            )
            for h in catalog
            if h.service_id in prices
        ]
        similar_pending = [
            AdminSimilarPendingRequest(
                request_id=h.request_id,
                proposed_name=h.service_name,
                category_name=h.category_name,
                score=h.score,
                sp_display_name=names[h.request_id],
            )
            for h in pending
            if h.request_id in names
        ][:SIMILAR_PER_SECTION]
        return similar_services, similar_pending
