"""SVC-542: catalog_media, copied from the three old services media columns.

Any number of photos and videos per service or category. Exactly one owner per
row (``ck_catalog_media_one_owner``). The cover is the active image with the
lowest ``sort_order``.

Data copy: every service with ``hero_image_url``, ``banner_image_url`` or
``banner_video_url`` set gets one row per set column: the hero image at sort 0,
the banner image at 1, the banner video at 2 (gaps are fine). ``s3_key`` is
``storage.key_from_url(url)``, or the URL itself when it isn't one of our
bucket's URLs, so it depends on ``S3_BUCKET_NAME`` when this runs.

The old columns stay, are still returned, and are no longer written; they get
the comment ``deprecated by catalog_media``.

Downgrade drops the table and the comments. The old columns were never changed,
so the catalogue is as it was; media added since the upgrade is lost.

Revision ID: a2f1a8353862
Revises: 7a439c2e5d10
Create Date: 2026-12-14 16:11:14.352558

"""

import uuid
from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op
from app.utils.storage import key_from_url

revision: str = "a2f1a8353862"
down_revision: str | None = "7a439c2e5d10"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

DEPRECATED = "deprecated by catalog_media"
# (column, kind, sort_order), in the order the ticket gives.
OLD_COLUMNS = (
    ("hero_image_url", "image", 0),
    ("banner_image_url", "image", 1),
    ("banner_video_url", "video", 2),
)


def upgrade() -> None:
    op.create_table(
        "catalog_media",
        sa.Column("id", sa.UUID(), nullable=False),
        sa.Column("service_id", sa.UUID(), nullable=True),
        sa.Column("category_id", sa.UUID(), nullable=True),
        sa.Column("kind", sa.String(length=8), nullable=False),
        sa.Column("url", sa.String(length=512), nullable=False),
        sa.Column("s3_key", sa.String(length=512), nullable=False),
        sa.Column("poster_url", sa.String(length=512), nullable=True),
        sa.Column("poster_s3_key", sa.String(length=512), nullable=True),
        sa.Column("alt_text", sa.String(length=200), nullable=True),
        sa.Column("width", sa.Integer(), nullable=True),
        sa.Column("height", sa.Integer(), nullable=True),
        sa.Column("duration_seconds", sa.Integer(), nullable=True),
        sa.Column("sort_order", sa.Integer(), server_default="0", nullable=False),
        sa.Column("is_active", sa.Boolean(), server_default=sa.text("true"), nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.CheckConstraint("kind IN ('image', 'video')", name="ck_catalog_media_kind"),
        sa.CheckConstraint(
            "num_nonnulls(service_id, category_id) = 1", name="ck_catalog_media_one_owner"
        ),
        sa.ForeignKeyConstraint(["category_id"], ["categories.id"], ondelete="CASCADE"),
        sa.ForeignKeyConstraint(["service_id"], ["services.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index(
        "ix_catalog_media_category_sort",
        "catalog_media",
        ["category_id", "sort_order"],
        unique=False,
        postgresql_where=sa.text("is_active"),
    )
    op.create_index(
        "ix_catalog_media_service_sort",
        "catalog_media",
        ["service_id", "sort_order"],
        unique=False,
        postgresql_where=sa.text("is_active"),
    )
    for column, _, _ in OLD_COLUMNS:
        op.alter_column(
            "services",
            column,
            existing_type=sa.VARCHAR(length=512),
            comment=DEPRECATED,
            existing_nullable=True,
        )
    _copy_old_columns()


def _copy_old_columns() -> None:
    conn = op.get_bind()
    services = conn.execute(
        sa.text(
            "SELECT id, hero_image_url, banner_image_url, banner_video_url FROM services "
            "WHERE hero_image_url IS NOT NULL OR banner_image_url IS NOT NULL "
            "OR banner_video_url IS NOT NULL"
        )
    ).mappings()
    rows = [
        {
            "id": uuid.uuid4(),
            "service_id": service["id"],
            "kind": kind,
            "url": service[column],
            "s3_key": key_from_url(service[column]) or service[column],
            "sort_order": sort_order,
        }
        for service in services
        for column, kind, sort_order in OLD_COLUMNS
        if service[column]
    ]
    if rows:
        conn.execute(
            sa.text(
                "INSERT INTO catalog_media (id, service_id, kind, url, s3_key, sort_order) "
                "VALUES (:id, :service_id, :kind, :url, :s3_key, :sort_order)"
            ),
            rows,
        )


def downgrade() -> None:
    for column, _, _ in OLD_COLUMNS:
        op.alter_column(
            "services",
            column,
            existing_type=sa.VARCHAR(length=512),
            comment=None,
            existing_comment=DEPRECATED,
            existing_nullable=True,
        )
    op.drop_index(
        "ix_catalog_media_service_sort",
        table_name="catalog_media",
        postgresql_where=sa.text("is_active"),
    )
    op.drop_index(
        "ix_catalog_media_category_sort",
        table_name="catalog_media",
        postgresql_where=sa.text("is_active"),
    )
    op.drop_table("catalog_media")
