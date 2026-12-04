"""problems: a Next review date in place of a resolution target (#424)

Revision ID: b3f9d1a6e824
Revises: c4d8e1f5a926
Create Date: 2026-12-04 10:00:00.000000

A problem has no resolution target; its deadline is the end of its Next review day in the default time zone. Every open
problem (not Resolved or Closed) starts with a review 14 days (the placeholder `problem_review_days`, or the setting when an
admin has already stored one) from today in that zone, with a ticket event, and its resolution deadline is worked out again
from it. A backdated problem has no deadlines and keeps none. Resolved and closed problems are untouched.
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision: str = 'b3f9d1a6e824'
down_revision: Union[str, Sequence[str], None] = 'c4d8e1f5a926'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

DEFAULT_ZONE = "Europe/London"
DEFAULT_DAYS = 14


def upgrade() -> None:
    op.add_column('ticket', sa.Column('next_review_on', sa.Date(), nullable=True))
    connection = op.get_bind()
    stored_zone = connection.execute(sa.text("SELECT value FROM setting WHERE key = 'default_time_zone'")).scalar()
    known = {row[0] for row in connection.execute(sa.text("SELECT name FROM pg_timezone_names"))}
    zone = stored_zone.strip() if stored_zone and stored_zone.strip() in known else DEFAULT_ZONE
    stored_days = connection.execute(sa.text("SELECT value FROM setting WHERE key = 'problem_review_days'")).scalar()
    days = int(stored_days) if stored_days and stored_days.strip().isdigit() and int(stored_days) > 0 else DEFAULT_DAYS
    params = {"zone": zone, "days": days}
    open_problems = "type = 'PROBLEM' AND status NOT IN ('RESOLVED', 'CLOSED')"
    op.execute(sa.text(
        "INSERT INTO ticketevent (ticket_id, event_type, to_value, detail, created_at) "
        "SELECT id, 'review_date_changed', ((now() AT TIME ZONE :zone)::date + :days)::text, 'Next review dates started for existing problems', now() "
        f"FROM ticket WHERE {open_problems}"
    ).bindparams(**params))
    op.execute(sa.text(
        f"UPDATE ticket SET next_review_on = (now() AT TIME ZONE :zone)::date + :days WHERE {open_problems}"
    ).bindparams(**params))
    # The end of the review day in the zone: the first instant of the next day there, as a UTC timestamp.
    op.execute(sa.text(
        "UPDATE ticket SET resolution_due_at = (((next_review_on + 1)::timestamp AT TIME ZONE :zone) AT TIME ZONE 'UTC') "
        f"WHERE {open_problems} AND is_backdated = false"
    ).bindparams(zone=zone))


def downgrade() -> None:
    # Lossy: the old code measures a problem by its priority, but open problems keep the review-day deadline until their
    # deadlines are next worked out (a pause ending, a retype, a reopen), and the review events stay in the timeline.
    op.drop_column('ticket', 'next_review_on')
