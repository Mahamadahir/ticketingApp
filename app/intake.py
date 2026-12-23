"""The rules every way in shares when a person's words become a ticket or a reply: email (app/inbound.py) and Teams
(app/teams_intake.py). Each channel decides who the person is and which ticket the words belong to; what is the same
for both is here, so the two cannot drift:

- cleaning what a person wrote (control characters out, one-line subject, body cut to the same length);
- the never-follow list: words from a listed address (a list, the mailbox's alias, a no-reply) are ignored whole, with an
  audit entry that stops at the per-sender hourly limit;
- recording the first message of a ticket and a reply on one (`record_first_message`, `record_reply`), a reply going
  through `apply_requester_reply` so the status effect, the thanks rules and the reopen rule are the portal's;
- keeping files: `store_files` is the one place a file is checked against app/attachments.py, and a file that is
  refused, too large or beyond the limit leaves an event on the ticket, never an error.

Nothing here commits; the caller does.
"""

import logging
import re
import unicodedata
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Optional

from sqlmodel import Session, func, select

from app.attachments import AttachmentRejected, store_attachment
from app.audit import log_action
from app.forms import MAX_MESSAGE_LENGTH
from app.messages import record_inbound
from app.models import TICKET_TYPE_PREFIXES, AuditLog, Message, PendingAttachment, Ticket
from app.never_follow import listed_entry
from app.raising import MAX_SUBJECT_LENGTH
from app.reply_channel import is_the_requester, note_requester_wrote
from app.settings_store import INBOUND_MAX_PER_SENDER_HOUR, count_setting
from app.splitting import apply_requester_reply
from app.storage import Storage, get_storage
from app.ticket_service import record_event

NO_SUBJECT = "(no subject)"
NO_TEXT = "(no message text)"
CUT = "\n\n[cut short]"
MAX_AUDIT_DETAIL = 500  # of an audit entry about ignored words
log = logging.getLogger("app.intake")

EVENT_ATTACHMENT_SKIPPED = "attachment_skipped"


def clean_text(value) -> str:
    """Text safe to store: Postgres refuses a NUL, and other control characters are only noise."""
    if not isinstance(value, str):
        return ""
    # Only control characters (NUL included) and lone surrogates go; spaces such as U+00A0 and joiners stay.
    return "".join(c for c in value if c in "\n\t\r" or unicodedata.category(c) not in ("Cc", "Cs"))


def clean_subject(subject: str) -> str:
    subject = " ".join(subject.split())
    return subject[:MAX_SUBJECT_LENGTH] if subject else NO_SUBJECT


_REPLY_PREFIX = re.compile(r"\s*(?:re|fwd?)\s*:", re.IGNORECASE)
_OWN_REFERENCE = re.compile(
    r"\s*\[(?:" + "|".join(re.escape(p) for p in sorted(TICKET_TYPE_PREFIXES.values())) + r")-[1-9][0-9]{0,8}\]",
    re.IGNORECASE,
)


def ticket_subject(subject: str) -> str:
    """The subject of a ticket an email opens: clean_subject without the leading RE:/FW:/Fwd: prefixes (any case,
    repeated or mixed) and one of our own bracketed references among them ("RE: [INC-8] Printer jam"), so the
    ticket's emails never read "[INC-9] [INC-8] ...". Anything else stays, in the middle too. Only for the subject
    a new ticket is given; matching reads the mail's own subject."""
    rest = " ".join(subject.split())
    reference_removed = False
    while True:
        match = _REPLY_PREFIX.match(rest)
        if match is None and not reference_removed:
            match = _OWN_REFERENCE.match(rest)
            reference_removed = match is not None
        if match is None:
            break
        rest = rest[match.end():]
    return clean_subject(rest)


def clean_body(body: str) -> str:
    body = body.strip()
    if not body:
        return NO_TEXT
    return body if len(body) <= MAX_MESSAGE_LENGTH else body[: MAX_MESSAGE_LENGTH - len(CUT)].rstrip() + CUT


def ignored_as_never_follow(session: Session, address: str, what: str, now: datetime) -> bool:
    """True when the address is on the never-follow list: nothing is made from words it sent. The audit log keeps who
    and what, so an admin can see what was dropped; the entries stop at the per-sender hourly limit so a listed address
    caught in a loop cannot fill the audit log."""
    listed = listed_entry(session, address)
    if listed is None:
        return False
    logged = session.exec(
        select(func.count()).select_from(AuditLog).where(
            AuditLog.entity_type == "never_follow", AuditLog.entity_id == listed.id, AuditLog.action == "mail_ignored",
            AuditLog.created_at >= now - timedelta(hours=1),
        )
    ).one()
    if logged < count_setting(session, INBOUND_MAX_PER_SENDER_HOUR):
        log_action(session, address, "never_follow", listed.id, "mail_ignored", f"{address}: {what}"[:MAX_AUDIT_DETAIL])
    return True


