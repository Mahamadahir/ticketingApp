"""tickets: the internal "Training would help" tick (#491)

Revision ID: a491c7e5b3d2
Revises: d7e2a9b4c615
Create Date: 2026-12-08 12:00:00.000000

An agent's tick on the Resolve card that the cause was how the requester used the system. Internal: never shown to the
requester. Who ticked it and when sit beside it (null when not ticked).
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision: str = 'a491c7e5b3d2'
down_revision: Union[str, Sequence[str], None] = 'd7e2a9b4c615'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column("ticket", sa.Column("training_would_help", sa.Boolean(), server_default="false", nullable=False))
    op.add_column("ticket", sa.Column("training_marked_by_id", sa.Integer(), nullable=True))
    op.add_column("ticket", sa.Column("training_marked_at", sa.DateTime(timezone=True), nullable=True))
    op.create_foreign_key("fk_ticket_training_marked_by_id_user", "ticket", "user", ["training_marked_by_id"], ["id"])


def downgrade() -> None:
    op.drop_constraint("fk_ticket_training_marked_by_id_user", "ticket", type_="foreignkey")
    op.drop_column("ticket", "training_marked_at")
    op.drop_column("ticket", "training_marked_by_id")
    op.drop_column("ticket", "training_would_help")
