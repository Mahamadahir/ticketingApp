"""Inbound mail (phase 3B): turning a mail in the shared mailbox into a ticket or a reply.

Three layers, so each is tested on its own:
- `process_notifications` is the worker job. It takes the rows the webhook stored (`GraphNotification`),
  calls `process_message` for each, and backs off and gives up on the ones Graph will not give us.
- `process_message(session, graph_message_id)` is the seam. It fetches one message and its files from
  Graph and hands them on. The delta catch-up job (3C) calls it too, for every message it finds that a
  notification may have missed, so it must be, and is, safe to call twice for the same message.
- `ingest_mail` is the decision, and knows nothing of Graph: skip it if it is a duplicate, our own mail
  or an automatic reply; add it to the ticket it belongs to; or open a new one. The dev helper
  (`/webhooks/dev/simulate-inbound`) calls this same function.

Rules that live here and nowhere else:
- A mail is handled once. `InboundMail` has a unique Graph id and a unique Message-ID header, claimed
  before anything else is done, in the same transaction as the ticket, so concurrent callers (the
  notification job and the catch-up) cannot both make a ticket and a failed run leaves no half-done mail.
- Our own mail and automatic replies (Auto-Submitted, X-Auto-Response-Suppress, bulk and list mail,
  bounces) never become tickets or replies. This is the loop guard on the inbound side; the outbound
  side (the per-ticket cap, never mailing the mailbox itself) is in app/mail.py. A sender who produces
  more than inbound_max_per_sender_hour (an admin setting) tickets and replies in an hour is set aside as a probable loop.
- Which ticket a mail belongs to: the Graph conversation of an earlier mail, then the Message-ID the
  mail replies to, then the [INC-1042] reference in the subject. The requester and followers may always
  add to a ticket. Someone else may only when the match is a STRONG one (the Graph conversation or the
  Message-ID answered, which prove the mail is part of the real thread, for example a colleague copied
  midway who replies-all): the mail is then added to the ticket under their address and they become a
  follower (an event says so). A match on the subject reference alone is not proof, since the reference
  is printed on every email and anyone who saw one could otherwise write on that ticket and become a
  follower: that sender's mail opens a ticket of its own (with an event saying why). If the ticket
  already has its full number of external followers, the stranger is not added and gets a ticket too.
- A reply is recorded through `record_inbound`, so what the requester may see stays in app/messages.py,
  and its status effect is the portal's (`apply_requester_reply`). A reply on a Resolved
  ticket reopens it (apply_requester_reply). A reply on a Closed ticket opens a new ticket linked to it
  (app/reopening.py), and later mail in that thread follows the link to the newest ticket. Who can see the ticket is app/visibility.py's
  business, not this module's: it never decides access.
- Mail from the MSP address (the admin setting) is the MSP's own business (app/msp.py) and is checked BEFORE the automatic-mail
  filter (its relay adds List-Unsubscribe). It is believed by Microsoft's `compauth` verdict only (`msp_trust`): fail is set aside
  and audited, pass is trusted, anything else is recorded but never forwarded automatically. It is added only to a ticket that was
  sent to the MSP, found by the MSP's own ticket number (learned from its acknowledgement), then by our reference, the exact
  title of what we sent, or the usual thread matching. It is recorded with `uniqueBody` only, never makes a ticket and never makes
  the MSP a requester or a follower, and changes no status. Mail that matches nothing is kept for an agent (the unmatched list).
- The people copied on the mail that opens a ticket become its followers (app/followers.py). A reply
  is passed on to the followers who were not on its To or Cc (app/follower_updates.py).
- Files go through `store_attachment` (app/attachments.py), the only place a file is checked. A file
  that is refused, too large or beyond the limit leaves an event on the ticket, never an error.
- Reading a mail's files can fail (#348). The first failure retries the whole notification, as any failure does; after the second the
  mail is taken without its files (an agent-only event says so) and the files are retried on their own, on the same backoff, up to
  MAX_ATTEMPTS tries in all counted from the first failure (`AttachmentRetry`, app/attachment_retries.py). A failure of the message
  fetch is not an attachment failure: it retries the whole mail as before.
"""

import logging
import re
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Callable, Optional, Protocol

from sqlalchemy import or_
from sqlalchemy.exc import IntegrityError
from sqlmodel import Session, func, select

from app.attachments import clean_filename
from app.audit import log_action
from app.config import settings
from app.settings_store import (
    ACCEPTED_DOMAINS, FORWARD_JOIN_EMAIL_ENABLED, INBOUND_MAX_ATTACHMENTS, INBOUND_MAX_CC, INBOUND_MAX_PER_SENDER_HOUR, count_setting, get_flag,
    get_setting,
)
from app.follower_updates import queue_follower_updates
from app.reopening import EVENT_FOLLOWED_BY, EVENT_FOLLOWS, latest_follow_on, open_follow_on_ticket
from app.followers import (
    InvalidEmail,
    NeverFollowListed,
    TooManyFollowers,
    add_follower,
    bare_address,
    is_follower,
    normalise_email,
)
from app.graph_client import graph_client
from app.mail import describe_failure
from app.reply_channel import EMAIL
from app.intake import (
    IncomingAttachment, clean_body, clean_subject, clean_text, ignored_as_never_follow,
    record_first_message, record_reply, store_files, ticket_subject,
)
from app.never_follow import is_listed
from app.logged_resolved import apply as apply_logged_resolved
from app.forwards import EVENT_MAIL_FORWARDED, ForwardDecision, decide as decide_forward
from app.identity import addresses_of, person_for_address
from app.models import (
    FINISHED_STATUSES,
    AttachmentRetry,
    TICKET_TYPE_PREFIXES,
    GraphNotification,
    InboundMail,
    Message,
    RelatedTicket,
    Ticket,
    TicketSource,
    TicketStatus,
)
from app.messages import record_system_note
from app.msp import (
    forward_if_out_of_hours,
    is_msp_sender,
    park_unmatched,
    parse_subject as parse_msp_subject,
    receive_acknowledgement as receive_msp_acknowledgement,
    receive_mail as receive_msp_mail,
    sent_to_msp,
    ticket_by_msp_number,
    ticket_of_acknowledgement,
)
from app.outbox import is_on, queue_acknowledgement, queue_forward_already_logged
from app.storage import Storage
from app.subscriptions import parse_graph_time
from app.teams import MAX_ATTEMPTS, MAX_BACKOFF_MINUTES, queue_new_ticket
from app.merging import follow as follow_merged
from app.ticket_service import create_ticket, get_by_number, record_event
from app.time_zones import note_requester

