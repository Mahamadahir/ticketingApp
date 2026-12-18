"""messages: how a forward that opened a ticket is shown (#531)

Revision ID: b531f0a2c7d4
Revises: a491c7e5b3d2
Create Date: 2026-12-18 12:00:00.000000

Two small facts about the message a forward opened a ticket with, written once by ingest (app/inbound.py) from the forward decision
(app/forwards.py): which forwarded block belongs to the person who became the requester (`forward_block`, a position in the chain,
null when the message is not an opening forward) and whether the forwarder wrote anything above it after the "Treat as empty" rules
(`forward_wrote`). They are stored because the rules need the directory (the forwarder's job title, a Graph call) which the ticket page
must not make, and because the requester's block cannot be found again from the text alone. No words or names are stored.
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision: str = 'b531f0a2c7d4'
down_revision: Union[str, Sequence[str], None] = 'a491c7e5b3d2'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column("message", sa.Column("forward_block", sa.Integer(), nullable=True))
    op.add_column("message", sa.Column("forward_wrote", sa.Boolean(), server_default="false", nullable=False))


def downgrade() -> None:
    op.drop_column("message", "forward_wrote")
    op.drop_column("message", "forward_block")
