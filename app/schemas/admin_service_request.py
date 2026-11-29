"""SVC-440: the admin service request review queue (/admin/service-requests).

Read-only. Money goes out as JSON numbers, never Decimal strings. ``status`` is
the stored value (``PENDING``, ``APPROVED``, ``REJECTED_WITH_REASON``,
``REJECTED_WITH_RECOMMENDATION``); the ``?status=`` filter takes lowercase
groups instead, where ``rejected`` means both rejected kinds.
"""

import uuid
from datetime import datetime
from typing import Literal

from pydantic import BaseModel

from app.models.price_unit import PriceUnit
from app.models.service_request import ServiceRequestStatus

ServiceRequestFilter = Literal["pending", "approved", "rejected", "all"]
ServiceRequestSort = Literal["newest", "sp", "category"]


class AdminServiceRequestRow(BaseModel):
    id: uuid.UUID
    status: ServiceRequestStatus
    proposed_name: str
    category_id: uuid.UUID
    category_name: str
    sp_user_id: uuid.UUID
    # business_name, else the user's name, else their phone.
    sp_display_name: str
    created_at: datetime


class AdminServiceRequestCount(BaseModel):
    count: int


class AdminServiceRequestSp(BaseModel):
    user_id: uuid.UUID
    display_name: str
    business_name: str | None
    name: str | None
    phone: str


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
    resolved_at: datetime | None
    # Only filled for a PENDING request; a resolved one gets [] for both.
    similar_services: list[AdminSimilarService]
    similar_pending: list[AdminSimilarPendingRequest]
