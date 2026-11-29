"""SVC-440: the admin service request review queue. Roles and contract in ADMIN.md.

Read-only, and every role reads: support sees the queue but can't act on it,
and the actions (SVC-441 approve, SVC-442 reject) aren't routes yet.
"""

import uuid

from fastapi import APIRouter, Depends, Query
from sqlalchemy.ext.asyncio import AsyncSession

from app.dependencies import get_db, require_roles
from app.routers.catalog import get_similarity_detector
from app.schemas.admin_service_request import (
    AdminServiceRequestCount,
    AdminServiceRequestDetail,
    AdminServiceRequestRow,
    ServiceRequestFilter,
    ServiceRequestSort,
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


@router.get("/{request_id}", response_model=AdminServiceRequestDetail)
async def get_service_request(
    request_id: uuid.UUID,
    db: AsyncSession = Depends(get_db),
    detector: CatalogSimilarityDetector = Depends(get_similarity_detector),
):
    """One request with its SP, resolution, and (PENDING only) similar catalog
    services and other SPs' pending requests. 404 ``SERVICE_REQUEST_NOT_FOUND``."""
    return await AdminServiceRequestService(db).detail(request_id, detector)
