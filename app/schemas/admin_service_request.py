"""SVC-440: the admin service request review queue (/admin/service-requests),
SVC-442's two rejects and the picker's catalog search, and SVC-441's approve.
SVC-508: the SP's active ban, its clear, and the created service's category.

Money goes out as JSON numbers, never Decimal strings. ``status`` is
the stored value (``PENDING``, ``APPROVED``, ``REJECTED_WITH_REASON``,
``REJECTED_WITH_RECOMMENDATION``); the ``?status=`` filter takes lowercase
groups instead, where ``rejected`` means both rejected kinds.
"""

import uuid
from datetime import datetime
from decimal import Decimal
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, StringConstraints

from app.models.price_unit import PriceUnit
from app.models.provider_profile import KYCStatus
from app.models.service_request import ServiceRequestStatus

ServiceRequestFilter = Literal["pending", "approved", "rejected", "all"]
ServiceRequestSort = Literal["newest", "sp", "category"]


class AdminServiceRequestRow(BaseModel):
    id: uuid.UUID
    status: ServiceRequestStatus
    proposed_name: str
    category_id: uuid.UUID
    category_name: str
    # SVC-508: the category of the service an approve created (the admin may
    # have moved it); null unless APPROVED.
    created_service_category_name: str | None
    sp_user_id: uuid.UUID
    # business_name, else the user's name, else their phone.
    sp_display_name: str
    created_at: datetime


class AdminServiceRequestCount(BaseModel):
    count: int


class AdminSpActiveBan(BaseModel):
    """SVC-508: an SP's active service request ban (not cleared, not expired)."""

    banned_until: datetime
    reason: str


class AdminSpBanCleared(BaseModel):
    """SVC-508: ``POST /admin/service-requests/sps/{sp_user_id}/clear-ban``. The
    ban that was cleared; with more than one active row, the one that ended last."""

    sp_user_id: uuid.UUID
    ban_id: uuid.UUID
    banned_until: datetime
    reason: str
    cleared_at: datetime
    cleared_by: uuid.UUID | None


class AdminServiceRequestSp(BaseModel):
    user_id: uuid.UUID
    display_name: str
    business_name: str | None
    name: str | None
    phone: str
    # SVC-441: approve adds the service to the SP whatever their KYC; they get
    # bookings only once verified.
    kyc_status: KYCStatus
    # False when the account is deactivated (users.is_active) or deleted
    # (users.deleted_at): approve then adds nothing to them.
    is_active: bool
    # SVC-508: null when the SP isn't banned now (never, expired, or cleared).
    active_ban: AdminSpActiveBan | None


class AdminSimilarService(BaseModel):
    service_id: uuid.UUID
    service_name: str
    category_name: str
    score: float
    base_price: float
    price_unit: PriceUnit


class AdminSimilarPendingRequest(BaseModel):
    request_id: uuid.UUID
    proposed_name: str
    category_name: str
    score: float
    sp_display_name: str


class AdminServiceRequestDetail(BaseModel):
    id: uuid.UUID
    status: ServiceRequestStatus
    proposed_name: str
    proposed_description: str
    proposed_price: float
    proposed_price_unit: PriceUnit
    category_id: uuid.UUID
    category_name: str
    created_at: datetime
    sp: AdminServiceRequestSp
    # Resolution: all null while PENDING.
    rejection_reason: str | None
    recommended_service_id: uuid.UUID | None
    recommended_service_name: str | None
    created_service_id: uuid.UUID | None
    created_service_name: str | None
    # SVC-508: the created service's category; null unless APPROVED.
    created_service_category_id: uuid.UUID | None
    created_service_category_name: str | None
    resolved_at: datetime | None
    # Only filled for a PENDING request; a resolved one gets [] for both.
    similar_services: list[AdminSimilarService]
    similar_pending: list[AdminSimilarPendingRequest]


# Trimmed before the length check, so whitespace-only is a 422 (the other admin
# reason fields accept "   "; this one is shown to the SP, SVC-439). 500 is the
# limit on every admin reason field.
RejectionReason = Annotated[
    str, StringConstraints(strip_whitespace=True, min_length=1, max_length=500)
]


class ServiceRequestRejectBody(BaseModel):
    reason: RejectionReason


class ServiceRequestRecommendBody(BaseModel):
    recommended_service_id: uuid.UUID


class ServiceRequestApproveBody(BaseModel):
    """SVC-441: the service as the admin approves it. Every field but
    ``commission_pct`` goes through the catalog's own create rules
    (``AdminServiceCreate``). ``min_qty`` is for PER_SQFT / PER_HOUR only.
    ``commission_pct`` is the platform's percent of ``base_price`` on the new
    Standard variant (0 ≤ pct < 100, 2 dp). Duration and percent are required:
    no server default on money. No ``is_sensitive`` (the service follows its
    category) and no ``icon_key``."""

    model_config = ConfigDict(extra="forbid")

    name: str
    description: str | None = None
    category_id: uuid.UUID
    price_unit: str
    base_price: Decimal
    duration_minutes: int
    min_qty: int | None = None
    commission_pct: Decimal


class AdminServiceSearchHit(BaseModel):
    service_id: uuid.UUID
    service_name: str
    category_name: str
    base_price: float
    price_unit: PriceUnit