log = logging.getLogger("app.inbound")

# What came of a mail.
TICKET_CREATED = "ticket_created"
REPLY_ADDED = "reply_added"
FORWARD_JOINED = "forward_joined"  # an empty forward of an email that is already an open ticket: the forwarder follows it (#380)
DUPLICATE = "duplicate"  # already handled: nothing was done this time
GONE = "gone"  # Graph no longer has the message
IGNORED_AUTOMATIC = "ignored_automatic"
IGNORED_OWN = "ignored_own"
IGNORED_NO_SENDER = "ignored_no_sender"
IGNORED_FLOOD = "ignored_flood"
IGNORED_DRAFT = "ignored_draft"
IGNORED_NEVER_FOLLOW = "ignored_never_follow"  # sent from an address on the never-follow list
IGNORED_MSP = "ignored_msp"  # from the MSP address but not added to a ticket: failed the sender check (audited), or matched none (kept in the unmatched list)
HANDLED = (TICKET_CREATED, REPLY_ADDED, FORWARD_JOINED)
PROCESSING = "processing"  # the outcome of the claim row while the mail is being handled (the same transaction settles it)
IGNORED_PREFIX = "ignored_"  # every IGNORED_* outcome starts with it
# What `InboundMail.outcome` may hold (its CHECK constraint, app/models.py): these, or any word starting with IGNORED_PREFIX.
# DUPLICATE and GONE are never stored: nothing is recorded for them.
OUTCOMES = (PROCESSING,) + HANDLED

MSP_AUDIT_ACTION = "msp_mail_ignored"
EVENT_REFERENCE_NOT_USED = "mail_reference_not_used"
EVENT_FOLLOWER_FROM_MAIL = "follower_added_from_mail"
EVENT_FORWARD_JOINED = "mail_forward_joined"  # agents only: "Also forwarded by {name}"
STRONG_MATCHES = ("conversation", "in-reply-to")  # the thread itself, not just a reference in the subject

BATCH = 25
MAX_STORED_RECIPIENTS = 100  # of each of To and Cc kept on the record of a mail
MAX_AUDIT_DETAIL = 500  # of an audit entry about an ignored mail
MAX_ID = 998  # a Message-ID header is at most a line long

# Headers whose presence marks a machine-made mail. A value of "no" for Auto-Submitted means a person.
_AUTO_SUPPRESS_TOKENS = {"all", "oof", "autoreply"}
_AUTO_PRECEDENCE = {"bulk", "junk", "list", "auto_reply", "auto-reply"}
_AUTOMATIC_HEADERS = ("x-autoreply", "x-autorespond", "list-id", "list-unsubscribe")
_AUTOMATIC_SENDERS = ("mailer-daemon", "postmaster")

_REFERENCE = re.compile(
    r"\[(?:" + "|".join(sorted(TICKET_TYPE_PREFIXES.values())) + r")-([1-9][0-9]{0,8})\]", re.IGNORECASE
)


@dataclass
class IncomingMail:
    """A mail as the intake sees it, whatever it came through: Graph, or the dev helper."""

    graph_message_id: str
    sender: str  # the From address, lower case, "" if there is none
    subject: str = ""
    # The new text only (Graph uniqueBody, or body when that is blank): a reply, MSP mail, the thanks rules and the split
    # check read this one.
    body: str = ""
    # The whole message (Graph body) with the earlier chain under it: the email that opens a ticket keeps it. "" means body.
    full_body: str = ""
    # Graph's uniqueBody as it came, blank or not; MSP mail reads it. None when built by hand: then body.
    msp_body: Optional[str] = None
    internet_message_id: Optional[str] = None  # normalised, see _message_id
    conversation_id: Optional[str] = None
    cc: list[str] = field(default_factory=list)
    to: list[str] = field(default_factory=list)  # with cc: who the mail was sent to, so who already has it
    headers: dict[str, str] = field(default_factory=dict)  # names lower case; of a repeated name, the first
    # Every header literally named Authentication-Results, in Graph's order (headers keeps only the first of a name, which
    # may not be the receiving server's own). Empty when built by hand: `headers` is then read instead.
    auth_results: list[str] = field(default_factory=list)
    # Every X-MS-Exchange-Organization-AuthAs header, in Graph's order (#356); read only by authenticated_as_internal.
    auth_as: list[str] = field(default_factory=list)
    in_reply_to: list[str] = field(default_factory=list)  # normalised Message-IDs, nearest first
    is_draft: bool = False
    has_attachments: bool = False
    received_at: Optional[datetime] = None  # when it reached the mailbox (Graph receivedDateTime), UTC


@dataclass
class Handled:
    outcome: str
    ticket: Optional[Ticket] = None
    message: Optional[Message] = None
    files_unread: bool = False  # the mail was taken without its files, which are still to be read (#348)


class MailSource(Protocol):
    """What the intake needs from Graph (app/graph_client.py is the real one; tests pass a fake)."""

    def get_message(self, message_id: str) -> Optional[dict]: ...
    def get_attachments(self, message_id: str) -> list[dict]: ...
    def get_attachment_bytes(self, message_id: str, attachment_id: str) -> Optional[bytes]: ...


# ---- Reading a Graph message -------------------------------------------------------------------


_text = clean_text  # shared with Teams intake (app/intake.py)


def _message_id(value) -> Optional[str]:
    """A Message-ID as stored and compared: no angle brackets or spaces, lower case."""
    if not isinstance(value, str):
        return None
    cleaned = _text(value).strip().strip("<>").strip().lower()[:MAX_ID]
    return cleaned or None


def _address(entry) -> str:
    address = entry.get("emailAddress", {}).get("address") if isinstance(entry, dict) else None
    return bare_address(address) if isinstance(address, str) else ""  # never a display name, whatever Graph sent


