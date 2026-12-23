"""Logging a finished job by forwarding the email (#415): `Resolved - Email Forwarding` on the first line.

Agents are often emailed directly, do the work at once and then have no ticket. They forward the original email to the support
mailbox with a first line that is a trigger word (an admin setting) and then a category. The app opens a ticket for the original
sender, triaged into that category, assigned to the agent and Resolved with the lines written below as the notes. Nobody is
emailed. The rules:

- Only the words the agent wrote above the forwarded block count (`ForwardParts.above`, after the "Treat as empty" rules and the
  agent's own signature, app/treat_as_empty.py). The original email is never searched. A closing line such as "Kind regards"
  at the end of the notes is dropped as well.
- Only an agent (an active user whose role is in `visibility.ASSIGNEE_ROLES`, never a break-glass account). `app/forwards.py`
  has already checked the forwarder is internal and authenticated, and that the original sender is usable.
- The category is the longest whole-word match, case-insensitive, among the active categories: the category's own name, or its
  full path ("Email / Email Forwarding", "Email > Email Forwarding", "Email/Email Forwarding"). Two categories with the same
  longest match are no match.
- A match is triaged through `triage.triage_ticket`, assigned to the agent and resolved through `resolution.resolve_ticket` with no
  email. The requester and followers get no "was resolved" or later "was closed" entry in the bell or Teams until the requester
  engages (#418; the rule is in app/notifications.py). No match: the ticket is assigned to the agent, left untriaged and not resolved, with the notes in the event.
- Training: a line among the notes (never the first line, never the words after the category on it) that is only a trigger word
  (setting `forward_resolved_training_words`, default "Training", comma separated; case and punctuation ignored) ticks "Training
  would help" (#491) on the resolved ticket, recorded against the forwarding agent, and is left out of the notes. It must be the
  whole line, so "no training needed" in the notes ticks nothing. With no category match nothing is resolved, so the tick is not
  made; the line is still left out of the notes and the event says so.
- SLA: the clock starts at the forwarded block's Sent time, read in the agent's time zone (`time_zones.zone_for_user`), when that
  is in the past and at most `backdating.MAX_DAYS_BACK` days back; otherwise the ticket is flagged `is_backdated` (it counts in
  volume, not in SLA) and the event says why. First response: resolving counts as the first response, but never later than its
  deadline, because when in the meantime the agent began is not known: a late forward is not a first-response breach.

`read` is pure (it reads the directory tables and settings, writes nothing). `apply` writes and does not commit.
"""

import re
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Optional

from sqlmodel import Session

from app.backdating import MAX_DAYS_BACK
from app.categories import selectable
from app.forms import MAX_MESSAGE_LENGTH
from app.models import Category, TicketType, User, UserRole
from app.settings_store import (
    FORWARD_RESOLVED_ENABLED, FORWARD_RESOLVED_IMPACT, FORWARD_RESOLVED_NOTE, FORWARD_RESOLVED_TYPE, FORWARD_RESOLVED_URGENCY,
    FORWARD_RESOLVED_TRAINING_WORDS, FORWARD_RESOLVED_WORDS, REGISTRY, get_flag, get_setting,
)
from app.sla import Level
from app.ticket_service import EVENT_SLA_START_CHANGED, record_event
from app.time_zones import MomentError, parse_local_moment, zone_for_user
from app.visibility import ASSIGNEE_ROLES

_SEPARATORS = " \t-:–—"  # what may sit between the trigger word and the category: a hyphen, colon, en or em dash, spaces
_PATH_SEPARATOR = re.compile(r"\s*(?:->|=>|>|»|/|\\)\s*")
_SIGN_OFF = re.compile(
    r"^(?:(?:kind|best|warm|many|with)\s+)?(?:regards|wishes|thanks|cheers)(?:\s+(?:and|&)\s+(?:regards|thanks))?[,.!\s]*$"
    r"|^(?:thanks|thank you|cheers|kr|br)[,.!\s]*$",
    re.IGNORECASE,
)


