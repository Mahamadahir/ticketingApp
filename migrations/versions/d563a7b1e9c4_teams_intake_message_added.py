"""teams intake: the outcome message_added (#563)

Revision ID: d563a7b1e9c4
Revises: c558f0a1d9e2
Create Date: 2026-12-22 12:00:00.000000

Log as ticket can add a Teams message to an existing ticket: the `TeamsIntake` row of such a message has the outcome
`message_added` (app/teams_log_message.py). Only the CHECK constraint changes.
"""
from typing import Sequence, Union

from alembic import op


revision: str = 'd563a7b1e9c4'
down_revision: Union[str, Sequence[str], None] = 'c558f0a1d9e2'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

OLD = "outcome IN ('processing', 'ticket_created', 'reply_added', 'asked', 'expired', 'moved') OR outcome LIKE 'ignored_%'"
NEW = "outcome IN ('processing', 'ticket_created', 'reply_added', 'asked', 'expired', 'moved', 'message_added') OR outcome LIKE 'ignored_%'"


def upgrade() -> None:
    op.drop_constraint("ck_teamsintake_outcome", "teamsintake", type_="check")
    op.create_check_constraint("ck_teamsintake_outcome", "teamsintake", NEW)


def downgrade() -> None:
    op.execute("DELETE FROM teamsintake WHERE outcome = 'message_added'")
    op.drop_constraint("ck_teamsintake_outcome", "teamsintake", type_="check")
    op.create_check_constraint("ck_teamsintake_outcome", "teamsintake", OLD)