def parse_graph_message(raw: dict) -> IncomingMail:
    """A Graph message (the fields `GraphClient.get_message` selects) as an IncomingMail. Anything
    missing or oddly shaped becomes empty rather than an error: a mail we cannot read is ignored, it
    does not stop the ones behind it."""
    def content_of(key: str) -> str:
        part = raw.get(key)
        return _text(part.get("content") if isinstance(part, dict) else None)

    # uniqueBody is only what is new in the conversation: Graph leaves out forwarded and quoted text, so an empty forward
    # comes back blank. A blank one falls back to the whole body, never "(no message text)" (#347).
    whole = content_of("body")
    content = content_of("uniqueBody")
    if not content.strip():
        content = whole
    headers: dict[str, str] = {}
    auth_results: list[str] = []
    auth_as: list[str] = []
    for header in raw.get("internetMessageHeaders") or []:
        if isinstance(header, dict) and isinstance(header.get("name"), str):
            if header["name"].strip().lower() == "authentication-results":
                auth_results.append(_text(header.get("value")).strip())
            elif header["name"].strip().lower() == "x-ms-exchange-organization-authas":
                auth_as.append(_text(header.get("value")).strip())
            # The first of a repeated header is the nearest one to us.
            headers.setdefault(header["name"].strip().lower(), _text(header.get("value")).strip())
    references = re.findall(r"<[^<>\s]+>", headers.get("in-reply-to", ""))
    references = references or ([headers["in-reply-to"]] if headers.get("in-reply-to") else [])
    references += re.findall(r"<[^<>\s]+>", headers.get("references", ""))[::-1]  # nearest first
    sender = _address(raw.get("from")) or _address(raw.get("sender"))
    return IncomingMail(
        graph_message_id=str(raw.get("id") or ""),
        sender=sender,
        subject=_text(raw.get("subject")),
        body=content,
        full_body=whole or content,
        msp_body=content_of("uniqueBody") if isinstance(raw.get("uniqueBody"), dict) else None,
        internet_message_id=_message_id(raw.get("internetMessageId")),
        conversation_id=_text(raw.get("conversationId")) or None,
        cc=[a for a in (_address(e) for e in raw.get("ccRecipients") or []) if a],
        to=[a for a in (_address(e) for e in raw.get("toRecipients") or []) if a],
        headers=headers,
        auth_results=auth_results,
        auth_as=auth_as,
        in_reply_to=[m for m in (_message_id(r) for r in references) if m],
        is_draft=bool(raw.get("isDraft")),
        has_attachments=bool(raw.get("hasAttachments")),
        received_at=parse_graph_time(raw.get("receivedDateTime")),
    )


ATTACHMENT_FAILURES_BEFORE_SKIPPING = 2
EVENT_ATTACHMENTS_PENDING = "attachments_pending"
EVENT_ATTACHMENTS_ADDED = "attachments_added"
EVENT_ATTACHMENTS_FAILED = "attachments_failed"
PENDING_TEXT = "This email's attachments couldn't be read yet. Still trying."
ADDED_TEXT = "Attachments added after a retry"
FAILED_TEXT = "This email's attachments could not be read"


class AttachmentsUnreadable(Exception):
    """Listing or reading a mail's files failed (#348). `reason` is `describe_failure` of the cause: a class name or HTTP status."""

    def __init__(self, reason: str):
        super().__init__(reason)
        self.reason = reason


def load_attachments(session: Session, client: MailSource, graph_message_id: str) -> list[IncomingAttachment]:
    """The files on a message, fetched within the limits (settings, TBC): how many, and how large each
    is. One over a limit is listed as skipped, with why, and never downloaded. app/attachments.py then
    decides what may be stored."""
    limit_mb = settings.attachment_max_bytes // (1024 * 1024)
    max_files = count_setting(session, INBOUND_MAX_ATTACHMENTS)
    found: list[IncomingAttachment] = []
    # Real files first, so pictures embedded in the body (logos, pasted shots) cannot use up the limit before a real file is reached.
    try:
        listed = client.get_attachments(graph_message_id)
    except Exception as error:
        raise AttachmentsUnreadable(describe_failure(error)) from error
    items = sorted(listed, key=lambda a: bool(a.get("isInline")) if isinstance(a, dict) else False)
    for index, item in enumerate(items):
        if not isinstance(item, dict):
            continue
        name = clean_filename(_text(item.get("name")))
        inline = bool(item.get("isInline"))
        if index >= max_files:
            found.append(IncomingAttachment(name, skipped=f"more than {max_files} files on one email", inline=inline))
        elif item.get("@odata.type") != "#microsoft.graph.fileAttachment":
            found.append(IncomingAttachment(name, skipped="not a file (an attached email or a link)", inline=inline))
        elif not isinstance(item.get("size"), int) or item["size"] > settings.attachment_max_bytes:
            found.append(IncomingAttachment(name, skipped=f"larger than the {limit_mb} MB limit", inline=inline))
        else:
            try:
                data = client.get_attachment_bytes(graph_message_id, str(item.get("id")))
            except Exception as error:
                raise AttachmentsUnreadable(describe_failure(error)) from error
            if data is None:
                found.append(IncomingAttachment(name, skipped="no longer available", inline=inline))
            elif len(data) > settings.attachment_max_bytes:
                found.append(IncomingAttachment(name, skipped=f"larger than the {limit_mb} MB limit", inline=inline))
            else:
                found.append(IncomingAttachment(name, data=data, inline=inline))
    return found


# ---- Deciding ----------------------------------------------------------------------------------


def automatic_reason(mail: IncomingMail) -> Optional[str]:
    """Why this mail is not from a person, or None. The inbound loop guard: an automatic reply, a
    bounce, a mailing list, our own mail. Nothing here becomes a ticket or wakes one."""
    own = settings.graph_shared_mailbox.strip().lower()
    if own and mail.sender == own:
        return IGNORED_OWN
    if mail.is_draft:
        return IGNORED_DRAFT
    headers = mail.headers
    auto_submitted = headers.get("auto-submitted", "").strip().lower()
    if auto_submitted and auto_submitted != "no":
        return IGNORED_AUTOMATIC
    suppress = {t.strip().lower() for t in headers.get("x-auto-response-suppress", "").split(",")}
    if suppress & _AUTO_SUPPRESS_TOKENS:
        return IGNORED_AUTOMATIC
    if headers.get("precedence", "").strip().lower() in _AUTO_PRECEDENCE:
        return IGNORED_AUTOMATIC
    if any(name in headers for name in _AUTOMATIC_HEADERS):
        return IGNORED_AUTOMATIC
    if headers.get("return-path", "").strip() == "<>" or "multipart/report" in headers.get("content-type", "").lower():
        return IGNORED_AUTOMATIC  # a bounce or delivery report
    if mail.sender.partition("@")[0] in _AUTOMATIC_SENDERS:
        return IGNORED_AUTOMATIC
    return None


