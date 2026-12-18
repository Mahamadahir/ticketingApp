"""Log as ticket (#533): an agent picks More actions > Log as ticket on a Teams message and a ticket is made with the
message's AUTHOR as requester. The Teams twin of an agent forwarding an email to the shared mailbox.

Teams calls this a message extension action command (manifest `composeExtensions`, command `logAsTicket`, context
`message`). Two invokes reach the bot (app/teams_bot.py hands both here), checked against Microsoft Learn ("Define message
extension action commands", "Create and send dialogs", "Respond to the dialog submit action"):

  * `composeExtension/fetchTask`: the agent picked the command. `value.messagePayload` is the message (`from.user`: who wrote
    it, `body.content`: HTML, `id`, `deleted`, `attachments`). The answer is `{"task": {"type": "continue", "value": {title,
    height, width, card}}}` with an Adaptive Card (the dialog), or `{"task": {"type": "message", "value": text}}` for a refusal.
  * `composeExtension/submitAction`: the agent pressed Log it (or Cancel). The form fields are in `value.data`; the message
    arrives again in `value.messagePayload`. The same two answer shapes close the loop; an empty answer closes the dialog.

Rules (the owner's, 18 Dec 2026): agents only; the requester is the author, matched by Entra object id through
`identity.person_for_object_id` (never a name or an address comparison), or, for someone who has never signed in, found in the
directory by object id (Graph, `people_directory.resolve`) and made into an account as the admin people picker does; never a guest, another tenant, an application or bot, a never-follow address, or the agent's own
message. Text only. The ticket is `source=teams` in New for triage; the agent follows it; a note becomes an internal note; the
author gets the normal acknowledgement (Teams if they have the app, otherwise email). The same message in the same conversation
is one ticket (a `TeamsIntake` row keyed on both). It works in personal chats, group chats and channels: nothing here looks at
the conversation type. The author's last requester channel is not set: they did not write to us.
"""

import hashlib
import hmac
import logging
import re
from datetime import datetime, timedelta, timezone
from html.parser import HTMLParser
from typing import Optional

from sqlmodel import Session, func, select

from app import bot_connector
from app.audit import log_action
from app.config import settings
from app.email_templates import render_template, ticket_values
from app.followers import InvalidEmail, NeverFollowListed, TooManyFollowers, add_follower
from app import people_directory
from app.identity import SsoRefused, normal_oid, object_ids_of, person_for_object_id, user_for_directory_person
from app.intake import clean_body, clean_subject, clean_text, ignored_as_never_follow, record_first_message
from app.messages import add_note
from app.models import Ticket, TicketEvent, TicketSource, TeamsIntake, User
from app.never_follow import is_listed
from app.outbox import queue_acknowledgement
from app.rate_limit import TEAMS_PERSON
from app.reply_channel import TEAMS_CHANNEL
from app.settings_store import TEAMS_MAX_PER_PERSON_HOUR, count_setting
from app.teams import AUDIENCE_AGENT, MARKDOWN_CHARACTERS, can_message_requester, link_for
from app.teams_bot import FETCH_TASK, Handled, _sub, _text
from app.teams_conversations import conversation_ref, reference_for
from app.person_data import is_placeholder_address
from app.teams_intake import TICKET_CREATED, _claim
from app.ticket_service import record_event
from app.visibility import ASSIGNEE_ROLES, Access, access_context, ticket_access

log = logging.getLogger("app.teams_bot")

COMMAND_ID = "logAsTicket"
EVENT_LOGGED = "logged_from_teams_message"  # on the ticket, by the agent; the hourly limit counts these
CARD = "application/vnd.microsoft.card.adaptive"
TITLE = "Log as ticket"
MAX_SHOWN = 1500  # of the message in the dialog (a card is limited to about 28 KB, and the dialog is a form, not a reader)
MAX_NOTE = 2000
MAX_SUBJECT_INPUT = 200