@dataclass
class LoggedResolved:
    """What a "Resolved - category" forward asks for, decided before the mail is claimed (`read`)."""

    agent_id: int
    agent_name: str
    wrote: str  # the category text as the agent wrote it ("" when none)
    category_id: Optional[int] = None  # the matched category; None when nothing (or more than one) matched
    category_path: str = ""  # "Email > Email Forwarding"
    candidates: list[str] = field(default_factory=list)  # the paths of the categories tied for the longest match
    notes: str = ""  # the lines written below, signature and sign-off removed ("" when none)
    sent: Optional[str] = None  # the forwarded block's Sent time as read_sent gives it, in the agent's own zone
    training: bool = False  # the notes held a line that was only a training trigger word (#491); the line is not in `notes`


def _norm(text: str) -> str:
    """Lower case, path separators written one way, spaces collapsed: the form in which two matches are compared for length."""
    return " ".join(_PATH_SEPARATOR.sub(" / ", (text or "").lower()).split())


def _pattern(form: str) -> "re.Pattern[str]":
    """A regular expression for a normalised name or path that finds it in the agent's own words: any case, any spacing, any of
    the path separators, and only as whole words."""
    parts = [r"\s+".join(re.escape(word) for word in part.split()) for part in form.split(" / ")]
    return re.compile(r"(?<!\w)" + _PATH_SEPARATOR.pattern.join(parts) + r"(?!\w)", re.IGNORECASE)


def trigger_words(session: Session) -> list[str]:
    words = [" ".join(part.split()).lower() for part in get_setting(session, FORWARD_RESOLVED_WORDS).split(",")]
    return [w for w in dict.fromkeys(words) if w]


def _plain(text: str) -> str:
    """Lower case, punctuation removed, spaces collapsed: the form in which a line is compared with a training word."""
    return " ".join(re.sub(r"[^\w\s]", " ", (text or "").lower()).split())


def training_words(session: Session) -> set[str]:
    return {w for w in (_plain(part) for part in get_setting(session, FORWARD_RESOLVED_TRAINING_WORDS).split(",")) if w}


def _take_training_lines(lines: list[str], words: set[str]) -> tuple[list[str], bool]:
    """(the lines without those that are only a training word, whether there was one)."""
    kept = [line for line in lines if _plain(line) not in words] if words else list(lines)
    return kept, len(kept) != len(lines)


def match_category(session: Session, text: str) -> tuple[Optional[Category], list[str], int]:
    """(the category the text names, the paths of the categories tied when it names more than one, where the match ends in `text`).
    The longest whole-word match wins; a tie between different categories is no match."""
    best: dict[int, tuple[int, Category, str, int]] = {}
    for category, label in selectable(session):
        for form in {_norm(category.name), _norm(label)}:
            found = _pattern(form).search(text) if form else None
            if found is not None and len(form) > best.get(category.id, (0,))[0]:
                best[category.id] = (len(form), category, label.replace(" / ", " > "), found.end() if found.start() == 0 else 0)
    if not best:
        return None, [], 0
    top = max(entry[0] for entry in best.values())
    winners = [entry for entry in best.values() if entry[0] == top]
    if len(winners) == 1:
        return winners[0][1], [], winners[0][3]
    return None, sorted(entry[2] for entry in winners), 0


def is_agent(user: Optional[User]) -> bool:
    return user is not None and user.is_active and user.role in ASSIGNEE_ROLES and not user.is_break_glass


def _drop_sign_off(lines: list[str]) -> list[str]:
    lines = list(lines)
    while lines and _SIGN_OFF.match(lines[-1].strip()):
        lines.pop()
    return lines


