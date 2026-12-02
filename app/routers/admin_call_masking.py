"""Admin call-masking endpoints (SVC-504).

Pool monitor — list, add, disable/enable. The records viewer (SVC-505) and
DNC manager (SVC-506) land here too; keep them in this one router so the
``/admin/call-masking/*`` prefix is registered once.

RBAC: ``require_role("admin")`` — the codebase has one admin role today
(no ops/support granularity). Parent ticket SVC-454 aspires to three roles;
when that lands the route-level dep swaps to ``require_role("admin", "ops")``.
"""

from __future__ import annotations

import logging
import uuid
from datetime import UTC, datetime, timedelta

from fastapi import APIRouter, Depends, HTTPException, status
from sqlalchemy import and_, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import get_settings
from app.database import get_db
from app.dependencies import require_role
from app.models.call_mapping import CallMapping
from app.models.call_record import CallRecord
from app.models.virtual_number_pool import (
    VirtualNumberPool,
    VirtualNumberProvider,
    VirtualNumberStatus,
)
from app.schemas.admin_call_masking import (
    AddNumberRequest,
    PoolCurrentMapping,
    PoolListResponse,
    PoolRow,
    UpdatePoolStatusRequest,
)

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/admin/call-masking", tags=["Admin: Call Masking"])

_admin_dep = Depends(require_role("admin"))


@router.get("/pool", response_model=PoolListResponse, dependencies=[_admin_dep])
async def list_pool(db: AsyncSession = Depends(get_db)) -> PoolListResponse:
    """Full pool snapshot for the admin UI, sorted by added_at desc.

    Three joined bits per row: the pool entry, its one active ``call_mapping``
    if any (NULL ⇒ idle), and the 24-hour call count from ``call_records``.
    All in two queries to avoid an N+1 as the pool grows past the cap.
    """
    settings = get_settings()
    now = datetime.now(UTC)
    since_24h = now - timedelta(hours=24)

    # Active mapping per pool row: active = released_at IS NULL (the release
    # cron stamps released_at at complete/cancel + 48h grace). One active
    # mapping per virtual_number_id is the invariant — allocator uses
    # SELECT FOR UPDATE on pool with LEFT JOIN on active mappings.
    pool_rows = (
        (await db.execute(select(VirtualNumberPool).order_by(VirtualNumberPool.added_at.desc())))
        .scalars()
        .all()
    )

    mapping_rows = (
        (await db.execute(select(CallMapping).where(CallMapping.released_at.is_(None))))
        .scalars()
        .all()
    )
    mapping_by_vn: dict[uuid.UUID, CallMapping] = {m.virtual_number_id: m for m in mapping_rows}

    # call_records has no direct virtual_number_id (SVC-450); hop through
    # call_mappings. Unmatched records (call_mapping_id IS NULL) deliberately
    # don't count — they're not attributable to any pool row.
    count_rows = (
        await db.execute(
            select(CallMapping.virtual_number_id, func.count(CallRecord.id))
            .join(CallMapping, CallRecord.call_mapping_id == CallMapping.id)
            .where(CallRecord.started_at >= since_24h)
            .group_by(CallMapping.virtual_number_id)
        )
    ).all()
    count_by_vn: dict[uuid.UUID, int] = {vn: c for vn, c in count_rows if vn is not None}

    numbers: list[PoolRow] = []
    in_use = 0
    for row in pool_rows:
        active = mapping_by_vn.get(row.id)
        if active is not None:
            in_use += 1
        numbers.append(
            PoolRow(
                id=row.id,
                e164=row.e164,
                status=row.status,
                added_at=row.added_at,
                notes=row.notes,
                current_mapping=(
                    PoolCurrentMapping(
                        booking_id=active.booking_id,
                        allocated_at=active.allocated_at,
                        expires_at=active.expires_at,
                    )
                    if active is not None
                    else None
                ),
                calls_24h=int(count_by_vn.get(row.id, 0)),
            )
        )

    return PoolListResponse(
        numbers=numbers,
        in_use=in_use,
        total=len(numbers),
        cap=settings.CALL_MASKING_POOL_MAX,
    )


@router.post(
    "/pool",
    response_model=PoolRow,
    status_code=status.HTTP_201_CREATED,
    dependencies=[_admin_dep],
)
async def add_number(body: AddNumberRequest, db: AsyncSession = Depends(get_db)) -> PoolRow:
    """Insert a provisioned Exotel number into the pool.

    Numbers are purchased out-of-band via the Exotel dashboard (SVC-447
    onboarding), then entered here so the allocator can pick them. The cap
    (``CALL_MASKING_POOL_MAX``) is enforced against ``status IN (active,
    disabled)`` — retired rows don't count, they're historical.
    """
    settings = get_settings()

    live_count = (
        await db.execute(
            select(func.count(VirtualNumberPool.id)).where(
                VirtualNumberPool.status != VirtualNumberStatus.RETIRED
            )
        )
    ).scalar_one()
    if live_count >= settings.CALL_MASKING_POOL_MAX:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=(
                f"Pool cap reached ({live_count}/{settings.CALL_MASKING_POOL_MAX}). "
                "Retire unused numbers or raise CALL_MASKING_POOL_MAX."
            ),
        )

    existing = (
        await db.execute(select(VirtualNumberPool).where(VirtualNumberPool.e164 == body.e164))
    ).scalar_one_or_none()
    if existing is not None:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=f"{body.e164} is already in the pool.",
        )

    row = VirtualNumberPool(
        e164=body.e164,
        provider=VirtualNumberProvider.EXOTEL,
        status=VirtualNumberStatus.ACTIVE,
        notes=body.notes,
    )
    db.add(row)
    await db.commit()
    await db.refresh(row)

    logger.info(
        "admin_call_masking.pool.add",
        extra={"virtual_number_id": str(row.id), "e164": row.e164},
    )
    return PoolRow(
        id=row.id,
        e164=row.e164,
        status=row.status,
        added_at=row.added_at,
        notes=row.notes,
        current_mapping=None,
        calls_24h=0,
    )


@router.patch(
    "/pool/{number_id}",
    response_model=PoolRow,
    dependencies=[_admin_dep],
)
async def update_number_status(
    number_id: uuid.UUID,
    body: UpdatePoolStatusRequest,
    db: AsyncSession = Depends(get_db),
) -> PoolRow:
    """Flip a pool row's status. ``disabled`` takes it out of allocation.

    The allocator's pick query filters ``status == ACTIVE`` already (SVC-449),
    so nothing else needs to change for the row to be skipped. Flipping back
    to ``active`` re-enrolls it on the next pick.
    """
    row = (
        await db.execute(select(VirtualNumberPool).where(VirtualNumberPool.id == number_id))
    ).scalar_one_or_none()
    if row is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Pool row not found.")

    row.status = body.status
    if body.notes is not None:
        row.notes = body.notes
    await db.commit()
    await db.refresh(row)

    active = (
        await db.execute(
            select(CallMapping).where(
                and_(
                    CallMapping.virtual_number_id == row.id,
                    CallMapping.released_at.is_(None),
                )
            )
        )
    ).scalar_one_or_none()

    logger.info(
        "admin_call_masking.pool.update",
        extra={"virtual_number_id": str(row.id), "status": row.status.value},
    )
    return PoolRow(
        id=row.id,
        e164=row.e164,
        status=row.status,
        added_at=row.added_at,
        notes=row.notes,
        current_mapping=(
            PoolCurrentMapping(
                booking_id=active.booking_id,
                allocated_at=active.allocated_at,
                expires_at=active.expires_at,
            )
            if active is not None
            else None
        ),
        calls_24h=0,
    )