ONLY_AGENTS = "Only IT agents can log a message as a ticket."
CANNOT_READ = "Teams did not send this message, so nothing was logged. Please try again."
DELETED = "That message has been deleted, so nothing was logged."
EMPTY = "That message has no text to log (attachments are not copied), so nothing was logged."
NOT_A_PERSON = "Only a message written by a person in this organisation can be logged. This one was written by a guest, someone from another organisation, or an app, so nothing was logged."
OWN_MESSAGE = "This is your own message. To raise a ticket for yourself, message the bot directly or use the ticketing site."
NEVER_FOLLOW = "The author is on the never-follow list, so nothing was logged."
UNKNOWN_AUTHOR = "I could not match the author of this message to a person on the ticketing site, so nothing was logged."
SLOW_DOWN = "You have logged a lot of tickets in the last hour, so I have not logged this one. Please try again later."
DIRECTORY_DOWN = "I could not look the author up in the directory just now, so nothing was logged. Please try again in a minute."
FAILED = "Something went wrong and nothing was logged. Please try again."


# ---- Answers -----------------------------------------------------------------------------------------


def _task_message(text: str) -> dict:
    return {"task": {"type": "message", "value": text}}


def _task_card(card: dict, title: str = TITLE, height: str = "medium") -> dict:
    return {"task": {"type": "continue", "value": {"title": title, "height": height, "width": "medium", "card": {"contentType": CARD, "content": card}}}}


def _escape(text: str, limit: int) -> str:
    """Text safe to show in a TextBlock (Teams renders markdown there: a line like [x](https://evil.example) would become a
    link), cut to `limit` characters."""
    text = text.strip()
    if len(text) > limit:
        text = text[:limit].rstrip() + "…"
    return "".join("\\" + c if c in MARKDOWN_CHARACTERS else c for c in text)


def _block(text: str, **fields) -> dict:
    return {"type": "TextBlock", "text": text, "wrap": True, **fields}


def form_card(author: str, text: str, subject: str, attachments: int) -> dict:
    """The dialog: the author and the message read-only, an editable Subject and an optional note for IT."""
    notes = "Only the text is logged; attachments are not copied."
    if attachments:
        notes = f"This message has {attachments} attachment{'s' if attachments != 1 else ''}. Only the text is logged; attachments are not copied."
    return {
        "type": "AdaptiveCard", "version": "1.4", "$schema": "http://adaptivecards.io/schemas/adaptive-card.json",
        "body": [
            _block("The author of this message becomes the requester.", isSubtle=True),
            _block(f"From: {_escape(author, 200)}", weight="Bolder"),
            _block(_escape(text, MAX_SHOWN)),
            _block(notes, isSubtle=True, spacing="Small"),
            {"type": "Input.Text", "id": "subject", "label": "Subject", "value": subject, "maxLength": MAX_SUBJECT_INPUT, "isRequired": True, "errorMessage": "Write a subject"},
            {"type": "Input.Text", "id": "note", "label": "Note for IT (optional, internal only)", "isMultiline": True, "maxLength": MAX_NOTE},
        ],
        "actions": [
            {"type": "Action.Submit", "title": "Log it", "data": {"verb": "log"}},
            {"type": "Action.Submit", "title": "Cancel", "data": {"verb": "cancel"}, "associatedInputs": "none"},
        ],
    }


def result_card(ticket: Ticket, lead: str) -> dict:
    """What the agent sees after Log it (or after a repeat): the reference with an Open ticket link."""
    card = {
        "type": "AdaptiveCard", "version": "1.4", "$schema": "http://adaptivecards.io/schemas/adaptive-card.json",
        "body": [_block(f"{lead} {ticket.reference}", weight="Bolder"), _block(_escape(ticket.subject, 200))],
    }
    link = link_for(ticket, AUDIENCE_AGENT)
    if link:
        card["actions"] = [{"type": "Action.OpenUrl", "title": "Open ticket", "url": link}]
    return card


def _existing(session: Session, agent: User, ticket: Ticket) -> dict:
    """The answer for a message already logged: the reference and link only to an agent who may see that ticket (app/visibility.py)."""
    if ticket_access(agent, ticket, access_context(session, agent)) < Access.READ:
        return _task_message("This message has already been logged as a ticket.")
    return _result(ticket, "Already logged as")


def _result(ticket: Ticket, lead: str) -> dict:
    return _task_card(result_card(ticket, lead), height="small")


# ---- The message -------------------------------------------------------------------------------------