def msp_auto_reply(mail: IncomingMail) -> Optional[str]:
    """The only automatic-mail test mail from the MSP address still gets (its relay adds List-Unsubscribe, List-Id and bulk
    Precedence to everything, so `automatic_reason` is skipped for it): a reply-type auto-response, such as an out-of-office,
    which would otherwise be recorded and could be forwarded to the requester out of hours. Auto-Submitted: auto-generated is
    not one (the MSP's own acknowledgements must be accepted). X-Auto-Response-Suppress is not read for MSP mail: it is a
    request about replying to the mail, set by their relay on everything. Bounces are dropped for everyone, so
    the Return-Path and multipart/report tests of `automatic_reason` are repeated here."""
    headers = mail.headers
    if headers.get("auto-submitted", "").split(";", 1)[0].strip().lower() == "auto-replied":  # RFC 3834 allows parameters after a ;
        return IGNORED_AUTOMATIC
    if "x-autoreply" in headers or "x-autorespond" in headers:
        return IGNORED_AUTOMATIC
    if headers.get("return-path", "").strip() == "<>" or "multipart/report" in headers.get("content-type", "").lower():
        return IGNORED_AUTOMATIC  # a bounce or delivery report, dropped for everyone
    return None


TRUST_PASS = "pass"  # Microsoft's compauth verdict: the From address is believed
TRUST_FAIL = "fail"  # compauth=fail: forged, set aside
TRUST_UNVERIFIED = "unverified"  # softpass, none, or no verdict at all: recorded, but never forwarded automatically

_COMPAUTH = re.compile(r"\bcompauth\s*=\s*([a-z0-9]+)", re.IGNORECASE)
_RECEIVER = "mx.microsoft.com"  # the authserv-id of Exchange Online's own verdict


def msp_trust(mail: IncomingMail) -> str:
    """How far a mail that says it is from the MSP is believed, by Microsoft's combined verdict (`compauth`) only. SPF, DKIM
    and DMARC are not read: mail through Mimecast always shows dkim=fail because it rewrites the body, and compauth already
    folds in the verdicts that count. Only the header literally named Authentication-Results counts, and only one whose
    authserv-id starts mx.microsoft.com (Exchange's own; an upstream verdict is renamed Authentication-Results-Original and the
    ARC-* headers have other names, none are read). If several appear, the first in Graph's order is the one: a forger's
    own header further down never counts."""
    values = mail.auth_results or ([mail.headers["authentication-results"]] if mail.headers.get("authentication-results") else [])
    for value in values:
        words = value.split(";", 1)[0].split()
        if not words or not words[0].lower().startswith(_RECEIVER):
            continue
        found = _COMPAUTH.search(value)
        verdict = found.group(1).lower() if found else ""
        return TRUST_PASS if verdict == "pass" else TRUST_FAIL if verdict == "fail" else TRUST_UNVERIFIED
    return TRUST_UNVERIFIED


def authenticated_as_internal(session: Session, mail: IncomingMail) -> bool:
    """Whether our Exchange authenticated this mail as coming from inside the organisation (#356), so an internal forwarder's
    rules (app/forwards.py) may apply. The From address alone proves nothing: outside mail can claim any.

    Primary signal: the organisation header `X-MS-Exchange-Organization-AuthAs`, which Exchange sets to `Internal` when the
    sender authenticated to the tenant (other values: Anonymous, External, Partner). Exchange's header firewall removes it from
    mail arriving from untrusted sources, and only the first copy (nearest to us, as `msp_trust` reads Authentication-Results)
    is believed, so a copy further down never counts. When the header is present its value decides: a present non-Internal
    value is never rescued by the fallback.

    Fallback, only when the header is absent altogether (it is not guaranteed to reach Graph; an Azure-only check): Exchange's
    own `Authentication-Results` verdict (`msp_trust`: compauth=pass from mx.microsoft.com) together with the sender's domain
    being an accepted domain (setting `accepted_domains`; blank means the shared mailbox's domain)."""
    if mail.auth_as or mail.headers.get("x-ms-exchange-organization-authas"):
        first = mail.auth_as[0] if mail.auth_as else mail.headers["x-ms-exchange-organization-authas"]
        return first.strip().lower() == "internal"
    if msp_trust(mail) != TRUST_PASS:
        return False
    domain = mail.sender.rpartition("@")[2].strip().lower()
    listed = get_setting(session, ACCEPTED_DOMAINS)
    accepted = {d for d in re.split(r"[,;\s]+", listed.lower()) if d} or {settings.graph_shared_mailbox.rpartition("@")[2].strip().lower()}
    return bool(domain) and domain in accepted


def _ticket_of_conversation(session: Session, conversation_id: Optional[str]) -> Optional[Ticket]:
    if not conversation_id:
        return None
    ticket_id = session.exec(
        select(InboundMail.ticket_id)
        .where(InboundMail.conversation_id == conversation_id, InboundMail.ticket_id.is_not(None))
        .order_by(InboundMail.id)  # the first mail of the thread: a later stranger's mail must not take it over
        .limit(1)
    ).first()
    return session.get(Ticket, ticket_id) if ticket_id else None


def _ticket_of_message_ids(session: Session, message_ids: list[str]) -> Optional[Ticket]:
    for message_id in message_ids[:10]:
        ticket_id = session.exec(
            select(InboundMail.ticket_id).where(
                InboundMail.internet_message_id == message_id, InboundMail.ticket_id.is_not(None)
            )
        ).first()
        if ticket_id:
            return session.get(Ticket, ticket_id)
    return None


def referenced_ticket(session: Session, subject: str) -> Optional[Ticket]:
    """The ticket named by the first [INC-1042]-style reference in a subject. Only the bracketed form
    counts (it is what app/messages.py mail_subject writes), and only the number, as everywhere."""
    match = _REFERENCE.search(subject)
    return get_by_number(session, int(match.group(1))) if match else None


def find_ticket_for(session: Session, mail: IncomingMail) -> tuple[Optional[Ticket], Optional[str]]:
    """The ticket this mail looks like part of, and how it was found. Not yet a decision: whether the
    sender may add to it is checked by the caller."""
    ticket = _ticket_of_conversation(session, mail.conversation_id)
    if ticket is not None:
        return ticket, "conversation"
    ticket = _ticket_of_message_ids(session, mail.in_reply_to)
    if ticket is not None:
        return ticket, "in-reply-to"
    ticket = referenced_ticket(session, mail.subject)
    if ticket is not None:
        return ticket, "reference"
    return None, None


