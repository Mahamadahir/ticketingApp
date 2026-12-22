"""seed the "Mailbox access approvers" group on the mailbox request types

Data only, no schema change (#519; tracker #305). The portal offers "Someone else's" mailbox only for a mailbox request type with an
approval group (`offers_someone_elses`, #311), and the two types seeded by `c3f8a2d6b941` have none. This creates the group
"Mailbox access approvers" and sets it on those types, so the option appears on every environment without setting it up by hand.

- The group is created only when no group has that name (case-insensitive); an existing one is reused as it is. It is created with
  no members: people differ per environment, so an admin adds them under Admin > Approval groups. Until then the types stay off (the
  editor will not switch a type on while its group has no active member).
- The group is set on each request type whose `mailbox_action` is `forwarding` or `full_access` and that has NO approval group yet
  (matched by action, not by name, so a type an admin renamed is still covered). A type that already has a group is never touched,
  and no other column of any row is changed. A type that is already ON (an admin switched it on with no group) gets the group only
  when the group already has an active member: the editor will not switch a type on over an empty group, and an active type with an
  empty group would offer "Someone else's" with nobody to ask.

Running it again changes nothing. The downgrade is a no-op, like the seed migration's: afterwards nobody can tell which types this
migration linked and which an admin linked to the same group, and an approval group is never deleted (an approval keeps its group).

Revision ID: d7b3e9a15c28
Revises: a551b3c4d5e6
Create Date: 2026-12-14 10:00:00.000000

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision: str = 'd7b3e9a15c28'
down_revision: Union[str, Sequence[str], None] = 'a551b3c4d5e6'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

GROUP_NAME = "Mailbox access approvers"
ACTIONS = ("forwarding", "full_access")


def upgrade() -> None:
    connection = op.get_bind()
    # Rows loaded with explicit ids can leave the id sequence behind them: move it past them first, never backwards.
    connection.execute(
        sa.text(
            "SELECT setval(pg_get_serial_sequence('approvalgroup', 'id'), "
            "GREATEST((SELECT COALESCE(MAX(id), 1) FROM approvalgroup), (SELECT last_value FROM approvalgroup_id_seq)))"
        )
    )
    connection.execute(
        sa.text(
            "INSERT INTO approvalgroup (name, pauses_sla, created_at) "
            "SELECT :name, TRUE, NOW() WHERE NOT EXISTS (SELECT 1 FROM approvalgroup WHERE lower(name) = lower(:name))"
        ),
        {"name": GROUP_NAME},
    )
    connection.execute(
        sa.text(
            "UPDATE requesttype SET approval_group_id = "
            "(SELECT id FROM approvalgroup WHERE lower(name) = lower(:name) ORDER BY id LIMIT 1) "
            "WHERE mailbox_action IN ('forwarding', 'full_access') AND approval_group_id IS NULL "
            "AND (NOT is_active OR EXISTS (SELECT 1 FROM approvalgroupmember m JOIN \"user\" u ON u.id = m.user_id "
            "WHERE m.group_id = (SELECT id FROM approvalgroup WHERE lower(name) = lower(:name) ORDER BY id LIMIT 1) AND u.is_active))"
        ),
        {"name": GROUP_NAME},
    )


def downgrade() -> None:
    """A no-op: see the module note."""