class _Plain(HTMLParser):
    """Teams HTML to plain text: block ends and <br> are line breaks, tags go, their text stays (a mention's name too), an
    image is marked, and what is inside <attachment> or <script>/<style> is dropped."""

    LINE_BREAK = {"br"}
    BLOCKS = {"p", "div", "li", "tr", "blockquote", "h1", "h2", "h3", "h4", "h5", "h6", "pre"}
    SKIP = {"script", "style", "attachment"}

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.parts: list[str] = []
        self.skipping = 0

    def _new_line(self, always: bool = False) -> None:
        if always or (self.parts and not self.parts[-1].endswith("\n")):
            self.parts.append("\n")

    def handle_starttag(self, tag, attrs):
        if tag in self.SKIP:
            self.skipping += 1
        elif tag == "img" and not self.skipping:
            self.parts.append("[image]")
        elif tag in self.LINE_BREAK:
            self._new_line(always=True)
        elif tag in self.BLOCKS:
            self._new_line()

    def handle_endtag(self, tag):
        if tag in self.SKIP:
            self.skipping = max(0, self.skipping - 1)
        elif tag in self.BLOCKS:
            self._new_line()

    def handle_data(self, data):
        if self.skipping or (not data.strip() and (not self.parts or self.parts[-1].endswith("\n"))):
            return  # inside an <attachment>, or white space between two blocks
        self.parts.append(re.sub(r"\s+", " ", data))  # as HTML does: a line break in the source is a space


def plain_text(content: str, content_type: str) -> str:
    """The text of a message body. `html` bodies are converted; `text` ones are used as they are."""
    if content_type.lower() == "html":
        parser = _Plain()
        parser.feed(content)
        parser.close()
        content = "".join(parser.parts)
    text = clean_text(content)
    text = re.sub(r"[ \t\r\f\v ]+", " ", text)
    text = re.sub(r" ?\n ?", "\n", text)
    return re.sub(r"\n{3,}", "\n\n", text).strip()


def _first_line(text: str) -> str:
    for line in text.splitlines():
        if line.strip():
            return line
    return ""


def message_key(conversation_id: str, message_id: str) -> str:
    """The key of a logged message: the conversation and the message id, keyed with the session secret as the intake's keys
    are, so the table holds no words or ids that could be read back. Never the same as an intake key (a different prefix)."""
    return hmac.new(settings.session_secret_key.encode("utf-8"), f"teams-log-message:{conversation_id}:{message_id}".encode("utf-8"), hashlib.sha256).hexdigest()


# ---- The checks --------------------------------------------------------------------------------------


class _Refused(Exception):
    def __init__(self, text: str):
        self.text = text


class _Source:
    """What the invoke says: who is asking, who wrote the message, and what it says."""

    def __init__(self, activity: dict):
        payload = _sub(activity, "value", "messagePayload")
        self.payload = payload if isinstance(payload, dict) else {}
        user = _sub(self.payload, "from", "user")
        self.author = user if isinstance(user, dict) else {}
        self.conversation_id = _text(_sub(activity, "conversation", "id"))
        self.message_id = _text(self.payload.get("id")) if not isinstance(self.payload.get("id"), (dict, list)) else ""
        self.author_oid = normal_oid(_text(self.author.get("id")))
        self.author_name = clean_text(self.author.get("displayName")).strip() or "(unknown)"
        body = self.payload.get("body") if isinstance(self.payload.get("body"), dict) else {}
        self.text = plain_text(_text(body.get("content")), _text(body.get("contentType")) or "html")
        attachments = self.payload.get("attachments")
        self.attachments = len(attachments) if isinstance(attachments, list) else 0

    @property
    def key(self) -> str:
        return message_key(self.conversation_id, self.message_id)


def _agent(session: Session, activity: dict) -> User:
    person = person_for_object_id(session, _text(_sub(activity, "from", "aadObjectId")))
    if person is None or not person.is_active or person.is_break_glass or person.role not in ASSIGNEE_ROLES:
        raise _Refused(ONLY_AGENTS)
    return person


def _checked(session: Session, activity: dict, agent: User) -> _Source:
    """The message, once it is one an agent may log: refuses a payload Teams did not give, a deleted or empty message, an
    author who is not a person of this organisation, and the agent's own message."""
    source = _Source(activity)
    if not source.payload or not source.message_id or not source.conversation_id:
        raise _Refused(CANNOT_READ)
    if source.payload.get("deleted") is True:
        raise _Refused(DELETED)
    # `from.user` is empty for an app, a bot or a connector; a guest or another organisation's person is a different identity type.
    if source.author_oid is None or _text(source.author.get("userIdentityType")) != "aadUser":
        raise _Refused(NOT_A_PERSON)
    if source.author_oid in object_ids_of(session, agent):
        raise _Refused(OWN_MESSAGE)
    if not source.text.replace("[image]", "").strip():
        raise _Refused(EMPTY)  # nothing but pictures and attachments
    return source


