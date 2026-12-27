"""SVC-542: catalogue photos and videos, public and admin shapes."""

import uuid
from datetime import datetime
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, StrictBool

MediaOwner = Literal["service", "category"]
MediaKind = Literal["image", "video"]


class CatalogMediaPublic(BaseModel):
    """One active photo or video, in ``sort_order``. List routes carry only the
    cover (the first active image), detail routes all of them."""

    id: uuid.UUID
    kind: MediaKind
    url: str
    # Videos only.
    poster_url: str | None
    alt_text: str | None
    width: int | None
    height: int | None

    model_config = {"from_attributes": True}


class AdminCatalogMediaRow(BaseModel):
    """One item, active or not, as the admin editor shows it."""

    id: uuid.UUID
    service_id: uuid.UUID | None
    category_id: uuid.UUID | None
    kind: MediaKind
    url: str
    s3_key: str
    poster_url: str | None
    poster_s3_key: str | None
    alt_text: str | None
    width: int | None
    height: int | None
    duration_seconds: int | None
    sort_order: int
    is_active: bool
    created_at: datetime
    updated_at: datetime

    model_config = {"from_attributes": True}


class MediaUploadUrlRequest(BaseModel):
    owner: MediaOwner
    owner_id: uuid.UUID
    kind: MediaKind
    content_type: str = Field(max_length=100)
    size_bytes: int = Field(gt=0)


class MediaUploadUrl(BaseModel):
    """PUT the file to ``upload_url`` with exactly this ``Content-Type``, then
    register ``s3_key`` with ``POST /admin/catalog/media``."""

    upload_url: str
    s3_key: str
    public_url: str
    expires_in: int


class MediaCreate(BaseModel):
    owner: MediaOwner
    owner_id: uuid.UUID
    kind: MediaKind
    s3_key: str = Field(max_length=512)
    # Videos only; uploaded like any image.
    poster_s3_key: str | None = Field(default=None, max_length=512)
    alt_text: str | None = Field(default=None, max_length=200)
    width: int | None = Field(default=None, gt=0)
    height: int | None = Field(default=None, gt=0)
    # Videos only.
    duration_seconds: int | None = Field(default=None, gt=0)


class MediaUpdate(BaseModel):
    """Send only what changes. ``alt_text: null`` clears it. Unknown fields are
    refused."""

    model_config = ConfigDict(extra="forbid")

    alt_text: str | None = Field(default=None, max_length=200)
    is_active: StrictBool | None = None


class MediaOrder(BaseModel):
    """Every item the owner has, active or not, in the new order."""

    owner: MediaOwner
    owner_id: uuid.UUID
    ids: list[uuid.UUID]
