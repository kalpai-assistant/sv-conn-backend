"""SVC-440: the admin service request review queue. Roles and contract in ADMIN.md.

Every role reads the queue. The SVC-442 rejects, SVC-441's approve, SVC-508's
clear ban and the picker's catalog search are admin + ops only, on top of the
router's three roles, so support gets 403.
"""

import uuid

from fastapi import APIRouter, Depends, Query, Request
from sqlalchemy.ext.asyncio import AsyncSession

from app.dependencies import get_db, require_roles
from app.models.user import User
from app.routers.catalog import get_similarity_detector
from app.schemas.admin_service_request import (
    AdminServiceRequestCount,
    AdminServiceRequestDetail,
    AdminServiceRequestRow,
    AdminServiceSearchHit,
    AdminSpBanCleared,
    ServiceRequestApproveBody,
    ServiceRequestFilter,
    ServiceRequestRecommendBody,
    ServiceRequestRejectBody,
    ServiceRequestSort,
)
from app.services.admin_audit import audit_actor
from app.services.admin_service_request_actions import (
    SERVICE_SEARCH_MAX_CHARS,
    AdminServiceRequestActions,
)
from app.services.admin_service_request_service import AdminServiceRequestService
from app.services.catalog_similarity import CatalogSimilarityDetector

router = APIRouter(
    prefix="/admin/service-requests",
    tags=["Admin"],
    dependencies=[Depends(require_roles("admin", "ops", "support"))],
)


@router.get("", response_model=list[AdminServiceRequestRow])
async def list_service_requests(
    status: ServiceRequestFilter = Query("pending"),
    sort: ServiceRequestSort = Query("newest"),
    page: int = Query(1, ge=1),
    per_page: int = Query(50, ge=1, le=200),
    db: AsyncSession = Depends(get_db),
):
    """Service requests by status, leaving out deleted SP accounts. ``rejected``
    is both rejected kinds. Sorts: ``newest`` (default), ``sp`` (SP display name,
    then newest), ``category`` (category name, then newest)."""
    return await AdminServiceRequestService(db).list_rows(status, sort, page, per_page)


# Declared before /{request_id}, which would otherwise try to read "count" as a UUID.
@router.get("/count", response_model=AdminServiceRequestCount)
async def count_service_requests(
    status: ServiceRequestFilter = Query("pending"),
    db: AsyncSession = Depends(get_db),
):
    """How many rows the list has across all pages, for the sidebar badge."""
    return AdminServiceRequestCount(count=await AdminServiceRequestService(db).count(status))


# Also before /{request_id}.
@router.get("/service-search", response_model=list[AdminServiceSearchHit])
async def search_catalog_services(
    # Capped: word_similarity() scores every active service against q.
    q: str = Query("", max_length=SERVICE_SEARCH_MAX_CHARS),
    limit: int = Query(20, ge=1, le=50),
    _: User = Depends(require_roles("admin", "ops")),
    db: AsyncSession = Depends(get_db),
):
    """Active catalog services for the recommend picker, by word similarity to
    the name, any category. Under 2 characters (trimmed) returns []."""
    return await AdminServiceRequestActions(db).search_services(q, limit)


# Keyed by the SP, not a request: a ban belongs to the SP. Three segments, so it
# can't be read as /{request_id}/<action>.
@router.post("/sps/{sp_user_id}/clear-ban", response_model=AdminSpBanCleared)
async def clear_sp_ban(
    sp_user_id: uuid.UUID,
    request: Request,
    admin: User = Depends(require_roles("admin", "ops")),
    db: AsyncSession = Depends(get_db),
):
    """End the SP's active service request ban now (SVC-508): they can submit
    again, and a later ban counts only requests resolved after this. No body.
    404 ``PROVIDER_NOT_FOUND``, 409 ``SP_BAN_NOT_ACTIVE``."""
    cleared = await AdminServiceRequestActions(db).clear_ban(
        audit_actor(request, admin), sp_user_id
    )
    await db.commit()
    _refresh_analytics()
    return cleared


@router.get("/{request_id}", response_model=AdminServiceRequestDetail)
async def get_service_request(
    request_id: uuid.UUID,
    db: AsyncSession = Depends(get_db),
    detector: CatalogSimilarityDetector = Depends(get_similarity_detector),
):
    """One request with its SP, resolution, and (PENDING only) similar catalog
    services and other SPs' pending requests. 404 ``SERVICE_REQUEST_NOT_FOUND``."""
    return await AdminServiceRequestService(db).detail(request_id, detector)