def _already(session: Session, source: _Source) -> Optional[Ticket]:
    row = session.exec(select(TeamsIntake).where(TeamsIntake.activity_key == source.key)).first()
    return session.get(Ticket, row.ticket_id) if row is not None and row.ticket_id is not None else None


def _check_hourly_cap(session: Session, agent: User, now: datetime) -> None:
    """Refuses when the agent has logged as many tickets this hour as one person may make (`teams_max_per_person_hour`)."""
    logged = session.exec(
        select(func.count()).select_from(TicketEvent).where(
            TicketEvent.event_type == EVENT_LOGGED, TicketEvent.actor_email == agent.email, TicketEvent.created_at >= now - timedelta(hours=1),
        )
    ).one()
    if logged >= count_setting(session, TEAMS_MAX_PER_PERSON_HOUR):
        log.warning("Teams log as ticket: one agent's tickets set aside, too many in an hour")
        raise _Refused(SLOW_DOWN)


# ---- The two invokes ---------------------------------------------------------------------------------


def answer(session: Session, activity: dict) -> Optional[Handled]:
    """The answer to a fetchTask or submitAction invoke of the Log as ticket command (None for any other command)."""
    name = _text(activity.get("name"))
    if _text(_sub(activity, "value", "commandId")) != COMMAND_ID:
        return None
    data = _sub(activity, "value", "data")
    if name != FETCH_TASK and isinstance(data, dict) and _text(data.get("verb")) == "cancel":
        return None  # an empty answer closes the dialog, whoever pressed it
    try:
        agent = _agent(session, activity)
        if name == FETCH_TASK:
            return Handled(body=_open(session, activity, agent))
        return _submit(session, activity, agent)
    except _Refused as refused:
        session.rollback()
        return Handled(body=_task_message(refused.text))
    except Exception:
        log.exception("Teams log as ticket: handling %s failed", name)
        session.rollback()
        return Handled(body=_task_message(FAILED))


def _open(session: Session, activity: dict, agent: User) -> dict:
    """fetchTask: the dialog, or the refusal. Nothing slow is done here (no call to Teams): who the author is, if we do not know
    them yet, is worked out when the agent presses Log it."""
    source = _checked(session, activity, agent)
    existing = _already(session, source)
    if existing is not None:
        return _existing(session, agent, existing)
    _check_hourly_cap(session, agent, datetime.now(timezone.utc))  # so the agent is not asked to fill in a form that will be refused
    known = person_for_object_id(session, source.author_oid)
    if known is not None and is_listed(session, known.email):
        raise _Refused(NEVER_FOLLOW)
    if known is not None and not known.is_active:
        raise _Refused(UNKNOWN_AUTHOR)
    subject = clean_subject(_first_line(source.text))[:MAX_SUBJECT_INPUT]
    return _task_card(form_card(source.author_name, source.text, subject, source.attachments))


def _submit(session: Session, activity: dict, agent: User) -> Optional[Handled]:
    data = _sub(activity, "value", "data")
    data = data if isinstance(data, dict) else {}
    source = _checked(session, activity, agent)
    existing = _already(session, source)
    if existing is not None:
        return Handled(body=_existing(session, agent, existing))
    if TEAMS_PERSON.hit(normal_oid(_text(_sub(activity, "from", "aadObjectId"))) or "") is not None:
        raise _Refused(SLOW_DOWN)  # a burst: the per-minute limit of the bot's other answers, counted for new tickets only
    now = datetime.now(timezone.utc)
    _check_hourly_cap(session, agent, now)
    # Who wrote it: the author's own account (matched on the object id), or, for someone who has never signed in, their entry in
    # the directory (Graph, by object id), made into an account as the admin people picker does. The bot is not a member of the
    # agent's chat or channel, so it cannot ask that conversation about its members. The lookup calls Graph, so it is done
    # before the claim (no lock is held while Graph answers).
    author = _author_of(session, source, agent)
    if author.id == agent.id:
        raise _Refused(OWN_MESSAGE)
    if ignored_as_never_follow(session, author.email, "a Teams message an agent logged as a ticket", now):
        session.commit()
        raise _Refused(NEVER_FOLLOW)
    row = _claim(session, source.key, "processing")
    if row is None:
        session.rollback()
        existing = _already(session, source)
        if existing is not None:
            return Handled(body=_existing(session, agent, existing))
        raise _Refused(FAILED)
    subject = clean_subject(_text(data.get("subject")).strip() or _first_line(source.text))
    ticket = _make_ticket(session, agent, author, source, subject, clean_text(data.get("note")).strip()[:MAX_NOTE])
    row.outcome, row.ticket_id = TICKET_CREATED, ticket.id
    session.add(row)
    acknowledge = _acknowledgement(session, ticket, author)
    session.commit()
    body = _result(ticket, "Logged as")
    return Handled(body=body, after=acknowledge)


