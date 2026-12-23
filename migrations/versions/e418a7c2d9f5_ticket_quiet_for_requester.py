"""ticket.quiet_for_requester (#418)

A ticket logged by a "Resolved - category" forward tells the requester and followers nothing about being resolved or closed
until the requester engages. Nothing structured already recorded that a ticket was logged that way (only the wording of an
agents-only event, written after the resolve), so it is a column. Tickets logged before this migration stay as they were.

Revision ID: e418a7c2d9f5
Revises: d7b3e9a15c28
"""

from alembic import op
import sqlalchemy as sa

revision = "e418a7c2d9f5"
down_revision = "d7b3e9a15c28"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("ticket", sa.Column("quiet_for_requester", sa.Boolean(), server_default="false", nullable=False))


def downgrade() -> None:
    op.drop_column("ticket", "quiet_for_requester")
