"""messages: the outer forwarder is not the requester (#558)

Revision ID: c558f0a1d9e2
Revises: b531f0a2c7d4
Create Date: 2026-12-21 12:00:00.000000

`forward_relayed` on the message a forward opened a ticket with: the outer forwarder is someone other than the requester, agent or not,
so the requester's view is cut to their own block's original (app/forwards.py `requester_text`). Not backfilled: older tickets stay as they were.
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


revision: str = 'c558f0a1d9e2'
down_revision: Union[str, Sequence[str], None] = 'b531f0a2c7d4'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column("message", sa.Column("forward_relayed", sa.Boolean(), server_default="false", nullable=False))


def downgrade() -> None:
    op.drop_column("message", "forward_relayed")
