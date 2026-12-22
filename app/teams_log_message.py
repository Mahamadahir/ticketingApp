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
directory by object id (Graph, `people_directory.resolve`) and made into an account as the admin people picker does; never a guest, another tenant, an application or bot, or a never-follow address. An agent's own message is allowed (#553): they are the requester and not also a follower.
Text only. The ticket is `source=teams` in New for triage; the agent follows it (not for their own message); a note becomes an internal note; the
author gets the normal acknowledgement (Teams if they have the app, otherwise email). The same message in the same conversation
is one ticket (a `TeamsIntake` row keyed on both). It works in personal chats, group chats and channels: nothing here looks at
the conversation type. The author's last requester channel is not set: they did not write to us.

Add to an existing ticket (#563): Teams sends a message action only the one message it was run on, so several messages cannot become one
ticket. The dialog therefore also offers "Add to an existing ticket": the agent logs the first message, then runs the action on each
later one and picks that ticket (the agent's recent ones, the author's open ones, or a typed number). Only a ticket `visibility.may_record_message`
allows is offered or named; an unknown and a hidden number get one answer. What is added depends on who wrote the message: the requester's
words are a requester message on the `teams` channel (the status effect is `apply_requester_reply`'s: Awaiting user goes back), an agent's
words an internal note headed "From a Teams message by <name>:", anyone else's a follower's message (they become a follower, after the dialog
said so). Nothing is sent to the author, and the author's last requester channel is not set. The `TeamsIntake` row has the outcome
`message_added`; the ticket gets an `added_from_teams_message` event, which counts with `logged_from_teams_message` towards the hourly limit.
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
from app.follower_updates import queue_follower_updates
from app.followers import InvalidEmail, NeverFollowListed, TooManyFollowers, add_follower
from app import people_directory
from app.identity import SsoRefused, normal_oid, person_for_object_id, user_for_directory_person
from app.intake import clean_body, clean_subject, clean_text, ignored_as_never_follow, record_first_message
from app.messages import add_note, record_inbound
from app.models import FINISHED_STATUSES, Message, Ticket, TicketEvent, TicketSource, TeamsIntake, User
from app.never_follow import is_listed
from app.notifications import notify_reply
from app.outbox import queue_acknowledgement
from app.rate_limit import TEAMS_PERSON
from app.reply_channel import TEAMS_CHANNEL, is_the_requester
from app.settings_store import TEAMS_MAX_PER_PERSON_HOUR, count_setting
from app.teams import AUDIENCE_AGENT, MARKDOWN_CHARACTERS, can_message_requester, link_for
from app.teams_bot import FETCH_TASK, Handled, _sub, _text
from app.teams_conversations import conversation_ref, reference_for
from app.person_data import is_placeholder_address
from app.splitting import apply_requester_reply
from app.teams_intake import MESSAGE_ADDED, TICKET_CREATED, _claim, teams_tickets
from app.ticket_service import find_ticket, record_event
from app.visibility import ASSIGNEE_ROLES, Access, access_context, may_record_message, ticket_access

log = logging.getLogger("app.teams_bot")

COMMAND_ID = "logAsTicket"
EVENT_LOGGED = "logged_from_teams_message"  # on the ticket, by the agent; the hourly limit counts these
EVENT_ADDED = "added_from_teams_message"  # a message added to an existing ticket (#563); counted with the above
MODE_NEW, MODE_ADD = "new", "add"
CONFIRM_FOLLOWER = "follower"
MAX_OFFERED = 10  # tickets in the dialog's list
RECENT_MINUTES = 60  # how long a ticket the agent logged or added to stays on their list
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
NEVER_FOLLOW = "The author is on the never-follow list, so nothing was logged."
UNKNOWN_AUTHOR = "I could not match the author of this message to a person on the ticketing site, so nothing was logged."
SLOW_DOWN = "You have logged a lot of tickets in the last hour, so I have not logged this one. Please try again later."
DIRECTORY_DOWN = "I could not look the author up in the directory just now, so nothing was logged. Please try again in a minute."
FAILED = "Something went wrong and nothing was logged. Please try again."
CHOOSE_A_TICKET = "Choose a ticket from the list or type a ticket number, then press Log it again. Nothing was added."
NO_SUCH_TICKET = "I could not find a ticket you can add a message to with that number, so nothing was added."
TOO_MANY_FOLLOWERS = "That ticket already has as many followers as it may have, so the message was not added."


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


def form_card(
    author: str, text: str, subject: str, attachments: int, *, offered: Optional[list[Ticket]] = None, mode: str = MODE_NEW,
    chosen: str = "", number: str = "", note: str = "", error: str = "", warning: str = "", confirm: str = "",
) -> dict:
    """The dialog: the author and the message read-only, the choice of a new ticket or an existing one, an editable Subject (new
    ticket), the tickets to add to (the list, or a typed number) and an optional note for IT. With `error` or `warning` the same
    form comes back with what the agent typed kept and the words above it; a `warning` (the author is not the requester) is
    answered by pressing the button again, which then carries the confirmation."""
    notes = "Only the text is logged; attachments are not copied."
    if attachments:
        notes = f"This message has {attachments} attachment{'s' if attachments != 1 else ''}. Only the text is logged; attachments are not copied."
    body = [
        _block("The author of this message becomes the requester of a new ticket, or the message is added to a ticket you choose.", isSubtle=True),
        _block(f"From: {_escape(author, 200)}", weight="Bolder"),
        _block(_escape(text, MAX_SHOWN)),
        _block(notes, isSubtle=True, spacing="Small"),
    ]
    if error:
        body.append(_block(_escape(error, 400), color="Attention", weight="Bolder"))
    if warning:
        body.append(_block(_escape(warning, 400), color="Warning", weight="Bolder"))
    body.append({
        "type": "Input.ChoiceSet", "id": "mode", "label": "What to do", "style": "expanded", "value": mode,
        "choices": [{"title": "New ticket", "value": MODE_NEW}, {"title": "Add to an existing ticket", "value": MODE_ADD}],
    })
    body.append({"type": "Input.Text", "id": "subject", "label": "Subject (new ticket)", "value": subject, "maxLength": MAX_SUBJECT_INPUT})
    if offered:
        choices = [{"title": f"{t.reference}: {_choice_title(t.subject)}", "value": str(t.number)} for t in offered]
        body.append({
            "type": "Input.ChoiceSet", "id": "ticket", "label": "Existing ticket (when adding)", "style": "compact", "value": chosen,
            "placeholder": "Choose a ticket", "choices": choices,
        })
    body.append({"type": "Input.Text", "id": "number", "label": "Or a ticket number, such as INC-1042 (when adding)", "value": number, "maxLength": 30})
    body.append({"type": "Input.Text", "id": "note", "label": "Note for IT (optional, internal only)", "value": note, "isMultiline": True, "maxLength": MAX_NOTE})
    pressed = {"verb": "log", "confirm": confirm} if warning else {"verb": "log"}
    return {
        "type": "AdaptiveCard", "version": "1.4", "$schema": "http://adaptivecards.io/schemas/adaptive-card.json",
        "body": body,
        "actions": [
            {"type": "Action.Submit", "title": "Add as follower" if warning else "Log it", "data": pressed},
            {"type": "Action.Submit", "title": "Cancel", "data": {"verb": "cancel"}, "associatedInputs": "none"},
        ],
    }


def _choice_title(subject: str) -> str:
    subject = " ".join(subject.split())
    return subject if len(subject) <= 70 else subject[:70].rstrip() + "…"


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


def _existing(session: Session, agent: User, ticket: Ticket, outcome: str = TICKET_CREATED) -> dict:
    """The answer for a message already logged or added: the reference and link only to an agent who may see that ticket (app/visibility.py)."""
    added = outcome == MESSAGE_ADDED
    if ticket_access(agent, ticket, access_context(session, agent)) < Access.READ:
        return _task_message("This message has already been added to a ticket." if added else "This message has already been logged as a ticket.")
    return _result(ticket, "Already on" if added else "Already logged as")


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
        self.written = _written(self.payload.get("createdDateTime"))
        attachments = self.payload.get("attachments")
        self.attachments = len(attachments) if isinstance(attachments, list) else 0

    @property
    def key(self) -> str:
        return message_key(self.conversation_id, self.message_id)


def _written(raw) -> str:
    """When the message was written in Teams (`createdDateTime`), as "2026-12-22 10:03 UTC"; empty when Teams did not send it or it is not a time."""
    if not isinstance(raw, str) or not raw.strip():
        return ""
    try:
        moment = datetime.fromisoformat(raw.strip().replace("Z", "+00:00"))
    except ValueError:
        return ""
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=timezone.utc)
    return moment.astimezone(timezone.utc).strftime("%Y-%m-%d %H:%M UTC")


def _agent(session: Session, activity: dict) -> User:
    person = person_for_object_id(session, _text(_sub(activity, "from", "aadObjectId")))
    if person is None or not person.is_active or person.is_break_glass or person.role not in ASSIGNEE_ROLES:
        raise _Refused(ONLY_AGENTS)
    return person


def _checked(session: Session, activity: dict, agent: User) -> _Source:
    """The message, once it is one an agent may log: refuses a payload Teams did not give, a deleted or empty message, an
    author who is not a person of this organisation."""
    source = _Source(activity)
    if not source.payload or not source.message_id or not source.conversation_id:
        raise _Refused(CANNOT_READ)
    if source.payload.get("deleted") is True:
        raise _Refused(DELETED)
    # `from.user` is empty for an app, a bot or a connector; a guest or another organisation's person is a different identity type.
    if source.author_oid is None or _text(source.author.get("userIdentityType")) != "aadUser":
        raise _Refused(NOT_A_PERSON)
    if not source.text.replace("[image]", "").strip():
        raise _Refused(EMPTY)  # nothing but pictures and attachments
    return source


def _already(session: Session, source: _Source) -> Optional[tuple[Ticket, str]]:
    """The ticket this message was logged as or added to, with the intake outcome (which words to answer with)."""
    row = session.exec(select(TeamsIntake).where(TeamsIntake.activity_key == source.key)).first()
    if row is None or row.ticket_id is None:
        return None
    ticket = session.get(Ticket, row.ticket_id)
    return (ticket, row.outcome) if ticket is not None else None


def _check_hourly_cap(session: Session, agent: User, now: datetime) -> None:
    """Refuses when the agent has logged tickets and added messages this hour as often as one person may (`teams_max_per_person_hour`)."""
    logged = session.exec(
        select(func.count()).select_from(TicketEvent).where(
            TicketEvent.event_type.in_((EVENT_LOGGED, EVENT_ADDED)), TicketEvent.actor_email == agent.email, TicketEvent.created_at >= now - timedelta(hours=1),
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
        return _existing(session, agent, *existing)
    _check_hourly_cap(session, agent, datetime.now(timezone.utc))  # so the agent is not asked to fill in a form that will be refused
    known = person_for_object_id(session, source.author_oid)
    if known is not None and is_listed(session, known.email):
        raise _Refused(NEVER_FOLLOW)
    if known is not None and not known.is_active:
        raise _Refused(UNKNOWN_AUTHOR)
    subject = clean_subject(_first_line(source.text))[:MAX_SUBJECT_INPUT]
    return _task_card(form_card(source.author_name, source.text, subject, source.attachments, offered=_offered(session, agent, source.author_oid)))


def _may_add(session: Session, agent: User, ticket: Ticket, levels) -> bool:
    """`visibility.may_record_message`, told whether this agent made the ticket from Teams (a logged or added event of theirs on it)."""
    made = session.exec(
        select(TicketEvent.id).where(
            TicketEvent.ticket_id == ticket.id, TicketEvent.event_type.in_((EVENT_LOGGED, EVENT_ADDED)), TicketEvent.actor_email == agent.email,
        ).limit(1)
    ).first() is not None
    return may_record_message(agent, ticket, levels, made_by_user=made)


def _unfit(ticket: Ticket) -> Optional[str]:
    """Why a ticket the agent may add to still cannot take a message (only said once the agent may see it), or None."""
    if ticket.status in FINISHED_STATUSES:
        return f"{ticket.reference} is finished, so the message was not added. Reopen it first, or log a new ticket."
    if ticket.split_from_id is not None:
        return f"{ticket.reference} is a part of a split request or an automatic sub-request, so the message was not added. Add it to the original ticket instead."
    return None


def _offered(session: Session, agent: User, author_oid: Optional[str]) -> list[Ticket]:
    """The tickets the dialog offers to add to, at most MAX_OFFERED: the ones this agent logged or added to from Teams in the last hour
    (newest first), then the author's open tickets (`teams_intake.teams_tickets`, when the author has an account). Only those the agent
    may record a message on (`visibility.may_record_message`) and that can take one."""
    levels = access_context(session, agent)
    since = datetime.now(timezone.utc) - timedelta(minutes=RECENT_MINUTES)
    recent_ids = session.exec(
        select(TicketEvent.ticket_id).where(
            TicketEvent.event_type.in_((EVENT_LOGGED, EVENT_ADDED)), TicketEvent.actor_email == agent.email, TicketEvent.created_at >= since,
        ).order_by(TicketEvent.created_at.desc(), TicketEvent.id.desc())
    ).all()
    candidates = [session.get(Ticket, ticket_id) for ticket_id in dict.fromkeys(recent_ids)]
    author = person_for_object_id(session, author_oid) if author_oid else None
    if author is not None and author.is_active:
        candidates += teams_tickets(session, author)
    offered: list[Ticket] = []
    seen: set[int] = set()
    for ticket in candidates:
        if ticket is None or ticket.id in seen:
            continue
        seen.add(ticket.id)
        if _unfit(ticket) is None and _may_add(session, agent, ticket, levels):
            offered.append(ticket)
            if len(offered) >= MAX_OFFERED:
                break
    return offered


def _submit(session: Session, activity: dict, agent: User) -> Optional[Handled]:
    data = _sub(activity, "value", "data")
    data = data if isinstance(data, dict) else {}
    source = _checked(session, activity, agent)
    existing = _already(session, source)
    if existing is not None:
        return Handled(body=_existing(session, agent, *existing))
    if TEAMS_PERSON.hit(normal_oid(_text(_sub(activity, "from", "aadObjectId"))) or "") is not None:
        raise _Refused(SLOW_DOWN)  # a burst: the per-minute limit of the bot's other answers, counted for new tickets and additions
    now = datetime.now(timezone.utc)
    _check_hourly_cap(session, agent, now)
    if _text(data.get("mode")) == MODE_ADD:
        return _submit_add(session, agent, source, data, now)
    # Who wrote it: the author's own account (matched on the object id), or, for someone who has never signed in, their entry in
    # the directory (Graph, by object id), made into an account as the admin people picker does. The bot is not a member of the
    # agent's chat or channel, so it cannot ask that conversation about its members. The lookup calls Graph, so it is done
    # before the claim (no lock is held while Graph answers).
    author = _author_of(session, source, agent)
    if ignored_as_never_follow(session, author.email, "a Teams message an agent logged as a ticket", now):
        session.commit()
        raise _Refused(NEVER_FOLLOW)
    row = _claim(session, source.key, "processing")
    if row is None:
        session.rollback()
        existing = _already(session, source)
        if existing is not None:
            return Handled(body=_existing(session, agent, *existing))
        raise _Refused(FAILED)
    subject = clean_subject(_text(data.get("subject")).strip() or _first_line(source.text))
    ticket = _make_ticket(session, agent, author, source, subject, clean_text(data.get("note")).strip()[:MAX_NOTE])
    row.outcome, row.ticket_id = TICKET_CREATED, ticket.id
    session.add(row)
    acknowledge = _acknowledgement(session, ticket, author)
    session.commit()
    body = _result(ticket, "Logged as")
    return Handled(body=body, after=acknowledge)


# ---- Add to an existing ticket (#563) ------------------------------------------------------------------------

REQUESTER, AGENT_AUTHOR, FOLLOWER = "requester", "agent", "follower"


def _submit_add(session: Session, agent: User, source: _Source, data: dict, now: datetime) -> Handled:
    """The agent chose Add to an existing ticket. A typed number wins over the list. A wrong or missing choice gives the form back
    with what was typed (nothing is recorded); a ticket that cannot take a message is a refusal."""
    typed, picked = _text(data.get("number")).strip()[:30], _text(data.get("ticket")).strip()[:30]
    note = clean_text(data.get("note")).strip()[:MAX_NOTE]
    subject = _text(data.get("subject"))[:MAX_SUBJECT_INPUT]

    def again(error: str = "", warning: str = "", confirm: str = "") -> Handled:
        card = form_card(
            source.author_name, source.text, subject, source.attachments, offered=_offered(session, agent, source.author_oid),
            mode=MODE_ADD, chosen=picked, number=typed, note=note, error=error, warning=warning, confirm=confirm,
        )
        return Handled(body=_task_card(card))

    entered = typed or picked
    if not entered:
        return again(error=CHOOSE_A_TICKET)
    ticket = find_ticket(session, entered)
    # One answer for a number that is not a ticket and one the agent may not use: a hidden ticket is never named.
    if ticket is None or not _may_add(session, agent, ticket, access_context(session, agent)):
        return again(error=NO_SUCH_TICKET)
    unfit = _unfit(ticket)
    if unfit:
        return again(error=unfit)
    author = _author_of(session, source, agent)  # Graph, if the author has never signed in: before the claim, as for a new ticket
    if ignored_as_never_follow(session, author.email, "a Teams message an agent added to a ticket", now):
        session.commit()
        raise _Refused(NEVER_FOLLOW)
    kind = _kind_of(session, ticket, author)
    if kind == FOLLOWER and _text(data.get("confirm")) != f"{CONFIRM_FOLLOWER}:{ticket.number}":  # the warning was about this ticket
        session.commit()  # an account made from the directory is kept; nothing else was written
        name = author.display_name or author.email
        return again(warning=f"{name} is not the requester and will be added as a follower of {ticket.reference}.", confirm=f"{CONFIRM_FOLLOWER}:{ticket.number}")
    row = _claim(session, source.key, "processing")
    if row is None:
        session.rollback()
        existing = _already(session, source)
        if existing is not None:
            return Handled(body=_existing(session, agent, *existing))
        raise _Refused(FAILED)
    message = _add_message(session, agent, author, kind, ticket, source, note)
    row.outcome, row.ticket_id, row.message_id = MESSAGE_ADDED, ticket.id, message.id
    session.add(row)
    session.commit()
    return Handled(body=_result(ticket, "Added to"))


def _kind_of(session: Session, ticket: Ticket, author: User) -> str:
    """What the message is on this ticket: the requester's (any address of theirs), an agent's, or anyone else's, a follower's."""
    if is_the_requester(session, ticket, author.email):
        return REQUESTER
    return AGENT_AUTHOR if author.role in ASSIGNEE_ROLES else FOLLOWER


def _add_message(session: Session, agent: User, author: User, kind: str, ticket: Ticket, source: _Source, note: str) -> Message:
    """Records the message as its author's kind says, the event and the audit entry, and the agent's note. Nothing is sent to the author."""
    sender = author.email.strip().lower()
    name = author.display_name or author.email
    body = clean_body(source.text)
    if kind == AGENT_AUTHOR:  # an agent's words never reach the requester except through Email user
        message = add_note(session, ticket, agent, f"From a Teams message by {name}:\n\n{body}")
    else:
        if kind == FOLLOWER:
            try:
                add_follower(session, ticket, sender, agent.email)
            except (InvalidEmail, NeverFollowListed):
                raise _Refused(NEVER_FOLLOW)
            except TooManyFollowers:
                raise _Refused(TOO_MANY_FOLLOWERS)
        message = record_inbound(session, ticket, sender=sender, body=body, channel=TEAMS_CHANNEL, author_user_id=author.id)
        session.flush()
        moved = apply_requester_reply(session, ticket, sender, text=source.text)
        if moved:
            log_action(session, sender, "ticket", ticket.id, "status_changed", f"{moved[0]} -> {moved[1]}")
        queue_follower_updates(session, ticket, message, sender)
        if ticket.assigned_agent_id != agent.id:  # the assignee hears of it, as of any reply; not when they added it themselves
            notify_reply(session, ticket, sender)
    detail = f"Added a Teams message from {name}" + (f" (written in Teams at {source.written})" if source.written else "")
    record_event(session, ticket, EVENT_ADDED, agent.email, to_value=sender, detail=detail)
    log_action(session, agent.email, "ticket", ticket.id, "added_from_teams_message", f"author {sender}, as {kind}")
    if note:
        add_note(session, ticket, agent, note)
    return message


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
    if author.id != agent.id:  # an agent's own message: they are the requester, so not copied a second time as a follower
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
