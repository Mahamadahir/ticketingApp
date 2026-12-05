"""mailbox changes: the id of the "it has started" notice (#454)

Revision ID: d7e2a9b4c615
Revises: b3f9d1a6e824
Create Date: 2026-12-05 12:00:00.000000

The Teams copy of the notice that a mailbox change has started carries a Stop now button; this column says which message that
notice is. Only a pointer (no foreign key), null on every change made before this.
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision: str = 'd7e2a9b4c615'
down_revision: Union[str, Sequence[str], None] = 'b3f9d1a6e824'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column("mailbox_change", sa.Column("started_message_id", sa.Integer(), nullable=True))


def downgrade() -> None:
    op.drop_column("mailbox_change", "started_message_id")