def ticket_of_fingerprint(session: Session, fingerprint: Optional[str]) -> tuple[Optional[Ticket], Optional[Ticket]]:
    """(the open ticket, the finished ticket) a forward's fingerprint names (#380). The open one is the oldest not yet Resolved or Closed;
    the finished one is the newest that is, used only when there is no open one (the forward then opens a new ticket linked to it)."""
    if not fingerprint:
        return None, None
    found = session.exec(select(Ticket).where(Ticket.forward_fingerprint == fingerprint).order_by(Ticket.id)).all()
    open_ones = [t for t in found if t.status not in FINISHED_STATUSES]
    if open_ones:
        return open_ones[0], None
    return None, (found[-1] if found else None)


def _join_forward(session: Session, ticket: Ticket, forwarder: str) -> None:
    """An empty forward of the same email as `ticket` (#380): the forwarder becomes a follower (the usual refusals), an agents-only event
    says "Also forwarded by {name}", and the forwarder is told it was already logged (when the admin switch is on). Nothing is passed
    to anyone else and the status does not change."""
    if may_reply(session, ticket, forwarder):
        return  # the requester or a follower forwarding it again: nothing new to record, and no second "already logged"
    account = person_for_address(session, forwarder)
    name = (account.display_name if account is not None and account.display_name else None) or forwarder
    detail = f"Also forwarded by {name}"
    try:
        add_follower(session, ticket, forwarder, forwarder)
    except (InvalidEmail, NeverFollowListed, TooManyFollowers):
        detail += f" ({forwarder} could not be added as a follower)"
    record_event(session, ticket, EVENT_FORWARD_JOINED, forwarder, to_value=forwarder, detail=detail)
    if get_flag(session, FORWARD_JOIN_EMAIL_ENABLED):
        queue_forward_already_logged(session, ticket, forwarder)


def may_reply(session: Session, ticket: Ticket, sender: str) -> bool:
    """Only the requester or a follower may add to a ticket by mail. An agent copied as an internal
    follower is not one: agents answer from the ticket page."""
    # A linked address is the same person: mail from any address of the requester (or of a follower) counts.
    return any(
        address == ticket.requester_email.lower() or is_follower(session, ticket, address, include_internal=False)
        for address in addresses_of(session, sender)
    )


def _join_thread(session: Session, ticket: Ticket, sender: str) -> bool:
    """A person midway through the ticket's real thread writes to it: make them a follower so their mail
    can be recorded as a reply. False (nothing changed) for the shared mailbox, an existing follower
    (an agent copied as an internal follower answers from the ticket page) or a full follower list."""
    if sender == settings.graph_shared_mailbox.strip().lower():
        return False
    try:
        follower = add_follower(session, ticket, sender, sender)
    except (InvalidEmail, TooManyFollowers, NeverFollowListed):
        return False
    if follower is None:
        return False
    record_event(
        session, ticket, EVENT_FOLLOWER_FROM_MAIL, sender, to_value=sender,
        detail="Replied in the mail thread without being on the ticket, so now follows it",
    )
    return True


def _subject_of(mail: IncomingMail) -> str:
    return clean_subject(mail.subject)


def _new_ticket_subject(mail: IncomingMail) -> str:
    """The subject of a ticket this mail opens: without RE:/FW: or an old [INC-8] (intake.ticket_subject)."""
    return ticket_subject(mail.subject)


def opening_text(mail: IncomingMail) -> str:
    """What the email that opens a ticket keeps: the whole message with the earlier chain or the forwarded email under it
    (the thread folds it, app/quoted_text.py), not only the new lines a reply keeps (#347)."""
    return mail.full_body or mail.body


def _body_of(mail: IncomingMail, *, opening: bool = False, msp: bool = False) -> str:
    if msp and mail.msp_body is not None:
        return clean_body(mail.msp_body)  # MSP mail keeps uniqueBody only, even when blank
    return clean_body(opening_text(mail) if opening else mail.body)


def _has_real_attachment(mail: IncomingMail, files: list[IncomingAttachment]) -> bool:
    """Whether the mail carries a file someone attached. A picture embedded in the body (a signature logo)
    does not count once the attachments have been read; until then Graph's hasAttachments flag decides."""
    if files:
        return any(not item.inline for item in files)
    return mail.has_attachments  # nothing was read (automatic mail, a flood): Graph's flag stands; process_message sets it from the list once read


_store_files = store_files


def _flooding(session: Session, sender: str, now: datetime) -> bool:
    limit = count_setting(session, INBOUND_MAX_PER_SENDER_HOUR)
    count = session.exec(
        select(func.count()).select_from(InboundMail).where(
            InboundMail.sender == sender,
            InboundMail.outcome.in_(HANDLED),
            InboundMail.created_at >= now - timedelta(hours=1),
        )
    ).one()
    return count >= limit


def _claim(session: Session, mail: IncomingMail) -> Optional[InboundMail]:
    """Records that this mail is being handled, or returns None if it already was (by the same Graph id
    or the same Message-ID). The unique indexes decide, so two callers at once cannot both win: the loser
    waits for the winner's commit and then fails here."""
    row = InboundMail(
        graph_message_id=mail.graph_message_id[:MAX_ID],
        internet_message_id=mail.internet_message_id,
        conversation_id=mail.conversation_id[:MAX_ID] if mail.conversation_id else None,
        sender=mail.sender[:254] or None,
        to_addresses=", ".join(mail.to[:MAX_STORED_RECIPIENTS]) or None,
        cc_addresses=", ".join(mail.cc[:MAX_STORED_RECIPIENTS]) or None,
        outcome=PROCESSING,
        received_at=mail.received_at,
    )
    try:
        with session.begin_nested():
            session.add(row)
            session.flush()
    except IntegrityError:
        return None
    return row


def _msp_ticket_for(session: Session, mail: IncomingMail, parsed, now: Optional[datetime] = None) -> tuple[Optional[Ticket], Optional[str]]:
    """The ticket a mail from the MSP belongs to. The MSP's own number first (learned from its acknowledgement), then, for
    an acknowledgement, our reference in its title or body and the exact title against what we sent, then the usual thread,
    Message-ID and subject-reference matching. Only a ticket that was sent to the MSP counts, except by number."""
    if parsed is not None:
        ticket = ticket_by_msp_number(session, parsed.number)
        if ticket is not None:
            return ticket, "msp-number"
        if parsed.is_acknowledgement:
            ticket, how = ticket_of_acknowledgement(session, parsed.title, mail.body, referenced_ticket, now)
            if ticket is not None:
                return ticket, how
    ticket, how = find_ticket_for(session, mail)
    if ticket is not None and sent_to_msp(session, ticket):
        return ticket, how
    return None, None


