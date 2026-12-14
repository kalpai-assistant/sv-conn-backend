import uuid
from datetime import datetime

from sqlalchemy import (
    Boolean,
    CheckConstraint,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    String,
    func,
    text,
)
from sqlalchemy.dialects.postgresql import UUID
from sqlalchemy.orm import Mapped, mapped_column

from app.database import Base

MEDIA_KINDS = ("image", "video")
MEDIA_OWNERS = ("service", "category")


class CatalogMedia(Base):
    """A photo or video of a service or a category (SVC-542).

    Exactly one of ``service_id`` / ``category_id`` is set. The cover is the
    active image with the lowest ``sort_order``. The file lives in S3 under
    ``catalog-media/{owner}/{owner_id}/`` and is public-read; ``url`` is its
    public URL. Rows copied from the old ``services`` URL columns may hold a
    URL in ``s3_key`` when it wasn't one of our bucket's URLs.

    No relationship on ``Service`` / ``Category``: readers load media for a
    whole page in one query through ``app.services.catalog_media_service``.
    """

    __tablename__ = "catalog_media"
    __table_args__ = (
        CheckConstraint("kind IN ('image', 'video')", name="ck_catalog_media_kind"),
        CheckConstraint(
            "num_nonnulls(service_id, category_id) = 1", name="ck_catalog_media_one_owner"
        ),
        Index(
            "ix_catalog_media_service_sort",
            "service_id",
            "sort_order",
            postgresql_where=text("is_active"),
        ),
        Index(
            "ix_catalog_media_category_sort",
            "category_id",
            "sort_order",
            postgresql_where=text("is_active"),
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    service_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("services.id", ondelete="CASCADE"), nullable=True
    )
    category_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("categories.id", ondelete="CASCADE"), nullable=True
    )
    kind: Mapped[str] = mapped_column(String(8), nullable=False)
    url: Mapped[str] = mapped_column(String(512), nullable=False)
    s3_key: Mapped[str] = mapped_column(String(512), nullable=False)
    # Videos only.
    poster_url: Mapped[str | None] = mapped_column(String(512), nullable=True)
    poster_s3_key: Mapped[str | None] = mapped_column(String(512), nullable=True)
    alt_text: Mapped[str | None] = mapped_column(String(200), nullable=True)
    width: Mapped[int | None] = mapped_column(Integer, nullable=True)
    height: Mapped[int | None] = mapped_column(Integer, nullable=True)
    # Videos only.
    duration_seconds: Mapped[int | None] = mapped_column(Integer, nullable=True)
    sort_order: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default="0")
    is_active: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=True, server_default=text("true")
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now(), nullable=False
    )

    @property
    def owner(self) -> str:
        return "service" if self.service_id is not None else "category"

    @property
    def owner_id(self) -> uuid.UUID:
        return self.service_id if self.service_id is not None else self.category_id
