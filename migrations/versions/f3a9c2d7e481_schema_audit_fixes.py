"""schema audit fixes: hot-path and search indexes, redundant indexes dropped, CHECK constraints, unused column dropped

Revision ID: f3a9c2d7e481
Revises: d8a3f5b1c209
Create Date: 2026-12-02 16:00:00.000000

From the schema audit of 2 Dec 2026:
- indexes for the queues and access checks (ticket team/assignee with status, category, the requester address as every
  query writes it), a ticket's messages, the audit log, the foreign keys the admin pages and deletion look up, and search
  (full-text GIN and pg_trgm trigram indexes; on Azure, pg_trgm must be allowed in `azure.extensions`, see postgres.bicep);
- ten single-column indexes dropped, each the first column of a unique or composite index on the same table;
- ticket.graph_conversation_id dropped: nothing ever wrote it (threading uses inboundmail.conversation_id);
- CHECK constraints keeping every fixed-vocabulary text column to its words, and four address columns to lower case;
- outboundemail.attachment_ids from comma-separated text to integer[]; the json columns to jsonb;
- server defaults on the older NOT NULL booleans, so raw inserts need not name them.

The constraint lists are frozen here as they were on 2 Dec 2026. A later new value needs its own migration; the model and
this list are compared by tests/test_schema_migrations.py.
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql


# revision identifiers, used by Alembic.
revision: str = 'f3a9c2d7e481'
down_revision: Union[str, Sequence[str], None] = 'd8a3f5b1c209'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


CHECKS = [
    ('ck_actiontoken_kind', 'actiontoken', "kind IN ('feedback', 'reopen')"),
    ('ck_approvalvote_decision', 'approvalvote', "decision IN ('pending', 'approved', 'declined', 'not_needed')"),
    ('ck_bot_message_kind', 'bot_message', "kind IN ('resolution', 'awaiting_user', 'approval', 'other')"),
    ('ck_inboundmail_outcome', 'inboundmail', "outcome IN ('processing', 'ticket_created', 'reply_added', 'forward_joined') OR outcome LIKE 'ignored_%'"),
    ('ck_linked_identity_email_lower', 'linked_identity', 'email = lower(email)'),
    ('ck_linked_identity_method', 'linked_identity', "method IN ('admin', 'sign_in', 'email_code', 'email_changed')"),
    ('ck_linked_identity_status', 'linked_identity', "status IN ('pending', 'active', 'unlinked', 'declined')"),
    ('ck_mailbox_change_kind', 'mailbox_change', "kind IN ('forwarding', 'full_access', 'send_as')"),
    ('ck_mailbox_change_state', 'mailbox_change', "state IN ('scheduled', 'applying', 'active', 'removing', 'ended', 'failed', 'cancelled')"),
    ('ck_message_channel', 'message', "channel IN ('email', 'portal', 'teams', 'agent', 'system')"),
    ('ck_message_msp_forward', 'message', "msp_forward IN ('not_needed', 'pending', 'forwarded', 'dismissed', 'internal')"),
    ('ck_mspunmatchedmail_status', 'mspunmatchedmail', "status IN ('open', 'linked', 'dismissed')"),
    ('ck_neverfollowaddress_email_lower', 'neverfollowaddress', 'email = lower(email)'),
    ('ck_notification_kind', 'notification', "kind IN ('assigned', 'mentioned', 'replied', 'reopened', 'approval_withdrawn', 'approval_overdue', 'approval_waiting', 'due_today', 'ticket_merged', 'mailbox_change_failed', 'approval_no_active_approvers', 'link_requested', 'outage_mode', 'break_glass_sign_in', 'account_deactivated', 'chase_given_up', 'msp_unacknowledged', 'msp_handoff_warning', 'msp_handed_off', 'agent_emailed', 'awaiting_you', 'ticket_resolved', 'ticket_closed', 'approval_outcome', 'subrequest_created')"),
    ('ck_notificationpreference_channel', 'notificationpreference', "channel IN ('in_app', 'teams', 'email')"),
    ('ck_notificationpreference_kind', 'notificationpreference', "kind IN ('assigned', 'mentioned', 'replied', 'reopened', 'due_today', 'mailbox_change_failed', 'msp_unacknowledged', 'msp_handoff_warning', 'msp_handed_off', 'agent_emailed', 'awaiting_you', 'ticket_resolved', 'ticket_closed', 'approval_outcome', 'subrequest_created', 'raised_for_you', 'follower_update', 'approval_request', 'approval_waiting', 'approval_overdue')"),
    ('ck_outboundemail_kind', 'outboundemail', "kind IN ('reply', 'notice', 'raised_for_you', 'approval', 'approval_reminder', 'approval_overdue', 'approval_withdrawn', 'acknowledgement', 'merge_notice', 'split_notice', 'chase', 'msp_handoff', 'msp_release', 'msp_forward', 'emergency_reset', 'requester_changed', 'mailbox_change', 'forward_already_logged', 'follower_update')"),
    ('ck_outboundemail_reaction_kind', 'outboundemail', "reaction_kind IN ('resolution', 'awaiting_user', 'approval', 'other')"),
    ('ck_requestertimezone_source', 'requestertimezone', "source IN ('mailbox')"),
    ('ck_requestsubtemplate_impact', 'requestsubtemplate', "impact IN ('low', 'medium', 'high')"),
    ('ck_requestsubtemplate_urgency', 'requestsubtemplate', "urgency IN ('low', 'medium', 'high')"),
    ('ck_requesttype_default_impact', 'requesttype', "default_impact IN ('low', 'medium', 'high')"),
    ('ck_requesttype_default_urgency', 'requesttype', "default_urgency IN ('low', 'medium', 'high')"),
    ('ck_requesttype_mailbox_action', 'requesttype', "mailbox_action IN ('forwarding', 'full_access', 'send_as')"),
    ('ck_requesttypequestion_kind', 'requesttypequestion', "kind IN ('text', 'choice', 'yes_no', 'date')"),
    ('ck_scheduled_job_run_outcome', 'scheduled_job_run', "outcome IN ('running', 'did_work', 'nothing_to_do', 'failed', 'did_not_finish')"),
    ('ck_teamsintake_outcome', 'teamsintake', "outcome IN ('processing', 'ticket_created', 'reply_added', 'asked', 'expired', 'moved') OR outcome LIKE 'ignored_%'"),
    ('ck_teamspost_kind', 'teamspost', "kind IN ('new_ticket', 'notification', 'requester_message')"),
    ('ck_thankscandidate_status', 'thankscandidate', "status IN ('pending', 'dismissed', 'rule')"),
    ('ck_thanksrule_match_type', 'thanksrule', "match_type IN ('equals', 'starts_with', 'contains', 'ends_with')"),
    ('ck_ticket_impact', 'ticket', "impact IN ('low', 'medium', 'high')"),
    ('ck_ticket_last_requester_channel', 'ticket', "last_requester_channel IN ('email', 'portal', 'teams')"),
    ('ck_ticket_priority', 'ticket', "priority IN ('p1', 'p2', 'p3', 'p4')"),
    ('ck_ticket_urgency', 'ticket', "urgency IN ('low', 'medium', 'high')"),
    ('ck_ticket_reaction_channel', 'ticket_reaction', "channel IN ('teams', 'email')"),
    ('ck_ticket_reaction_message_kind', 'ticket_reaction', "message_kind IN ('resolution', 'awaiting_user', 'approval', 'other')"),
    ('ck_ticket_reaction_sentiment', 'ticket_reaction', "sentiment IN ('positive', 'negative', 'neutral')"),
    ('ck_ticketapproval_status', 'ticketapproval', "status IN ('pending', 'approved', 'declined', 'waived', 'withdrawn', 'superseded')"),
    ('ck_ticketfollower_email_lower', 'ticketfollower', 'email = lower(email)'),
    ('ck_treatasemptyrule_match_type', 'treatasemptyrule', "match_type IN ('equals', 'starts_with', 'contains', 'ends_with')"),
    ('ck_user_email_lower', 'user', 'email = lower(email)'),
    ('ck_user_theme', 'user', "theme IN ('light', 'dark')"),
    ('ck_user_time_zone_source', 'user', "time_zone_source IN ('browser', 'manual')"),
]

# Address columns stored lower case: rows written before the constraint are normalised first. A clash this creates (two rows
# differing only by case) fails the unique index and stops the migration, which then needs a person to merge them.
LOWER_CASE = [("user", "email"), ("ticketfollower", "email"), ("neverfollowaddress", "email"), ("linked_identity", "email")]

REDUNDANT = [
    ("ix_ticketfollower_ticket_id", "ticketfollower", ["ticket_id"]),
    ("ix_category_parent_id", "category", ["parent_id"]),
    ("ix_notificationpreference_user_id", "notificationpreference", ["user_id"]),
    ("ix_attachment_ticket_id", "attachment", ["ticket_id"]),
    ("ix_outboundemail_about_message_id", "outboundemail", ["about_message_id"]),
    ("ix_approvalgroupmember_group_id", "approvalgroupmember", ["group_id"]),
    ("ix_approvalvote_approval_id", "approvalvote", ["approval_id"]),
    ("ix_relatedticket_ticket_id", "relatedticket", ["ticket_id"]),
    ("ix_userpermission_user_id", "userpermission", ["user_id"]),
    ("ix_ticketanswer_ticket_id", "ticketanswer", ["ticket_id"]),
]

PLAIN_INDEXES = [
    ("ix_ticket_team_status", "ticket", ["team_id", "status"]),
    ("ix_ticket_assignee_status", "ticket", ["assigned_agent_id", "status"]),
    ("ix_ticket_category_id", "ticket", ["category_id"]),
    ("ix_message_ticket_id", "message", ["ticket_id", "created_at"]),
    ("ix_auditlog_entity", "auditlog", ["entity_type", "entity_id"]),
    ("ix_auditlog_created_at", "auditlog", ["created_at"]),
    ("ix_auditlog_actor_email", "auditlog", ["actor_email"]),
    ("ix_teammembership_team_id", "teammembership", ["team_id"]),
    ("ix_category_team_id", "category", ["team_id"]),
    ("ix_ticketfollower_user_id", "ticketfollower", ["user_id"]),
    ("ix_ticket_presence_user_id", "ticket_presence", ["user_id"]),
    ("ix_attachment_uploaded_by_id", "attachment", ["uploaded_by_id"]),
    ("ix_activitylog_actor_user_id", "activitylog", ["actor_user_id"]),
]

JSON_COLUMNS = [
    ("ticket", "pending_subrequests", None),
    ("requestsubtemplate", "condition_groups", "'[]'"),
    ("requesttypequestion", "options", "'[]'"),
    ("scheduled_job_run", "summary_counts", "'{}'"),
    ("scheduled_job_run", "ticket_ids", "'[]'"),
]

BOOLEAN_DEFAULTS = [
    ("ticket", "needs_category_review", "false"),
    ("ticket", "is_escalated", "false"),
    ("ticketfollower", "is_internal", "false"),
    ("category", "is_other", "false"),
    ("category", "is_active", "true"),
    ("cannedresponse", "is_active", "true"),
    ("thanksrule", "enabled", "true"),
    ("treatasemptyrule", "enabled", "true"),
    ("requesttype", "is_active", "true"),
]


def upgrade() -> None:
    op.execute("CREATE EXTENSION IF NOT EXISTS pg_trgm")

    for name, table, columns in REDUNDANT:
        op.drop_index(name, table_name=table)
    for name, table, columns in PLAIN_INDEXES:
        op.create_index(name, table, columns)
    op.create_index("ix_ticket_requester_email_lower", "ticket", [sa.text("lower(TRIM(BOTH FROM requester_email))")])
    op.create_index("ix_ticket_subject_fts", "ticket", [sa.text("to_tsvector('english', subject)")], postgresql_using="gin")
    op.create_index(
        "ix_ticket_subject_trgm", "ticket", ["subject"], postgresql_using="gin", postgresql_ops={"subject": "gin_trgm_ops"},
    )
    op.create_index(
        "ix_ticket_requester_email_trgm", "ticket", ["requester_email"], postgresql_using="gin",
        postgresql_ops={"requester_email": "gin_trgm_ops"},
    )
    op.create_index(
        "ix_message_body_fts", "message", [sa.text("to_tsvector('english', body)")], postgresql_using="gin",
        postgresql_where=sa.text("deleted_at IS NULL"),
    )
    op.create_index(
        "ix_message_body_trgm", "message", ["body"], postgresql_using="gin", postgresql_ops={"body": "gin_trgm_ops"},
        postgresql_where=sa.text("deleted_at IS NULL"),
    )

    op.drop_index("ix_ticket_graph_conversation_id", table_name="ticket")
    op.drop_column("ticket", "graph_conversation_id")

    op.execute(
        "ALTER TABLE outboundemail ALTER COLUMN attachment_ids TYPE integer[] USING "
        "CASE WHEN btrim(attachment_ids) = '' THEN NULL ELSE string_to_array(replace(attachment_ids, ' ', ''), ',')::integer[] END"
    )
    for table, column, default in JSON_COLUMNS:
        if default:
            op.execute(f'ALTER TABLE "{table}" ALTER COLUMN {column} DROP DEFAULT')
        op.execute(f'ALTER TABLE "{table}" ALTER COLUMN {column} TYPE jsonb USING {column}::jsonb')
        if default:
            op.execute(f'ALTER TABLE "{table}" ALTER COLUMN {column} SET DEFAULT {default}::jsonb')

    for table, column, default in BOOLEAN_DEFAULTS:
        op.execute(f'ALTER TABLE "{table}" ALTER COLUMN {column} SET DEFAULT {default}')

    for table, column in LOWER_CASE:
        op.execute(f'UPDATE "{table}" SET {column} = lower({column}) WHERE {column} <> lower({column})')
    for name, table, sql in CHECKS:
        op.create_check_constraint(name, table, sql)


def downgrade() -> None:
    for name, table, sql in CHECKS:
        op.drop_constraint(name, table, type_="check")

    for table, column, default in BOOLEAN_DEFAULTS:
        op.execute(f'ALTER TABLE "{table}" ALTER COLUMN {column} DROP DEFAULT')

    for table, column, default in JSON_COLUMNS:
        if default:
            op.execute(f'ALTER TABLE "{table}" ALTER COLUMN {column} DROP DEFAULT')
        op.execute(f'ALTER TABLE "{table}" ALTER COLUMN {column} TYPE json USING {column}::json')
        if default:
            op.execute(f'ALTER TABLE "{table}" ALTER COLUMN {column} SET DEFAULT {default}::json')
    op.execute(
        "ALTER TABLE outboundemail ALTER COLUMN attachment_ids TYPE varchar USING array_to_string(attachment_ids, ',')"
    )

    op.add_column("ticket", sa.Column("graph_conversation_id", sa.String(), nullable=True))
    op.create_index("ix_ticket_graph_conversation_id", "ticket", ["graph_conversation_id"])

    for name in (
        "ix_message_body_trgm", "ix_message_body_fts", "ix_ticket_requester_email_trgm", "ix_ticket_subject_trgm",
        "ix_ticket_subject_fts", "ix_ticket_requester_email_lower",
    ):
        op.drop_index(name, table_name="message" if name.startswith("ix_message") else "ticket")
    for name, table, columns in PLAIN_INDEXES:
        op.drop_index(name, table_name=table)
    for name, table, columns in REDUNDANT:
        op.create_index(name, table, columns)
    # pg_trgm is left installed: dropping an extension is a server-level choice, and nothing else is harmed by it.