def record_first_message(
    session: Session, ticket: Ticket, *, sender: str, body: str, author_id: Optional[int], action: str, channel: str,
    graph_message_id: Optional[str] = None,
) -> Message:
    """The words a ticket was opened with: a public message from the requester, which tells nobody, and the audit entry.
    `channel` is the one they wrote in (email or teams)."""
    message = record_inbound(session, ticket, sender=sender, body=body, author_user_id=author_id, channel=channel)
    message.graph_message_id = graph_message_id
    session.flush()
    log_action(session, sender, "ticket", ticket.id, action)
    return message


def record_reply(
    session: Session, ticket: Ticket, *, sender: str, body: str, author_id: Optional[int], text: str,
    has_attachment: bool, action: str, how: str, channel: str, graph_message_id: Optional[str] = None,
) -> Message:
    """A reply on an open or resolved ticket from someone who may write on it. Records it (the assignee is told), applies
    its effect on the status (`apply_requester_reply`: Awaiting user goes back to In progress; a Resolved ticket reopens
    unless the reply is a thank-you; `text` is the new words only) and writes the audit entries. The caller then keeps
    the files and updates the followers. `channel` (email or teams) is remembered as the one the requester last wrote in
    when the sender is the requester (app/reply_channel.py): agent replies follow it."""
    message = record_inbound(session, ticket, sender=sender, body=body, author_user_id=author_id, reply_by=sender, channel=channel)
    note_requester_wrote(session, ticket, sender, channel)
    message.graph_message_id = graph_message_id
    session.flush()
    from app.reopening import reply_not_reopened_count, tell_reply_did_not_reopen  # here: app.reopening builds on this module's callers

    not_reopened = reply_not_reopened_count(session, ticket)
    moved = apply_requester_reply(session, ticket, sender, text=text, has_attachment=has_attachment)
    if channel == "email" and is_the_requester(session, ticket, sender):
        tell_reply_did_not_reopen(session, ticket, not_reopened)  # a finished mailbox request: once, "make a new request" (#363)
    log_action(session, sender, "ticket", ticket.id, action, how)
    if moved:
        log_action(session, sender, "ticket", ticket.id, "status_changed", f"{moved[0]} -> {moved[1]}")
    return message


@dataclass
class IncomingAttachment:
    filename: str
    data: Optional[bytes] = None  # None when skipped
    inline: bool = False
    skipped: Optional[str] = None  # why it was not fetched


def store_files(
    session: Session, storage: Optional[Storage], ticket: Ticket, message: Message, files: list[IncomingAttachment],
    strict: bool = False,
) -> list[str]:
    """Keeps the files that came with a message, each through `store_attachment`. A file that was skipped when it was
    fetched, or is refused now, leaves an `attachment_skipped` event naming it and why. Returns "name (why)" for each
    one not kept, so a channel that can answer straight away can say so. Whatever goes wrong storing a file (not only a
    refusal) loses that file alone, never the message, the ticket or the other files. A storage error queues the file as a
    `PendingAttachment` for the worker's `pending-files` job (app/pending_files.py), so it is not named as not kept; only if
    queuing fails too is it recorded as could not be stored. With `strict` a storage error is raised instead, for a caller that
    retries the files on its own."""
    storage = storage or (get_storage() if any(item.data is not None for item in files) else None)
    not_kept: list[str] = []
    for item in files:
        reason = item.skipped
        if reason is None and item.data is not None:
            try:
                with session.begin_nested():  # a failed save must not poison the transaction the message is in
                    store_attachment(
                        session, storage, ticket=ticket, filename=item.filename, data=item.data,
                        message=message, inline=item.inline,
                    )
            except AttachmentRejected as error:
                reason = str(error)
            except Exception as error:  # storage refused or was down (#551): the message and the other files are kept
                if strict:
                    raise  # the caller has its own retry (app/attachment_retries.py) and wants to see the failure
                log.warning("A file could not be stored (%s)", type(error).__name__, exc_info=True)
                try:
                    with session.begin_nested():  # kept for the worker's `pending-files` job, which retries it and gives up in its own time
                        session.flush()
                        session.add(
                            PendingAttachment(ticket_id=ticket.id, message_id=message.id, filename=item.filename, is_inline=item.inline, data=item.data)
                        )
                    continue
                except Exception as queue_error:
                    log.warning("A file could not be queued either (%s)", type(queue_error).__name__)
                    reason = "could not be stored"
        if reason is not None:
            record_event(session, ticket, EVENT_ATTACHMENT_SKIPPED, None, to_value=item.filename[:200], detail=reason)
            not_kept.append(f"{item.filename} ({reason})")
    return not_kept
