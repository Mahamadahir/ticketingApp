"""ticket types: Scheduled for date and reason; Due and Required by only on service requests (#372)

Adds ticket.scheduled_for and ticket.scheduled_reason: the day an incident, major incident or problem in Scheduled
comes back to Open, and why. It is never an SLA target (only a service request's Due date is), and the SLA clock is
paused while such a ticket is Scheduled.

Existing tickets that are not service requests and are not resolved or closed (resolved and closed ones keep the
deadline they were judged against):
- one with a Due date that is Scheduled: the Due date becomes its Scheduled-for date (reason "Kept from its Due date
  when Due became service requests only"), and its SLA clock is paused from when it went into Scheduled;
- one with a Due date that is not Scheduled: the Due date is cleared;
- a Required by date is cleared.
Each change is a ticket event. The resolution deadline of every ticket that had a Due date is worked out again from its
priority: SLA start + time paused + the priority's resolution target (the stored setting, else the placeholder default
of app/settings_store.py as it was when this ran; a blank setting means no target). A ticket reopened since resolving
(a reopen restarts the target) keeps its deadline, as the Due date was not its target.

Revision ID: b372c1a9d4e7
Revises: a359e1c7d2b4
Create Date: 2026-11-30 12:00:00.000000

"""
from datetime import timedelta
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa
import sqlmodel


# revision identifiers, used by Alembic.
revision: str = 'b372c1a9d4e7'
down_revision: Union[str, Sequence[str], None] = 'a359e1c7d2b4'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

# The placeholder resolution targets in minutes, used for a priority with no stored setting.
DEFAULT_RESOLUTION_MINUTES = {'p1': 240, 'p2': 480, 'p3': 4320, 'p4': 10080}
KEPT_REASON = 'Kept from its Due date when Due became service requests only (#372)'
CLEARED_REASON = 'Due date removed: only service requests have one (#372)'


def _resolution_minutes(connection, priority):
    row = connection.execute(
        sa.text('SELECT value FROM setting WHERE key = :key'), {'key': f'sla_{priority}_resolution_minutes'}
    ).first()
    if row is None:
        return DEFAULT_RESOLUTION_MINUTES.get(priority)
    value = (row[0] or '').strip()
    return int(value) if value.isascii() and value.isdigit() else None  # blank: not tracked


def _event(connection, ticket_id, event_type, from_value, to_value, detail):
    connection.execute(
        sa.text(
            'INSERT INTO ticketevent (ticket_id, event_type, actor_email, from_value, to_value, detail, created_at) '
            'VALUES (:t, :e, NULL, :f, :v, :d, now() AT TIME ZONE \'UTC\')'
        ),
        {'t': ticket_id, 'e': event_type, 'f': from_value, 'v': to_value, 'd': detail},
    )


def upgrade() -> None:
    with op.batch_alter_table('ticket', schema=None) as batch_op:
        batch_op.add_column(sa.Column('scheduled_for', sa.Date(), nullable=True))
        batch_op.add_column(sa.Column('scheduled_reason', sqlmodel.sql.sqltypes.AutoString(), nullable=True))

    connection = op.get_bind()
    rows = connection.execute(sa.text(
        "SELECT id, status, due_on, required_by, priority, is_backdated, sla_starts_at, created_at, sla_paused_seconds, "
        "resolution_restarted_at, resolution_restart_paused_seconds, updated_at "
        "FROM ticket WHERE type <> 'SERVICE_REQUEST' AND status NOT IN ('RESOLVED', 'CLOSED') "
        "AND (due_on IS NOT NULL OR required_by IS NOT NULL OR status = 'SCHEDULED') ORDER BY id"
    )).all()
    for row in rows:
        scheduled = row.status == 'SCHEDULED'
        if row.required_by is not None:
            _event(connection, row.id, 'required_by_changed', row.required_by.isoformat(), None, CLEARED_REASON)
        if row.due_on is not None:
            if scheduled:
                _event(connection, row.id, 'scheduled_for_changed', None, row.due_on.isoformat(), KEPT_REASON)
            else:
                _event(connection, row.id, 'due_changed', row.due_on.isoformat(), None, CLEARED_REASON)
        paused_since = None
        if scheduled:
            moved = connection.execute(sa.text(
                "SELECT MAX(created_at) FROM ticketevent WHERE ticket_id = :t AND event_type = 'status_changed' AND to_value = 'scheduled'"
            ), {'t': row.id}).scalar()
            paused_since = moved or row.updated_at
        if row.due_on is not None and row.resolution_restarted_at is None:
            # The Due date was the target: the target is the priority's again, counting only the time paused so far.
            minutes = None if row.priority is None or row.is_backdated else _resolution_minutes(connection, row.priority)
            deadline = None
            if minutes:
                start = row.sla_starts_at or row.created_at
                deadline = start + timedelta(seconds=row.sla_paused_seconds) + timedelta(minutes=minutes)
            connection.execute(sa.text('UPDATE ticket SET resolution_due_at = :d WHERE id = :t'), {'d': deadline, 't': row.id})
        connection.execute(
            sa.text(
                'UPDATE ticket SET required_by = NULL, '
                'due_on = NULL, due_set_by_hand = false, '
                'scheduled_for = :s, scheduled_reason = :r, sla_paused_at = COALESCE(sla_paused_at, :p) '
                'WHERE id = :t'
            ),
            {
                's': row.due_on if scheduled else None, 'r': KEPT_REASON if scheduled and row.due_on is not None else None,
                'p': paused_since, 't': row.id,
            },
        )


def downgrade() -> None:
    with op.batch_alter_table('ticket', schema=None) as batch_op:
        batch_op.drop_column('scheduled_reason')
        batch_op.drop_column('scheduled_for')
