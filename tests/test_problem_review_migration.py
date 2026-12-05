"""The #424 migration on seeded data, in a scratch database of its own: every open problem gets a Next review 14 days
from today in the default zone, an event and a deadline at the end of that day; resolved problems and other types are
untouched."""

from tests.test_approval_groups_migration import REPO_ROOT, rows, scratch  # noqa: F401  (scratch is a fixture)

BEFORE = "c4d8e1f5a926"
AFTER = "b3f9d1a6e824"

SEED = """
INSERT INTO ticket (id, number, subject, type, source, status, requester_email, needs_category_review, is_escalated,
  is_backdated, reported_at, created_at, updated_at) VALUES
 (1,101,'open problem','PROBLEM','PORTAL','OPEN','req@x.com',false,false,false,now(),now(),now()),
 (2,102,'waiting problem','PROBLEM','PORTAL','AWAITING_USER','req@x.com',false,false,false,now(),now(),now()),
 (3,103,'resolved problem','PROBLEM','PORTAL','RESOLVED','req@x.com',false,false,false,now(),now(),now()),
 (4,104,'an incident','INCIDENT','PORTAL','OPEN','req@x.com',false,false,false,now(),now(),now()),
 (5,105,'backdated problem','PROBLEM','PORTAL','OPEN','req@x.com',false,false,true,now(),now(),now());
"""


def test_open_problems_get_a_review_date_and_a_deadline(scratch):  # noqa: F811
    alembic, connect = scratch
    alembic("upgrade", BEFORE)
    with connect() as connection, connection.cursor() as cursor:
        cursor.execute(SEED)

    alembic("upgrade", AFTER)

    dates = rows(connect, "SELECT id, next_review_on - (now() AT TIME ZONE 'Europe/London')::date FROM ticket ORDER BY id")
    assert [(i, d) for i, d in dates] == [(1, 14), (2, 14), (3, None), (4, None), (5, 14)]
    # The deadline is the end of the review day in Europe/London, as UTC.
    ends = rows(
        connect,
        "SELECT id, resolution_due_at = ((next_review_on + 1)::timestamp AT TIME ZONE 'Europe/London') AT TIME ZONE 'UTC' "
        "FROM ticket WHERE id IN (1, 2) ORDER BY id",
    )
    assert ends == [(1, True), (2, True)]
    assert rows(connect, "SELECT id FROM ticket WHERE resolution_due_at IS NOT NULL ORDER BY id") == [(1,), (2,)]  # not backdated, not resolved
    assert rows(connect, "SELECT ticket_id, event_type FROM ticketevent ORDER BY ticket_id") == [
        (1, "review_date_changed"), (2, "review_date_changed"), (5, "review_date_changed"),
    ]

    alembic("downgrade", "-1")
    assert rows(connect, "SELECT count(*) FROM information_schema.columns WHERE column_name = 'next_review_on'") == [(0,)]