def read(session: Session, agent: Optional[User], written: str, sent_text: str) -> Optional[LoggedResolved]:
    """The request a forward from `agent` makes, or None when it makes none (the switch is off, the forwarder is not an agent, or
    the first line does not start with a trigger word). `written` is what the agent wrote above the block after the "Treat as empty"
    rules (`judge_above(...).text`); `sent_text` is the block's Sent line."""
    from app.forwards import read_sent  # imported here: app.forwards imports this module

    if not is_agent(agent) or not get_flag(session, FORWARD_RESOLVED_ENABLED):
        return None
    lines = [line for line in written.splitlines() if line.strip()]
    words = trigger_words(session)
    if not lines or not words:
        return None
    pattern = re.compile("^(?:" + "|".join(re.escape(w) for w in sorted(words, key=len, reverse=True)) + r")(?!\w)", re.IGNORECASE)
    found = pattern.match(lines[0])
    if found is None:
        return None
    rest = lines[0][found.end():].lstrip(_SEPARATORS).strip()
    if rest:
        wrote, below = rest, lines[1:]
    else:
        wrote, below = (lines[1], lines[2:]) if len(lines) > 1 else ("", [])
    log = LoggedResolved(agent_id=agent.id, agent_name=agent.display_name or agent.email, wrote=wrote, sent=read_sent(sent_text))
    category, tied, ends = match_category(session, wrote) if wrote else (None, [], 0)
    if category is not None:
        log.category_id = category.id
        log.category_path = next(label.replace(" / ", " > ") for c, label in selectable(session) if c.id == category.id)
        # Words after the category on the same line are notes ("Done - Hardware: swapped the keyboard"); a category named in the middle
        # of a sentence leaves the sentence whole.
        leftover = wrote[ends:].lstrip(_SEPARATORS + ",.;").strip() if ends else wrote
        below, log.training = _take_training_lines(below, training_words(session))
        lines_for_notes = ([leftover] if leftover else []) + below
    else:
        log.candidates = tied
        # The second line was not a category either: keep it for the agent. A training line is left out of the notes but not applied.
        lines_for_notes, log.training = _take_training_lines(lines[1:], training_words(session))
    log.notes = "\n".join(_drop_sign_off(lines_for_notes))
    return log


def default_note(session: Session, log: LoggedResolved) -> str:
    template = get_setting(session, FORWARD_RESOLVED_NOTE).strip() or REGISTRY[FORWARD_RESOLVED_NOTE].default
    return template.replace("{agent}", log.agent_name)


def _setting_enum(session: Session, key: str, enum, fallback):
    try:
        return enum(get_setting(session, key).strip().lower())
    except ValueError:
        return fallback


def _aware(value: datetime) -> datetime:
    return value if value.tzinfo else value.replace(tzinfo=timezone.utc)


def clock_start(session: Session, agent: User, sent: Optional[str], now: datetime) -> tuple[Optional[datetime], str]:
    """(the Sent time as UTC, "") when it can start the SLA clock, else (None, why not), worded for the event."""
    if sent is None:
        return None, "the Sent line of the forwarded email could not be read"
    zone = zone_for_user(session, agent)
    try:
        moment = parse_local_moment(sent, zone)
    except MomentError:
        return None, f"the Sent time {sent.replace('T', ' ')} does not exist in {zone}"
    if moment is None:
        return None, "the Sent line of the forwarded email could not be read"
    if moment > now:
        return None, f"the Sent time {sent.replace('T', ' ')} ({zone}) is in the future"
    if moment < now - timedelta(days=MAX_DAYS_BACK):
        return None, f"the Sent time {sent.replace('T', ' ')} ({zone}) is more than {MAX_DAYS_BACK} days back"
    return moment, ""


def apply(session: Session, ticket, log: LoggedResolved, now: datetime, extra: str = "") -> str:
    """Does what the forward asked for on the new ticket (already created, with its followers and first message) and returns the
    text of the one agents-only event. Triage and resolution go through `triage_ticket` and `resolve_ticket(send_email=False)`.
    A step that is refused is said in the event and the ticket stays where it got to. Does not commit."""
    from app.triage import set_assignee

    agent = session.get(User, log.agent_id)
    name = log.agent_name
    category = session.get(Category, log.category_id) if log.category_id else None
    if category is not None:
        done = _triage_and_resolve(session, ticket, agent, category, log, now)
        if done.triaged:
            return _sentence(done.head, done.details, extra)
        head = done.head  # triage was refused: the ticket is left as for no match
    elif log.wrote:
        head = f"Marked resolved by {name}, but no category matched \"{log.wrote}\""
        if log.candidates:
            head += f"; the name fits more than one category: {', '.join(log.candidates)}"
    else:
        head = f"Marked resolved by {name}, but no category was written"
    set_assignee(session, ticket, agent, agent)
    head += f"; {name} has the ticket, untriaged and not resolved"
    if log.training:
        head += "; a Training line was written but Training would help was not ticked because nothing was resolved"
    if log.notes.strip():
        head += f". Notes written: {log.notes.strip()}"
    return _sentence(head, [], extra)


