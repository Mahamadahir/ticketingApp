"""request type SLA targets: first_response_minutes and fulfilment_days

Revision ID: a420b7c3d9e1
Revises: f3a9c2d7e481
Create Date: 2026-12-03 10:00:00.000000

Issue #420. A service request's SLA targets come from its kind of request: minutes to the first response and whole days
to fulfil it (24/7). Both are optional; blank uses the sr_first_response_minutes and sr_fulfilment_days settings. No
ticket's stored deadlines change.
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision: str = 'a420b7c3d9e1'
down_revision: Union[str, Sequence[str], None] = 'f3a9c2d7e481'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column('requesttype', sa.Column('first_response_minutes', sa.Integer(), nullable=True))
    op.add_column('requesttype', sa.Column('fulfilment_days', sa.Integer(), nullable=True))


def downgrade() -> None:
    op.drop_column('requesttype', 'fulfilment_days')
    op.drop_column('requesttype', 'first_response_minutes')