def _ingest_msp_mail(session, mail, sender, attachments, storage, now, settle) -> Handled:
    """Mail from the MSP address: never a requester or a follower, never a ticket of its own. Believed only by Microsoft's
    compauth verdict (msp_trust): a fail is set aside and audited; a pass is trusted; anything else is recorded but never
    forwarded automatically. Mail that matches no ticket sent to the MSP is kept for an agent (app/msp.py park_unmatched)."""
    trust = msp_trust(mail)
    if trust == TRUST_FAIL:
        log_action(
            session, sender, "ticket", 0, MSP_AUDIT_ACTION,
            f"{_subject_of(mail)}: Microsoft's sender check (compauth) failed, so it was not believed to be from the MSP"[:MAX_AUDIT_DETAIL],
        )
        return settle(IGNORED_MSP)
    verified = trust == TRUST_PASS
    parsed = parse_msp_subject(session, mail.subject)
    ticket, how = _msp_ticket_for(session, mail, parsed, now)
    def park() -> None:
        park_unmatched(
            session, graph_message_id=mail.graph_message_id, sender=sender, subject=_subject_of(mail), body=_body_of(mail, msp=True),
            to=mail.to, cc=mail.cc, parsed=parsed, verified=verified,
        )

    if ticket is None:
        park()
        log_action(
            session, sender, "ticket", 0, MSP_AUDIT_ACTION,
            f"{_subject_of(mail)}: no ticket that was sent to the MSP, kept for an agent to link"[:MAX_AUDIT_DETAIL],
        )
        return settle(IGNORED_MSP)
    if parsed is not None and parsed.is_acknowledgement:
        message = receive_msp_acknowledgement(
            session, ticket, sender=sender, body=_body_of(mail, msp=True), number=parsed.number, learn=verified
        )
        if message is None:  # its number is already another ticket's: an agent decides
            park()
            return settle(IGNORED_MSP)
    else:
        message = receive_msp_mail(
            session, ticket, sender=sender, body=_body_of(mail, msp=True), recipients=mail.to + mail.cc, now=now, verified=verified
        )
    message.graph_message_id = mail.graph_message_id
    session.flush()
    log_action(session, sender, "ticket", ticket.id, "replied_by_email", f"from the MSP, matched by {how}")
    _store_files(session, storage, ticket, message, attachments or [])
    forward_if_out_of_hours(session, ticket, message, now)  # after the files, so they go with it; not an unverified one
    return settle(REPLY_ADDED, ticket, message)


