import uuid
from datetime import datetime
from decimal import Decimal

from sqlalchemy import (
    DDL,
    Boolean,
    CheckConstraint,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    Numeric,
    String,
    Text,
    event,
    func,
    text,
)
from sqlalchemy.dialects.postgresql import JSONB, UUID
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.database import Base
from app.models.price_unit import MIN_QTY_CHECK, PRICE_UNIT_CHECK, PriceUnit


class Service(Base):
    """An individual service offered by a provider under a category."""

    __tablename__ = "services"

    __table_args__ = (
        # Partial index: fast catalog browsing by category for active services only
        Index("idx_services_category_active", "category_id", postgresql_where="is_active = true"),
        # SVC-437: trigram indexes for duplicate detection. They need pg_trgm:
        # the migration creates it on deployed DBs, the listener below on create_all.
        Index(
            "ix_services_name_trgm",
            "name",
            postgresql_using="gin",
            postgresql_ops={"name": "gin_trgm_ops"},
        ),
        Index(
            "ix_services_description_trgm",
            "description",
            postgresql_using="gin",
            postgresql_ops={"description": "gin_trgm_ops"},
        ),
        CheckConstraint(PRICE_UNIT_CHECK, name="ck_services_price_unit"),
        CheckConstraint(MIN_QTY_CHECK, name="ck_services_min_qty_unit"),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)

    category_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("categories.id"), nullable=False
    )
    name: Mapped[str] = mapped_column(String(200), nullable=False)
    description: Mapped[str | None] = mapped_column(Text)
    # The root money value — every booking's split derives from it, so it must be
    # exact before anything downstream can be (SVC-150).
    base_price: Mapped[Decimal] = mapped_column(Numeric(12, 2), nullable=False)
    duration_minutes: Mapped[int] = mapped_column(Integer, default=60)
    is_active: Mapped[bool] = mapped_column(Boolean, default=True)
    # SVC-430: a key from app.seed_data.catalog_icons.CATALOG_ICON_KEYS, or NULL.
    icon_key: Mapped[str | None] = mapped_column(String(40), nullable=True)
    # SVC-430: a PriceUnit value. min_qty is set (>= 1) for PER_SQFT / PER_HOUR
    # and NULL otherwise; both CHECKs are in __table_args__. Nothing reads them
    # yet: the marketplace stories (SVC-408, SVC-416, SVC-441) will.
    price_unit: Mapped[str] = mapped_column(
        String(16),
        nullable=False,
        default=PriceUnit.PER_VISIT.value,
        server_default=text(f"'{PriceUnit.PER_VISIT.value}'"),
    )
    min_qty: Mapped[int | None] = mapped_column(Integer, nullable=True)
    # SVC-293: full URLs to the service's banner media in S3. Both nullable —
    # the frontend falls through to sub-category / L1 / colour block when
    # they are, so a service without curated media renders intentionally.
    # SVC-542: deprecated by catalog_media. Still returned for older app
    # versions; nothing writes them any more.
    banner_image_url: Mapped[str | None] = mapped_column(
        String(512), nullable=True, comment="deprecated by catalog_media"
    )
    banner_video_url: Mapped[str | None] = mapped_column(
        String(512), nullable=True, comment="deprecated by catalog_media"
    )
    # SVC-340: what the Pro does (ordered) and what the service doesn't cover,
    # shown on the service detail page. NULL means "no data" and the frontend
    # hides the section. Edited by SQL only — there is no admin UI.
    # SVC-400: ``steps`` may also hold the richer SVC-392 shape,
    # ``[{title, duration_minutes?, icon?}]``; the frontend accepts both.
    steps: Mapped[list | None] = mapped_column(JSONB, nullable=True)
    exclusions: Mapped[list[str] | None] = mapped_column(JSONB, nullable=True)
    # SVC-400: catalogue content for the SVC-392 detail page. All NULL until the
    # content lands; the frontend hides each section (or falls back) on NULL.
    # SVC-542: deprecated by catalog_media, like the banner columns above.
    hero_image_url: Mapped[str | None] = mapped_column(
        String(512), nullable=True, comment="deprecated by catalog_media"
    )
    included_items: Mapped[list[str] | None] = mapped_column(JSONB, nullable=True)
    # [{question, answer}]
    faqs: Mapped[list[dict] | None] = mapped_column(JSONB, nullable=True)
    # [{before_url, after_url}]; stays empty until SVC-401.
    before_after_photos: Mapped[list[dict] | None] = mapped_column(JSONB, nullable=True)
    # SVC-388: denormalised so GET /services doesn't aggregate every review on
    # each load. Both are rewritten by CatalogService.refresh_review_stats when a
    # review is created (the only review write). The count is every qualifying
    # review, the pointer is the newest eligible one; the snippet's text and
    # reviewer name are read live through it, so an account deletion needs no
    # write here. The MIN_REVIEWS_FOR_RATING gate is applied at read time.
    qualifying_review_count: Mapped[int] = mapped_column(
        Integer, nullable=False, default=0, server_default="0"
    )
    latest_snippet_review_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("reviews.id", ondelete="SET NULL"), nullable=True
    )
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now()
    )

    category: Mapped["Category"] = relationship("Category", back_populates="services")
    # `lazy="raise_on_sql"`: routes that render variants (GET /services,
    # service detail, cart) call an attach helper explicitly. A caller who
    # forgets should fail loudly here rather than trigger a MissingGreenlet
    # inside pydantic, or on a list route, one implicit lookup per row.
    variants: Mapped[list["ServiceVariant"]] = relationship(
        "ServiceVariant",
        back_populates="service",
        lazy="raise_on_sql",
        order_by="ServiceVariant.sort_order",
    )


# SVC-437: the trigram indexes above need pg_trgm before create_all builds this
# table (the suite, and the tests that call create_all directly on a fresh DB).
# Deployed DBs get it from the SVC-437 migration; this never runs there.
event.listen(Service.__table__, "before_create", DDL("CREATE EXTENSION IF NOT EXISTS pg_trgm"))
