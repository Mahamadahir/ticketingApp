"""merge tickets (#381)

Revision ID: c7d2e9f1a346
Revises: b6e1c4a8d357
Create Date: 2026-11-30 15:00:00.000000

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa
import sqlmodel


# revision identifiers, used by Alembic.
revision: str = 'c7d2e9f1a346'
down_revision: Union[str, Sequence[str], None] = 'b6e1c4a8d357'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    with op.batch_alter_table('ticket', schema=None) as batch_op:
        batch_op.add_column(sa.Column('merged_into_id', sa.Integer(), nullable=True))
        batch_op.add_column(sa.Column('merged_at', sqlmodel.sql.sqltypes.UTCDateTime(), nullable=True))
        batch_op.add_column(sa.Column('merged_by_id', sa.Integer(), nullable=True))
        batch_op.create_index(batch_op.f('ix_ticket_merged_into_id'), ['merged_into_id'], unique=False)
        batch_op.create_foreign_key('fk_ticket_merged_into_id', 'ticket', ['merged_into_id'], ['id'])
        batch_op.create_foreign_key('fk_ticket_merged_by_id', 'user', ['merged_by_id'], ['id'])
    with op.batch_alter_table('message', schema=None) as batch_op:
        batch_op.add_column(sa.Column('merged_from_ticket_id', sa.Integer(), nullable=True))
        batch_op.create_index(batch_op.f('ix_message_merged_from_ticket_id'), ['merged_from_ticket_id'], unique=False)
        batch_op.create_foreign_key('fk_message_merged_from_ticket_id', 'ticket', ['merged_from_ticket_id'], ['id'])
    with op.batch_alter_table('ticketfollower', schema=None) as batch_op:
        batch_op.add_column(sa.Column('merged_from_ticket_id', sa.Integer(), nullable=True))
        batch_op.create_foreign_key('fk_ticketfollower_merged_from_ticket_id', 'ticket', ['merged_from_ticket_id'], ['id'])


def downgrade() -> None:
    with op.batch_alter_table('ticketfollower', schema=None) as batch_op:
        batch_op.drop_constraint('fk_ticketfollower_merged_from_ticket_id', type_='foreignkey')
        batch_op.drop_column('merged_from_ticket_id')
    with op.batch_alter_table('message', schema=None) as batch_op:
        batch_op.drop_constraint('fk_message_merged_from_ticket_id', type_='foreignkey')
        batch_op.drop_index(batch_op.f('ix_message_merged_from_ticket_id'))
        batch_op.drop_column('merged_from_ticket_id')
    with op.batch_alter_table('ticket', schema=None) as batch_op:
        batch_op.drop_constraint('fk_ticket_merged_by_id', type_='foreignkey')
        batch_op.drop_constraint('fk_ticket_merged_into_id', type_='foreignkey')
        batch_op.drop_index(batch_op.f('ix_ticket_merged_into_id'))
        batch_op.drop_column('merged_by_id')
        batch_op.drop_column('merged_at')
        batch_op.drop_column('merged_into_id')
