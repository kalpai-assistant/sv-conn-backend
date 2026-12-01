"""SVC-439: the SP's own marks on a service request.

Three nullable timestamps on ``service_requests``, all set by the SP app's
tracker, never by an admin:

* ``sp_seen_at``: the SP opened the tracker after the request was resolved
  (drives the unseen badge).
* ``sp_dismissed_at``: the SP dismissed a resolved request; 7 days later it
  reads as archived.
* ``adopted_at``: the SP took the admin's recommended service ("Use this
  instead"); it reads as archived at once.

No backfill: every existing request is unseen, undismissed and not adopted. No
index: every query on them also filters by ``sp_id``, which
``ix_service_requests_sp_id_status`` already covers. Adding columns doesn't touch
SVC-443's views, which name their columns.

Revision ID: 7a439c2e5d10
Revises: 5c443a1b2d3e
Create Date: 2026-12-01 18:00:00.000000
"""

from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op

revision: str = "7a439c2e5d10"
down_revision: str | None = "5c443a1b2d3e"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_COLUMNS = ("sp_seen_at", "sp_dismissed_at", "adopted_at")


def upgrade() -> None:
    for name in _COLUMNS:
        op.add_column(
            "service_requests",
            sa.Column(name, sa.DateTime(timezone=True), nullable=True),
        )


def downgrade() -> None:
    for name in reversed(_COLUMNS):
        op.drop_column("service_requests", name)