def ingest_mail(
    session: Session,
    mail: IncomingMail,
    attachments: Optional[list[IncomingAttachment]] = None,
    storage: Optional[Storage] = None,
    now: Optional[datetime] = None,
    forward: Optional[ForwardDecision] = None,
) -> Handled:
    """Handles one mail: nothing (a duplicate, automatic or our own), a reply on a ticket, or a new
    ticket. Adds everything to the session; the caller commits, so the mail, its ticket, message,
    files and the record that it was handled stand or fall together."""
    now = now or datetime.now(timezone.utc)
    claim = _claim(session, mail)
    if claim is None:
        return Handled(DUPLICATE)

    def settle(outcome: str, ticket: Optional[Ticket] = None, message: Optional[Message] = None) -> Handled:
        claim.outcome = outcome
        claim.ticket_id = ticket.id if ticket is not None else None
        claim.message_id = message.id if message is not None else None
        session.add(claim)
        return Handled(outcome, ticket, message)

    try:
        sender = normalise_email(mail.sender)
    except InvalidEmail:
        sender = None
    # The MSP's own mail is checked before the automatic-mail filter: its ticketing system sends through a relay, so its
    # mail carries List-Unsubscribe and would be thrown away as a mailing list. It still goes through the trust check.
    from_msp = sender is not None and not mail.is_draft and is_msp_sender(session, sender)
    if from_msp:
        reason = msp_auto_reply(mail)
        if reason is not None:
            return settle(reason)
    else:
        reason = automatic_reason(mail)
        if reason is not None:
            return settle(reason)
        if sender is None:
            return settle(IGNORED_NO_SENDER)
    listed = False if from_msp else ignored_as_never_follow(session, sender, _subject_of(mail), now)
    if listed:
        # Mail from a listed address (a list, the mailbox's alias, a no-reply) is ignored whole: no ticket, nothing
        # added to a ticket (app/intake.py audits it). Every such mail still gets its InboundMail row.
        return settle(IGNORED_NEVER_FOLLOW)
    if _flooding(session, sender, now):
        log.warning("Mail from one sender set aside: too many tickets and replies in an hour (a probable loop)")
        return settle(IGNORED_FLOOD)

    if from_msp:
        return _ingest_msp_mail(session, mail, sender, attachments, storage, now, settle)

    note_requester(session, sender, now)  # whoever writes in gets their mailbox time zone read (app/time_zones.py)
    body = _body_of(mail)
    files = attachments or []
    account = person_for_address(session, sender)
    author_id = account.id if account is not None else None

    # A forward from an inside, authenticated forwarder is never a reply, whatever its conversation or Message-ID says (#380): an
    # empty one joins the open ticket for the same email, anything else is a ticket of its own.
    finished = None
    if forward is not None and forward.never_reply:
        ticket, how = None, None
        if forward.empty:
            existing, finished = ticket_of_fingerprint(session, forward.fingerprint)
            if existing is not None:
                _join_forward(session, existing, sender)
                return settle(FORWARD_JOINED, existing)
    else:
        ticket, how = find_ticket_for(session, mail)
    merged_from = None
    if ticket is not None and ticket.merged_into_id is not None:
        # A reply to a merged ticket's number or thread (#381) goes to the ticket it was merged into, tagged with the number it was
        # written on, and never reopens the merged one.
        merged_from, ticket = ticket, follow_merged(session, ticket)
    closed = None
    if ticket is not None:
        # A thread that already carried on in a ticket opened after closure goes on in that one.
        newer = latest_follow_on(session, ticket)
        if newer.id != ticket.id and may_reply(session, newer, sender):
            ticket = newer  # not when it is someone else's ticket: the sender then gets one of their own
        if ticket.status == TicketStatus.CLOSED and (may_reply(session, ticket, sender) or how in STRONG_MATCHES):
            # A reply after closure is not added to the closed ticket: it opens a new one, linked to it
            # (below). Nobody joins the closed ticket as a follower.
            closed, ticket = ticket, None
    allowed = ticket is not None and may_reply(session, ticket, sender)
    joined = False
    if ticket is not None and not allowed and how in STRONG_MATCHES:
        allowed = joined = _join_thread(session, ticket, sender)
    if ticket is not None and allowed:
        message = record_reply(
            session, ticket, sender=sender, body=body, author_id=author_id, text=mail.body,
            has_attachment=_has_real_attachment(mail, files), action="replied_by_email", how=f"matched by {how}",
            channel=EMAIL, graph_message_id=mail.graph_message_id,
        )
        if merged_from is not None:
            message.merged_from_ticket_id = merged_from.id
            session.add(message)
        _store_files(session, storage, ticket, message, files)
        # Whoever follows the ticket and was not on this mail hears of it (the sender and those on
        # the mail already have it).
        queue_follower_updates(session, ticket, message, sender, copied=mail.to + mail.cc)
        return settle(REPLY_ADDED, ticket, message)

    if closed is not None:
        new = open_follow_on_ticket(
            session, closed, subject=_new_ticket_subject(mail), sender_email=sender, source=TicketSource.EMAIL,
            actor_email=None,
        )
        forward = None  # a follow-on ticket's requester is the closed ticket's
    else:
        # `forward` was decided by process_message before the claim (it needs the directory, so Graph): it may name
        # another requester (app/forwards.py).
        new = create_ticket(
            session, subject=_new_ticket_subject(mail), requester_email=forward.requester if forward else sender, source=TicketSource.EMAIL,
            # A job logged as already resolved is not announced as new (#415); one with no category matched is, as it needs triage.
            announce=not (forward is not None and forward.logged is not None and forward.logged.category_id is not None),
        )
    if ticket is not None:
        record_event(
            session, new, EVENT_REFERENCE_NOT_USED, None, to_value=ticket.tag,
            detail="The subject or thread names that ticket, but the sender is not its requester or a follower",
        )
    if forward is not None and forward.fingerprint:
        new.forward_fingerprint = forward.fingerprint  # only forwards set it: a later empty forward of this email joins this ticket
        session.add(new)
    if finished is not None:
        # The same email was already a ticket that is now finished: this one follows on from it, as a reply after closure does.
        session.add(RelatedTicket(ticket_id=new.id, related_ticket_id=finished.id))
        record_event(session, new, EVENT_FOLLOWS, None, to_value=finished.tag, detail="The same email was forwarded after the earlier ticket was finished")
        record_event(session, finished, EVENT_FOLLOWED_BY, None, to_value=new.tag, detail="The same email was forwarded after it was finished, so a new ticket was opened")
    opening_followers: list[str] = []  # who the acknowledgement copies (#375): only those added from this mail
    logged_note = ""
    if forward is not None:
        detail = forward.detail
        for follower in forward.followers:
            try:
                if add_follower(session, new, follower, sender) is not None:
                    opening_followers.append(follower.strip().lower())
            except (InvalidEmail, NeverFollowListed, TooManyFollowers):
                detail += f" {follower} could not be added as a follower."
        if forward.logged is not None:
            logged_note = detail.strip()  # `forward.detail` is only the lines treated as empty, then what went wrong adding the follower
        elif detail:
            record_event(session, new, EVENT_MAIL_FORWARDED, sender, to_value=new.requester_email, detail=detail)
    message = record_first_message(
        session, new, sender=sender, body=_body_of(mail, opening=True), author_id=author_id, action="created_by_email",
        channel=EMAIL, graph_message_id=mail.graph_message_id,
    )
    if forward is not None and forward.block_index is not None:
        message.forward_block, message.forward_wrote = forward.block_index, forward.forwarder_wrote  # how the thread shows it (#531)
        message.forward_agent, message.forward_noted = forward.forwarder_agent, forward.forwarder_noted  # and what the requester sees (#535)
        message.forward_relayed = forward.forwarder_relayed  # also when the outer forwarder is not an agent (#558)
        session.add(message)
    if forward is not None:
        # What agents in a forwarded chain wrote above it (#523): an internal note each, naming the agent, never emailed. A system note
        # (no author): the agent never wrote it in the app, so it is not their work in the activity feed.
        for item in forward.notes:
            record_system_note(session, new, f"{item.agent_name} wrote this above the forwarded email:\n\n{item.text}")
    mailbox = settings.graph_shared_mailbox.strip().lower()
    # Everyone else on the opening mail, To first then Cc, up to one shared limit.
    skip = {sender.strip().lower(), mailbox}
    recipients = [a for a in dict.fromkeys(a.strip().lower() for a in mail.to + mail.cc) if a and a not in skip]
    for address in recipients[: count_setting(session, INBOUND_MAX_CC)]:
        try:
            if add_follower(session, new, address, sender) is not None:
                opening_followers.append(address)
        except (InvalidEmail, NeverFollowListed):
            continue
        except TooManyFollowers:
            break
    _store_files(session, storage, new, message, files)
    if forward is not None and forward.logged is not None:
        # An agent logging a finished job (#415): triaged, assigned and resolved here, with the one event saying so, and no email of any
        # kind, so no receipt either.
        record_event(
            session, new, EVENT_MAIL_FORWARDED, sender, to_value=new.requester_email,
            detail=apply_logged_resolved(session, new, forward.logged, now, logged_note),
        )
        if forward.logged.category_id is not None and new.status not in FINISHED_STATUSES:
            queue_new_ticket(session, new)  # triage or resolving was refused: it needs someone, so it is announced after all
        return settle(TICKET_CREATED, new, message)
    # A receipt to a real person only: automatic mail, bounces, our own mail, floods and mail from a
    # never-follow address (a list or shared mailbox) were all set aside above.
    if is_on() and (sender == new.requester_email or (forward is not None and forward.applied)):
        queue_acknowledgement(session, new, cc=opening_followers)
    return settle(TICKET_CREATED, new, message)


