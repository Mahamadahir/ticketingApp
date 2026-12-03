"""The #421 migration on seeded data, in a scratch database of its own: a request already in Awaiting approval starts
pausing when the migration runs (with an event); one that is not, does not."""

from tests.test_approval_groups_migration import REPO_ROOT, rows, scratch  # noqa: F401  (scratch is a fixture)

BEFORE = "f3a9c2d7e481"
AFTER = "a7e2c4b9d153"

SEED = """
INSERT INTO "user" (id, email, display_name, role, created_at) OVERRIDING SYSTEM VALUE VALUES (1,'a@x.com','A','END_USER',now());
INSERT INTO approvalgroup (id, name, created_at) VALUES (1,'Managers',now());
INSERT INTO requesttype (id, name, description, is_active, approval_group_id, pass_percent, created_at) VALUES (1,'Software','',true,1,51,now());
INSERT INTO ticket (id, number, subject, type, source, status, requester_email, request_type_id, needs_category_review, is_escalated,
  reported_at, created_at, updated_at) VALUES
 (1,101,'pending round','SERVICE_REQUEST','PORTAL','AWAITING_APPROVAL','req@x.com',1,false,false,now(),now(),now()),
 (2,102,'waiting for approvers','SERVICE_REQUEST','PORTAL','AWAITING_APPROVAL','req@x.com',1,false,false,now(),now(),now()),
 (3,103,'open already','SERVICE_REQUEST','PORTAL','OPEN','req@x.com',1,false,false,now(),now(),now());
INSERT INTO ticketapproval (id, ticket_id, group_id, pass_percent, voters, status, created_at) VALUES
 (1,1,1,51,1,'pending',now()),(2,3,1,51,1,'approved',now());
"""


def test_requests_waiting_now_start_pausing_when_the_migration_runs(scratch):  # noqa: F811
    alembic, connect = scratch
    alembic("upgrade", BEFORE)
    with connect() as connection, connection.cursor() as cursor:
        cursor.execute(SEED)

    alembic("upgrade", AFTER)

    assert rows(connect, "SELECT id, sla_paused_at IS NOT NULL FROM ticket ORDER BY id") == [(1, True), (2, True), (3, False)]
    assert rows(connect, "SELECT ticket_id, event_type, detail FROM ticketevent ORDER BY ticket_id") == [
        (1, "sla_paused", "awaiting approval"), (2, "sla_paused", "awaiting approval"),
    ]
    assert rows(connect, "SELECT id, pauses_sla FROM ticketapproval ORDER BY id") == [(1, True), (2, True)]
    assert rows(connect, "SELECT pauses_sla FROM approvalgroup") == [(True,)]

    alembic("downgrade", "-1")
    assert rows(connect, "SELECT sla_paused_at IS NULL FROM ticket WHERE id = 1") == [(True,)]
    assert rows(connect, "SELECT count(*) FROM information_schema.columns WHERE column_name = 'pauses_sla'") == [(0,)]
