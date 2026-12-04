"""service requests have no impact, urgency or priority (#423)

Revision ID: c4d8e1f5a926
Revises: a7e2c4b9d153
Create Date: 2026-12-04 10:00:00.000000

A service request's SLA targets come from its kind of request and its urgency is its Due date, so it carries no impact,
urgency or priority. Open service requests (not resolved or closed) lose all three, with a priority_changed event each;
their stored deadlines stay as they are. Resolved and closed ones are left untouched (their history stays as it was). The
defaults a kind of request carried for impact and urgency (and a sub-request template's) are dropped: a kind now defaults
the team and the category only.
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision: str = 'c4d8e1f5a926'
down_revision: Union[str, Sequence[str], None] = 'a7e2c4b9d153'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

OPEN_SERVICE_REQUESTS = """
    FROM ticket t
    WHERE t.type = 'SERVICE_REQUEST' AND t.status NOT IN ('RESOLVED', 'CLOSED')
      AND (t.priority IS NOT NULL OR t.impact IS NOT NULL OR t.urgency IS NOT NULL)
"""


def clear_open_service_request_priorities(execute) -> None:
    """The data half of the upgrade, taking the function that runs a statement (`op.execute`; a connection's, in the tests)."""
    execute(
        "INSERT INTO ticketevent (ticket_id, event_type, from_value, to_value, detail, created_at) "
        "SELECT t.id, 'priority_changed', "
        "CASE WHEN t.priority IS NULL THEN NULL ELSE upper(t.priority) || ' (' || coalesce(t.impact, '?') || ' impact, ' || coalesce(t.urgency, '?') || ' urgency)' END, "
        "NULL, 'a service request has no priority', now() " + OPEN_SERVICE_REQUESTS
    )
    execute("UPDATE ticket SET impact = NULL, urgency = NULL, priority = NULL WHERE id IN (SELECT t.id " + OPEN_SERVICE_REQUESTS + ")")


def upgrade() -> None:
    clear_open_service_request_priorities(op.execute)
    for name, table in (
        ('ck_requestsubtemplate_impact', 'requestsubtemplate'), ('ck_requestsubtemplate_urgency', 'requestsubtemplate'),
        ('ck_requesttype_default_impact', 'requesttype'), ('ck_requesttype_default_urgency', 'requesttype'),
    ):
        op.drop_constraint(name, table, type_='check')
    op.drop_column('requesttype', 'default_impact')
    op.drop_column('requesttype', 'default_urgency')
    op.drop_column('requestsubtemplate', 'impact')
    op.drop_column('requestsubtemplate', 'urgency')


def downgrade() -> None:
    # The cleared priorities are not rebuilt: the old code treated a service request's priority as optional history.
    op.add_column('requestsubtemplate', sa.Column('urgency', sa.VARCHAR(), nullable=True))
    op.add_column('requestsubtemplate', sa.Column('impact', sa.VARCHAR(), nullable=True))
    op.add_column('requesttype', sa.Column('default_urgency', sa.VARCHAR(), nullable=True))
    op.add_column('requesttype', sa.Column('default_impact', sa.VARCHAR(), nullable=True))
    levels = "('low', 'medium', 'high')"
    op.create_check_constraint('ck_requesttype_default_urgency', 'requesttype', f"default_urgency IN {levels}")
    op.create_check_constraint('ck_requesttype_default_impact', 'requesttype', f"default_impact IN {levels}")
    op.create_check_constraint('ck_requestsubtemplate_urgency', 'requestsubtemplate', f"urgency IN {levels}")
    op.create_check_constraint('ck_requestsubtemplate_impact', 'requestsubtemplate', f"impact IN {levels}")
