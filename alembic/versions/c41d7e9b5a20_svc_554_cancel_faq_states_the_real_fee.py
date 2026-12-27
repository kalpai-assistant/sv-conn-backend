"""SVC-554: the shared cancel / reschedule FAQ states the real fee

The old answer said cancelling is free up to 2 hours before the slot. What is
charged (SVC-178) is a flat ₹49 once a professional has accepted, and only on
bookings paid online.

Data only, no DDL. Rewrites that one answer in ``services.faqs`` wherever both
the question and the answer still match the old text exactly. An answer edited
in the database, every other FAQ and the order are left alone, which is why
this does not re-run ``UPDATE_SERVICE_DETAILS``: that would overwrite whole
rows.

Both texts are frozen here on purpose, not imported from
``app/seed_data/service_details.py``: a later wording change there must not
change what this revision writes, or what its downgrade looks for.

On CI and any fresh database the services table is empty here; the seed scripts
write the new text.

Revision ID: c41d7e9b5a20
Revises: a2f1a8353862
Create Date: 2026-12-27 23:30:00.000000

"""

from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op

revision: str = "c41d7e9b5a20"
down_revision: str | None = "a2f1a8353862"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

QUESTION = "Can I cancel or reschedule?"
OLD_ANSWER = (
    "Yes, free of charge up to 2 hours before the scheduled time. Cancelling or "
    "rescheduling within 2 hours of the visit may attract a fee."
)
NEW_ANSWER = (
    "Cancelling is free until a professional accepts your booking. After that, a ₹49 "
    "fee applies if you paid online. Cash bookings have no cancellation fee. You can "
    "reschedule free of charge up to 2 hours before the scheduled time; rescheduling "
    "later than that may attract a fee."
)

_REPLACE_ANSWER = """
    UPDATE services
    SET faqs = (
        SELECT jsonb_agg(
            CASE
                WHEN faq ->> 'question' = :question AND faq ->> 'answer' = :old
                THEN jsonb_set(faq, '{answer}', to_jsonb(CAST(:new AS text)))
                ELSE faq
            END
            ORDER BY ord
        )
        FROM jsonb_array_elements(faqs) WITH ORDINALITY AS t(faq, ord)
    )
    WHERE jsonb_typeof(faqs) = 'array'
      AND faqs @> jsonb_build_array(
          jsonb_build_object('question', CAST(:question AS text), 'answer', CAST(:old AS text))
      )
"""


def _replace(old: str, new: str) -> None:
    op.get_bind().execute(sa.text(_REPLACE_ANSWER), {"question": QUESTION, "old": old, "new": new})


def upgrade() -> None:
    _replace(OLD_ANSWER, NEW_ANSWER)


def downgrade() -> None:
    _replace(NEW_ANSWER, OLD_ANSWER)
