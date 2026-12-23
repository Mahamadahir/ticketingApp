"""approval groups: a Pauses the SLA switch, copied onto each approval (#421)

Revision ID: a7e2c4b9d153
Revises: a420b7c3d9e1
Create Date: 2026-12-03 12:00:00.000000

Waiting for approvers outside IT pauses the SLA clock. Every group starts on, so every approval row (all asked of an
existing group) takes true. Requests in Awaiting approval at this moment start pausing now, with an event; the time
they have already waited is not given back.
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision: str = 'a7e2c4b9d153'
down_revision: Union[str, Sequence[str], None] = 'a420b7c3d9e1'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column('approvalgroup', sa.Column('pauses_sla', sa.Boolean(), server_default='true', nullable=False))
    op.add_column('ticketapproval', sa.Column('pauses_sla', sa.Boolean(), server_default='true', nullable=False))
    op.execute("UPDATE ticketapproval SET pauses_sla = g.pauses_sla FROM approvalgroup g WHERE g.id = ticketapproval.group_id")
    # A request waiting now: its pending approval's switch, or (waiting for approvers) its group's.
    waiting = """
        FROM ticket t
        WHERE t.status = 'AWAITING_APPROVAL' AND t.sla_paused_at IS NULL
          AND COALESCE(
                (SELECT a.pauses_sla FROM ticketapproval a WHERE a.ticket_id = t.id AND a.status = 'pending'),
                (SELECT g.pauses_sla FROM requesttype r JOIN approvalgroup g ON g.id = r.approval_group_id WHERE r.id = t.request_type_id),
                true)
    """
    op.execute(
        "INSERT INTO ticketevent (ticket_id, event_type, detail, created_at) SELECT t.id, 'sla_paused', 'awaiting approval', now() " + waiting
    )
    op.execute("UPDATE ticket SET sla_paused_at = now() WHERE id IN (SELECT t.id " + waiting + ")")


def downgrade() -> None:
    # The old code never pauses in Awaiting approval: the clock runs again for requests waiting now.
    op.execute("DELETE FROM ticketevent WHERE event_type = 'sla_paused' AND detail = 'awaiting approval'")
    op.execute("UPDATE ticket SET sla_paused_at = NULL WHERE status = 'AWAITING_APPROVAL'")
    op.drop_column('ticketapproval', 'pauses_sla')
    op.drop_column('approvalgroup', 'pauses_sla')