@dataclass
class _Done:
    head: str
    details: list[str] = field(default_factory=list)
    triaged: bool = False


def _triage_and_resolve(session: Session, ticket, agent: User, category: Category, log: LoggedResolved, now: datetime) -> _Done:
    from app.resolution import ResolveError, resolve_ticket
    from app.triage import TriageError, set_assignee, triage_ticket

    name = log.agent_name
    details: list[str] = []
    reported_before = ticket.reported_at
    moment, why = clock_start(session, agent, log.sent, now)
    if moment is not None:
        ticket.reported_at = ticket.sla_starts_at = moment
        record_event(session, ticket, EVENT_SLA_START_CHANGED, agent.email, f"{_aware(ticket.created_at):%Y-%m-%d %H:%M} UTC", f"{moment:%Y-%m-%d %H:%M} UTC")
        details.append(f"the SLA clock started at the email's Sent time, {moment:%Y-%m-%d %H:%M} UTC")
    else:
        ticket.is_backdated = True  # counts in volume, not in SLA figures
        details.append(f"{why}, so the ticket counts in volume but not in SLA figures")
    session.add(ticket)
    try:
        triage_ticket(
            session, ticket, agent,
            ticket_type=_setting_enum(session, FORWARD_RESOLVED_TYPE, TicketType, TicketType.INCIDENT),
            category=category,
            impact=_setting_enum(session, FORWARD_RESOLVED_IMPACT, Level, Level.LOW),
            urgency=_setting_enum(session, FORWARD_RESOLVED_URGENCY, Level, Level.LOW),
        )
    except TriageError as error:
        ticket.reported_at, ticket.sla_starts_at, ticket.is_backdated = reported_before, None, False
        session.add(ticket)
        return _Done(f"Marked resolved by {name}, but it could not be triaged into {log.category_path} ({error})")
    # After triage, which would unassign someone outside the category's team: the ticket goes to the category's team whether or
    # not the agent is in it, and stays with the agent.
    set_assignee(session, ticket, agent, agent)
    default = not log.notes.strip()
    text = default_note(session, log) if default else log.notes
    if len(text) > MAX_MESSAGE_LENGTH:
        text = text[:MAX_MESSAGE_LENGTH].rstrip()
        details.append(f"the notes were cut to {MAX_MESSAGE_LENGTH} characters")
    if default:
        details.append("no notes were written, so the default note was used")
    if log.training:
        details.append("Training would help was ticked by a Training line")
    ticket.quiet_for_requester = True  # before resolving: they are not told it was resolved or later closed (#418)
    session.add(ticket)
    try:
        resolve_ticket(session, ticket, agent, text, send_email=False, training_would_help=True if log.training else None)
    except ResolveError as error:
        ticket.quiet_for_requester = False  # not resolved: a normal ticket
        session.add(ticket)
        details.append(f"it could not be resolved ({error}); it is triaged and assigned to {name}")
        return _Done(f"Logged by {name} by forwarding the original email, but not resolved (category {log.category_path})", details, triaged=True)
    _first_response_within_target(ticket)
    session.add(ticket)
    return _Done(
        f"Logged by {name} by forwarding the original email; already resolved (category {log.category_path})", details, triaged=True
    )


def _first_response_within_target(ticket) -> None:
    """Resolving counts as the first response (app/sla.py on_status_change). When the forward arrives after the first-response
    deadline, the response is counted at the deadline: when the agent really began between the Sent time and the forward is not
    known, so it is not a breach."""
    due, responded = ticket.first_response_due_at, ticket.first_responded_at
    if due is not None and responded is not None and _aware(responded) > _aware(due):
        ticket.first_responded_at = due


def _sentence(head: str, details: list[str], extra: str) -> str:
    text = head + ("; " + "; ".join(details) if details else "") + "."
    return text + (f" {extra}" if extra else "")