def process_message(
    session: Session, graph_message_id: str, client: Optional[MailSource] = None, storage: Optional[Storage] = None,
    now: Optional[datetime] = None, skip_files: bool = False,
) -> Handled:
    """Reads one message from the shared mailbox and handles it (see ingest_mail). The entry point the
    catch-up job (3C) uses. Safe to call twice and from two places at once. Does not commit. Raises if
    Graph fails (the caller retries); a message Graph no longer has is `GONE`. A given `now` is the one moment the whole
    mail is handled at (the flood check before the files are fetched, then ingest_mail). Without one, each reads the real
    time when it runs, as before: ingest's moment is taken after the Graph fetch and downloads, not before them.
    `skip_files` takes the mail without reading its files (#348, after two failed reads): the result says `files_unread`."""
    client = client or graph_client
    if session.exec(select(InboundMail.id).where(InboundMail.graph_message_id == graph_message_id)).first():
        return Handled(DUPLICATE)  # the cheap check: no need to fetch a mail we have
    raw = client.get_message(graph_message_id)
    if raw is None:
        return Handled(GONE)
    mail = parse_graph_message(raw)
    mail.graph_message_id = graph_message_id  # the id we asked for is the one we dedupe on
    files: list[IncomingAttachment] = []
    unread = False
    from_msp = bool(mail.sender) and not mail.is_draft and is_msp_sender(session, mail.sender)  # its List-Unsubscribe is not automatic
    # Always asked, whatever hasAttachments says: Graph leaves inline pictures out of it, so a pasted screenshot on its own
    # would be lost (#345). The guards stay: automatic mail and a flooding sender cost no Graph call.
    if (msp_auto_reply(mail) if from_msp else automatic_reason(mail)) is None and not _flooding(session, mail.sender, now or datetime.now(timezone.utc)):
        if skip_files:
            unread = True  # Graph's hasAttachments flag stands: the files could not be listed (#348)
        else:
            files = load_attachments(session, client, graph_message_id)  # before any ticket is made: no lock is held while Graph answers
            mail.has_attachments = any(not item.inline for item in files)  # the list read now decides, not Graph's flag
    forward = None
    # Only for mail ingest_mail would handle (not automatic, flooding or never-follow), so a loop makes no directory calls.
    # Also when the files are skipped: the directory is still asked here, before the claim, never after it.
    if (
        not from_msp and automatic_reason(mail) is None and not _flooding(session, mail.sender, now or datetime.now(timezone.utc))
        and not is_listed(session, mail.sender)
    ):
        try:
            forwarder = normalise_email(mail.sender)
        except InvalidEmail:
            forwarder = None
        if forwarder is not None:
            # The directory is asked here, before the claim, like the attachments: no lock is held while Graph answers (#347).
            forward = decide_forward(
                session, forwarder, mail.subject, opening_text(mail), authenticated_as_internal(session, mail)
            )
    result = ingest_mail(session, mail, files, storage, now, forward)
    result.files_unread = unread and result.message is not None and result.outcome in (TICKET_CREATED, REPLY_ADDED)
    return result


# ---- The worker job ----------------------------------------------------------------------------


def backoff_until(attempts: int, now: datetime) -> datetime:
    """When the next try is due after `attempts` failures: 1, 2, 4 ... minutes, at most MAX_BACKOFF_MINUTES (the notification's
    backoff, and the attachment retries' too)."""
    return now + timedelta(minutes=min(2 ** (attempts - 1), MAX_BACKOFF_MINUTES))


def _defer_files(session: Session, result: Handled, graph_message_id: str, attempts: int, last_error: Optional[str], now: datetime) -> None:
    """The mail was taken without its files (#348): say so to the agents and keep what the retry needs. Agent-only: a ticket event is
    never shown to the requester, and nobody is emailed."""
    record_event(session, result.ticket, EVENT_ATTACHMENTS_PENDING, None, detail=PENDING_TEXT)
    session.add(
        AttachmentRetry(
            graph_message_id=graph_message_id, message_id=result.message.id, ticket_id=result.ticket.id,
            attempts=attempts, next_attempt_at=backoff_until(attempts, now), last_error=last_error,
        )
    )


def _due(session: Session, now: datetime) -> list[int]:
    return list(
        session.exec(
            select(GraphNotification.id)
            .where(
                GraphNotification.processed_at.is_(None),
                GraphNotification.lifecycle_event.is_(None),  # subscription housekeeping is 3C's
                GraphNotification.attempts < MAX_ATTEMPTS,
                or_(GraphNotification.next_attempt_at.is_(None), GraphNotification.next_attempt_at <= now),
            )
            .order_by(GraphNotification.id)
            .limit(BATCH)
        ).all()
    )


def process_notifications(
    session: Session,
    client: Optional[MailSource] = None,
    storage: Optional[Storage] = None,
    now: Optional[datetime] = None,
    on_handled: Optional[Callable[[Handled], None]] = None,
) -> tuple[int, int]:
    """Handles the mail notifications the webhook stored, oldest first, committing after each so a mail
    that was handled is recorded even if the next one fails. Returns (done, failed). A notification that
    is not about a new message is simply marked done. A failure backs off like the other outboxes and,
    after MAX_ATTEMPTS, is marked done with the reason: the catch-up job (3C) reads the mailbox itself and
    will find the mail. A mail whose files could not be read twice is taken without them and the files are retried on their own
    (#348, `_defer_files`); only the second failure of reading files, not of fetching the message, does that."""
    now = now or datetime.now(timezone.utc)
    done = failed = 0
    for notification_id in _due(session, now):
        notification = session.exec(
            select(GraphNotification).where(GraphNotification.id == notification_id).with_for_update(skip_locked=True)
        ).first()
        if notification is None or notification.processed_at is not None:
            continue  # another worker has it, or it was just done
        try:
            if notification.change_type == "created" and notification.resource_id:
                with session.begin_nested():
                    skip = notification.attachment_failures >= ATTACHMENT_FAILURES_BEFORE_SKIPPING
                    result = process_message(session, notification.resource_id, client, storage, skip_files=skip)
                    if result.files_unread:
                        _defer_files(session, result, notification.resource_id, notification.attempts, notification.last_error, now)
                if on_handled is not None:
                    on_handled(result)
            notification.processed_at = datetime.now(timezone.utc)
            notification.last_error = None
            done += 1
        except Exception as error:
            reason = error.reason if isinstance(error, AttachmentsUnreadable) else describe_failure(error)
            log.warning("Mail notification %s failed: %s", notification_id, reason)
            session.rollback()
            notification = session.get(GraphNotification, notification_id)
            notification.attempts += 1
            notification.last_error = reason
            skipping_next = False
            if isinstance(error, AttachmentsUnreadable):
                notification.attachment_failures += 1
                skipping_next = notification.attachment_failures >= ATTACHMENT_FAILURES_BEFORE_SKIPPING
            if notification.attempts >= MAX_ATTEMPTS:
                notification.processed_at = datetime.now(timezone.utc)
                notification.last_error = f"Gave up after {MAX_ATTEMPTS} tries: {notification.last_error}"
            elif skipping_next:
                notification.next_attempt_at = now  # the second failed read: the next run takes the mail without its files, no waiting
            else:
                notification.next_attempt_at = backoff_until(notification.attempts, now)
            failed += 1
        session.add(notification)
        session.commit()
    return done, failed
