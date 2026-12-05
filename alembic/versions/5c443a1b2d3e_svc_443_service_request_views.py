"""SVC-443: materialized views behind the service request metrics.

Three views (``app.analytics.views.VIEWS_SERVICE_REQUESTS_V1``), each WITH DATA
and with a unique index so the 15-minute Celery refresh (which refreshes every
view in ``CURRENT_VIEWS``) can run CONCURRENTLY. The SQL is imported, not copied,
so ``VIEWS_SERVICE_REQUESTS_V1`` is now frozen like ``VIEWS_V1``: a change ships
as a new tuple plus its own migration.

Creates only the three new views; the eight SVC-432 views are untouched.
Downgrade drops only these three.

Note for later migrations: Postgres refuses to change the type of, or drop, a
column a view reads. These views read ``service_requests``, ``sp_request_bans``,
``marketplace_events``, ``users`` and ``categories``, so that rule now covers
them too: drop the analytics views first and recreate them after. Adding or
renaming a column is unaffected.

Revision ID: 5c443a1b2d3e
Revises: 1bcf8b1ed482
Create Date: 2026-11-30 20:00:00.000000
"""

from collections.abc import Sequence

from alembic import op
from app.analytics.views import VIEWS_SERVICE_REQUESTS_V1, create_statements, drop_statements

revision: str = "5c443a1b2d3e"
down_revision: str | None = "1bcf8b1ed482"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    for stmt in create_statements(VIEWS_SERVICE_REQUESTS_V1):
        op.execute(stmt)


def downgrade() -> None:
    for stmt in drop_statements(VIEWS_SERVICE_REQUESTS_V1):
        op.execute(stmt)