@router.post("/{request_id}/reject", response_model=AdminServiceRequestDetail)
async def reject_service_request(
    request_id: uuid.UUID,
    body: ServiceRequestRejectBody,
    request: Request,
    admin: User = Depends(require_roles("admin", "ops")),
    db: AsyncSession = Depends(get_db),
    detector: CatalogSimilarityDetector = Depends(get_similarity_detector),
):
    """Reject a PENDING request with a reason the SP will see. Returns the
    updated detail. 404 ``SERVICE_REQUEST_NOT_FOUND``, 409
    ``SERVICE_REQUEST_NOT_PENDING``."""
    await AdminServiceRequestActions(db).reject(
        audit_actor(request, admin), request_id, body.reason
    )
    await db.commit()
    detail = await AdminServiceRequestService(db).detail(request_id, detector)
    _push_resolved_if_active(detail)
    return detail


@router.post("/{request_id}/reject-with-recommendation", response_model=AdminServiceRequestDetail)
async def reject_service_request_with_recommendation(
    request_id: uuid.UUID,
    body: ServiceRequestRecommendBody,
    request: Request,
    admin: User = Depends(require_roles("admin", "ops")),
    db: AsyncSession = Depends(get_db),
    detector: CatalogSimilarityDetector = Depends(get_similarity_detector),
):
    """Reject a PENDING request by pointing the SP at an existing active service.
    Returns the updated detail. 404, 409 as for reject; 422
    ``RECOMMENDED_SERVICE_INVALID``."""
    await AdminServiceRequestActions(db).reject_with_recommendation(
        audit_actor(request, admin), request_id, body.recommended_service_id
    )
    await db.commit()
    detail = await AdminServiceRequestService(db).detail(request_id, detector)
    _push_resolved_if_active(detail)
    return detail


@router.post("/{request_id}/approve", response_model=AdminServiceRequestDetail)
async def approve_service_request(
    request_id: uuid.UUID,
    body: ServiceRequestApproveBody,
    request: Request,
    admin: User = Depends(require_roles("admin", "ops")),
    db: AsyncSession = Depends(get_db),
    detector: CatalogSimilarityDetector = Depends(get_similarity_detector),
):
    """Approve a PENDING request: create the catalog service and its Standard
    variant at ``commission_pct``, add it to the proposing SP (unless their
    account is deactivated or deleted), resolve the request. Returns the updated
    detail. 404 ``SERVICE_REQUEST_NOT_FOUND``, 409 ``SERVICE_REQUEST_NOT_PENDING``,
    422 ``CATALOG_INVALID`` (``details.field``), 409 ``CATALOG_NAME_TAKEN``."""
    await AdminServiceRequestActions(db).approve(audit_actor(request, admin), request_id, body)
    await db.commit()
    detail = await AdminServiceRequestService(db).detail(request_id, detector)
    _push_resolved_if_active(detail)
    return detail


def _push_resolved_if_active(detail: AdminServiceRequestDetail) -> None:
    """Enqueue the SP's resolution push (SVC-439). Call only after the commit, so
    the worker reads the resolved row. Skipped for a deactivated or deleted SP
    (``detail.sp.is_active`` is ``sp_account_active``). Best effort, like
    ``_push_kyc_rejected``: the resolution is already saved, and a broker problem
    shouldn't report it as failed. The task picks the copy from the saved status.
    """
    if not detail.sp.is_active:
        return
    # Imported here to keep FastAPI cold start off the Celery broker path.
    import structlog

    from app.tasks.notification_tasks import send_service_request_resolved_notification

    try:
        send_service_request_resolved_notification.delay(service_request_id=str(detail.id))
    except Exception as exc:  # noqa: BLE001
        structlog.get_logger(__name__).error(
            "service_request.resolved_push_enqueue_failed",
            service_request_id=str(detail.id),
            error=str(exc),
        )


def _refresh_analytics() -> None:
    """After a clear, refresh the analytics views now (SVC-508), so the dashboard's
    spam-flagged count doesn't wait for the 15-min beat. Best effort, like the
    push: the clear is already saved, and a broker problem shouldn't report it
    as failed. Call only after the commit."""
    import structlog

    from app.tasks.analytics_tasks import refresh_analytics_views

    try:
        refresh_analytics_views.delay()
    except Exception as exc:  # noqa: BLE001
        structlog.get_logger(__name__).error(
            "service_request.ban_clear_refresh_enqueue_failed", error=str(exc)
        )
