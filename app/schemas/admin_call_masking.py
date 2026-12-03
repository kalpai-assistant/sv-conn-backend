"""Admin call-masking API schemas (SVC-504).

Pool monitor: list rows, add a number, flip status. Records and DNC come in
SVC-505 / SVC-506; their schemas live in the same module when added.
"""

from __future__ import annotations

import uuid
from datetime import datetime

from pydantic import BaseModel, ConfigDict, Field

from app.models.virtual_number_pool import VirtualNumberStatus


class PoolCurrentMapping(BaseModel):
    """The one active mapping on a pool row, flattened for the admin table.

    ``null`` on :class:`PoolRow.current_mapping` means the number is idle and
    the allocator may pick it. The booking link lets ops jump to the live
    booking in one click.
    """

    model_config = ConfigDict(from_attributes=True)

    booking_id: uuid.UUID
    allocated_at: datetime
    expires_at: datetime


class PoolRow(BaseModel):
    e164: str
    id: uuid.UUID
    status: VirtualNumberStatus
    added_at: datetime
    notes: str | None = None
    current_mapping: PoolCurrentMapping | None = None
    calls_24h: int = 0


class PoolListResponse(BaseModel):
    numbers: list[PoolRow]
    in_use: int
    total: int
    cap: int


class AddNumberRequest(BaseModel):
    # Loose validation; the DB uniqueness and varchar(16) are the real guard.
    e164: str = Field(min_length=10, max_length=16)
    notes: str | None = Field(default=None, max_length=500)


class UpdatePoolStatusRequest(BaseModel):
    status: VirtualNumberStatus
    notes: str | None = Field(default=None, max_length=500)
