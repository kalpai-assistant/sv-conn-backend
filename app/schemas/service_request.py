"""SVC-436: shapes for SP service requests and request bans.

SA3 (SVC-438, submission) and SA5-SA7 (admin review) build on them. Money is
rupees: ``Decimal`` on input, so a price is never rounded through a float, and a
JSON number (``float``) on output, never a Decimal string.
"""

import uuid
from datetime import datetime
from decimal import Decimal

from pydantic import BaseModel, ConfigDict, Field, field_validator

from app.models.price_unit import PriceUnit
from app.models.service_request import ServiceRequestStatus

DESCRIPTION_MAX = 2000


def _required_text(value: str) -> str:
    value = value.strip()
    if not value:
        raise ValueError("must not be blank")
    return value


class ServiceRequestCreate(BaseModel):
    """What an SP proposes."""

    proposed_name: str = Field(max_length=200)
    proposed_description: str = Field(max_length=DESCRIPTION_MAX)
    proposed_category_id: uuid.UUID
    # Numeric(10, 2): up to 99,999,999.99.
    proposed_price: Decimal = Field(gt=0, max_digits=10, decimal_places=2)
    proposed_price_unit: PriceUnit

    _strip = field_validator("proposed_name", "proposed_description")(_required_text)


class ServiceRequestSubmit(ServiceRequestCreate):
    """SVC-438: what the SP app posts. ``confirmed_unique`` is the SP's "mine is
    different" after a 409; it skips only the duplicate check."""

    confirmed_unique: bool = False


class ServiceRequestResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    sp_id: uuid.UUID
    proposed_name: str
    proposed_description: str
    proposed_category_id: uuid.UUID
    proposed_price: float
    proposed_price_unit: PriceUnit
    status: ServiceRequestStatus
    rejection_reason: str | None
    recommended_service_id: uuid.UUID | None
    created_service_id: uuid.UUID | None
    resolved_by: uuid.UUID | None
    resolved_at: datetime | None
    created_at: datetime
    updated_at: datetime


class SpServiceRequestResponse(BaseModel):
    """SVC-438: a request as its SP sees it. ``ServiceRequestResponse`` minus
    ``resolved_by``: which admin resolved it is not the SP's business."""

    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    sp_id: uuid.UUID
    proposed_name: str
    proposed_description: str
    proposed_category_id: uuid.UUID
    proposed_price: float
    proposed_price_unit: PriceUnit
    status: ServiceRequestStatus
    rejection_reason: str | None
    recommended_service_id: uuid.UUID | None
    created_service_id: uuid.UUID | None
    resolved_at: datetime | None
    created_at: datetime
    updated_at: datetime


class ServiceRequestSummary(BaseModel):
    """SVC-438: the SP app's "slots left" and "blocked until" states."""

    pending_count: int
    max_pending: int
    banned_until: datetime | None
    # SVC-439: resolved requests the SP hasn't seen in the tracker yet (the badge).
    unseen_resolved_count: int


class SpServiceRequestListItem(BaseModel):
    """SVC-439: one row of the SP app's request tracker. No ``resolved_by``.

    The ``*_service_name`` / ``*_service_active`` pairs are null when their id
    is. A service is only ever soft-deleted, so a set id always has a name; a
    false ``*_active`` means the admin has since switched it off, and the app
    hides the action that would open it.
    """

    id: uuid.UUID
    proposed_name: str
    status: ServiceRequestStatus
    rejection_reason: str | None
    created_at: datetime
    resolved_at: datetime | None
    created_service_id: uuid.UUID | None
    created_service_name: str | None
    created_service_active: bool | None
    recommended_service_id: uuid.UUID | None
    recommended_service_name: str | None
    recommended_service_active: bool | None
    seen_at: datetime | None
    dismissed_at: datetime | None
    adopted_at: datetime | None
    # Adopted, or dismissed more than 7 days ago. Computed on read.
    archived: bool


class ServiceRequestSeenResponse(BaseModel):
    """SVC-439: the unseen count after ``POST .../seen`` (0)."""

    unseen_resolved_count: int


class ServiceRequestAdoptResponse(BaseModel):
    """SVC-439: the service now in the SP's services; the app opens its Prices."""

    service_id: uuid.UUID


class SpRequestBanResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    sp_id: uuid.UUID
    banned_until: datetime
    reason: str
    created_at: datetime
    cleared_at: datetime | None
    cleared_by: uuid.UUID | None