def _author_of(session: Session, source: _Source, agent: User) -> User:
    person = person_for_object_id(session, source.author_oid)
    if person is None:
        try:
            found = people_directory.resolve(session, agent, source.author_oid, exclude_self=False, use_blocklist=False)
        except people_directory.DirectoryUnavailable:
            raise _Refused(DIRECTORY_DOWN)
        except people_directory.DirectoryError:  # not found, disabled, a guest or no address: the directory's words are about mailboxes
            raise _Refused(UNKNOWN_AUTHOR)
        try:
            person, _ = user_for_directory_person(session, found.object_id, found.mail, found.name, admin_email=agent.email)
        except SsoRefused as refused:
            session.commit()  # the refusal is audited
            raise _Refused(refused.message)
    mailbox = settings.graph_shared_mailbox.strip().lower()
    if not person.is_active or is_placeholder_address(person.email) or (mailbox and person.email.strip().lower() == mailbox):
        raise _Refused(UNKNOWN_AUTHOR)
    return person


def _make_ticket(session: Session, agent: User, author: User, source: _Source, subject: str, note: str) -> Ticket:
    from app.ticket_service import create_ticket

    sender = author.email.strip().lower()
    ticket = create_ticket(session, subject=subject, requester_email=sender, source=TicketSource.TEAMS, actor_email=agent.email)
    record_first_message(
        session, ticket, sender=sender, body=clean_body(source.text), author_id=author.id, action="created_by_teams_message", channel=TEAMS_CHANNEL,
    )
    detail = f"Logged from a Teams message by {agent.display_name or agent.email}"
    record_event(session, ticket, EVENT_LOGGED, agent.email, to_value=sender, detail=detail)
    log_action(session, agent.email, "ticket", ticket.id, "logged_from_teams_message", f"requester {sender}")
    try:  # as an email forward does (`inbound._join_forward`): the agent follows the ticket; a refusal is not a reason to log nothing
        add_follower(session, ticket, agent.email, agent.email, internal_user=agent)
    except (InvalidEmail, NeverFollowListed, TooManyFollowers):
        pass
    if note:
        add_note(session, ticket, agent, note)
    return ticket


def _acknowledgement(session: Session, ticket: Ticket, author: User):
    """The author is told as for an emailed ticket, by the reply channel rules (app/reply_channel.py): in their chat with the bot
    when they have one, otherwise by email (the same receipt as mail). Returns the work to do after the answer (the Teams send)."""
    if not can_message_requester(session, ticket):
        queue_acknowledgement(session, ticket)
        return None
    row = reference_for(session, author)
    ref = conversation_ref(row)
    text = render_template(session, "acknowledgement", ticket_values(ticket)).body
    ticket_id = ticket.id

    def send() -> None:
        try:
            bot_connector.send_text(ref, text)
        except Exception as error:  # httpx, the token credential or a refused chat: the email goes instead, so the receipt is not lost
            log.warning("Teams log as ticket: the acknowledgement could not be sent in Teams (%s)", type(error).__name__)
            _email_instead(ticket_id)

    return send


def _email_instead(ticket_id: int) -> None:
    from app.database import engine

    try:
        with Session(engine) as own:
            ticket = own.get(Ticket, ticket_id)
            if ticket is not None:
                queue_acknowledgement(own, ticket)
                own.commit()
    except Exception as error:
        log.warning("Teams log as ticket: the acknowledgement email could not be queued (%s)", type(error).__name__)
