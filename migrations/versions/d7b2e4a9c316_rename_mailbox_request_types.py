"""rename the two seeded mailbox request types (#526)

Data only, no schema change. The form now offers "Whose mailbox? Mine / Someone else's", so "my" in the names is wrong for the
second choice: "Forward my mail" becomes "Forward mail" and "Give someone access to my mailbox" becomes "Mailbox access".

A type is renamed only for the row with that `mailbox_action` (`forwarding`; `full_access`, which also serves Send As) and only
while its name still matches the old default, ignoring case and surrounding spaces; a name an admin chose is left alone. The
downgrade restores the old names under the mirror condition. Nothing else about a row is touched.

Revision ID: d7b2e4a9c316
Revises: a491c7e5b3d2
Create Date: 2026-12-14 15:00:00.000000

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision: str = 'd7b2e4a9c316'
down_revision: Union[str, Sequence[str], None] = 'a491c7e5b3d2'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

# (mailbox action, old default name, new default name)
RENAMES = (
    ("forwarding", "Forward my mail", "Forward mail"),
    ("full_access", "Give someone access to my mailbox", "Mailbox access"),
)


def _rename(action: str, from_name: str, to_name: str) -> None:
    op.get_bind().execute(
        sa.text(
            "UPDATE requesttype SET name = :to_name "
            "WHERE mailbox_action = :action AND lower(btrim(name)) = lower(:from_name) "
            # never create a duplicate name: the admin may already have another type called the new name
            "AND NOT EXISTS (SELECT 1 FROM requesttype other WHERE other.id <> requesttype.id AND lower(btrim(other.name)) = lower(:to_name))"
        ),
        {"action": action, "from_name": from_name, "to_name": to_name},
    )


def upgrade() -> None:
    for action, old, new in RENAMES:
        _rename(action, old, new)


def downgrade() -> None:
    for action, old, new in RENAMES:
        _rename(action, new, old)
