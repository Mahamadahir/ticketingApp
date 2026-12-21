"""mailbox changes: people's names and when each email was sent (#536)

Revision ID: e5a1c7d93b42
Revises: d7b2e4a9c316
Create Date: 2026-12-18 14:00:00.000000

`owner_name` and `target_name` are the display names the person was chosen with (the people picker or the Entra lookup), so the
emails show names even for someone with no account. `started_notified_at` and `stopped_notified_at` say when the started and
stopped emails of this change were sent: changes on one request that start or end together share one email per person, held until
the last of them has settled, and these columns (not memory in the worker) are what keeps it from being sent twice or lost on a
restart. Changes that were already on or ended before this are marked as told, so nothing is sent for them now.
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa
import sqlmodel


# revision identifiers, used by Alembic.
revision: str = 'e5a1c7d93b42'
down_revision: Union[str, Sequence[str], None] = 'd7b2e4a9c316'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column("mailbox_change", sa.Column("owner_name", sqlmodel.sql.sqltypes.AutoString(), nullable=True))
    op.add_column("mailbox_change", sa.Column("target_name", sqlmodel.sql.sqltypes.AutoString(), nullable=True))
    op.add_column("mailbox_change", sa.Column("started_notified_at", sqlmodel.sql.sqltypes.UTCDateTime(), nullable=True))
    op.add_column("mailbox_change", sa.Column("stopped_notified_at", sqlmodel.sql.sqltypes.UTCDateTime(), nullable=True))
    op.execute("UPDATE mailbox_change SET started_notified_at = applied_at WHERE applied_at IS NOT NULL")
    op.execute("UPDATE mailbox_change SET stopped_notified_at = removed_at WHERE removed_at IS NOT NULL")


def downgrade() -> None:
    op.drop_column("mailbox_change", "stopped_notified_at")
    op.drop_column("mailbox_change", "started_notified_at")
    op.drop_column("mailbox_change", "target_name")
    op.drop_column("mailbox_change", "owner_name")
