"""Setting up, cancelling and stopping a mailbox change from the Teams bot (#454; tracker #305).

Teams is another way in to the portal's own rules (app/portal_mailbox.py): every check, refusal, ticket, change, approval, email and
notice is the portal's, called through `portal_mailbox.prepare` and `submit_rows`, so no mailbox rule is written twice. What is here is the
conversation: which card comes next, and who the person is.

The way in. The person types one of `MAILBOX_WORDS` (the whole message, any case) or presses "Set up a mailbox change" on the bot's welcome
card (app/teams_intake.py). The bot offers it only while a request type with a mailbox action is on offer (`request_types.offered_request_types`,
which already needs the mailbox executor switched on), and "Someone else's mailbox" only if one of those types has an approval group
(`request_types.offers_someone_elses`). Otherwise the bot says it is not available and points to IT.

The cards (app/bot_mailbox_cards.py), each answered in the response itself, so a card replaces the last:
`menu` ("What do you need?") -> `start` (the form, or for someone else's mailbox which kind) -> `submit` (the portal's checks; a refusal comes
back on the same card with what was typed kept; Full access and Send As come back as the warning card and raise nothing) -> `confirm` (the
warning's "I understand" and Confirm) -> the confirmation card with Cancel while nothing has started, and Stop now on the "it has
started" notice (app/teams.py) and on the card while it is on.

Trust. Teams signs the press, so the person is the Entra object id in `from.aadObjectId` (`identity.person_for_object_id`), never anything
in the card's data. The data only says what was typed: the people are object ids fetched again on submit (`people_directory.resolve`:
anyone the portal would refuse is refused here), whose mailbox is "mine" or "other" and checked against the request type, and the ticket of
Cancel and Stop is a number that is acted on only if the pressing person is its requester (`identity.is_requester`) and its changes are in the
state the rule needs (`mailbox_changes`, which locks and checks again). The tick box is read by the server: Confirm without it raises nothing.
A submit is claimed in `TeamsIntake` (the key is the invoke's activity id), so Teams sending a press again does nothing, and it counts in the
person's hourly cap like a message does. Cancel and Stop are answerable once: the card is replaced, and a stale press only says what has happened.
"""

import logging
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Optional

from sqlmodel import Session

from app import identity
from app.audit import log_action
from app.bot_cards import (
    VERB_MBX_BACK, VERB_MBX_CANCEL, VERB_MBX_CONFIRM, VERB_MBX_MENU, VERB_MBX_START, VERB_MBX_STOP, VERB_MBX_SUBMIT,
)
from app.bot_mailbox_cards import (
    FORM_FIELDS, NO_ONE, confirmation_card, form_card, menu_card, note_card, other_card, warning_card,
)
from app.identity import normal_oid, person_for_object_id
from app.mailbox_changes import MailboxChangeError, cancel_request_by_requester, changes_for_ticket, stop_request_now
from app.models import MAILBOX_ACTIVE, RequestType, Ticket, TicketStatus, User
from app.people_directory import DirectoryError, resolve
from app.person_data import is_placeholder_address
from app.portal_mailbox import (
    ACCESS_ACTIONS, ConfirmAccess, MailboxFormError, MAX_PEOPLE, OTHER, MINE, OwnerRefused, approval_note, forget_person,
    prepare, rows_for, views, warning_error,
)
from app.rate_limit import TEAMS_PERSON
from app.reply_channel import TEAMS_CHANNEL
from app.request_types import PORTAL_MAILBOX_ACTIONS, offered_request_types, offers_someone_elses
from app.settings_store import MAILBOX_CHANGE_MAX_DAYS, count_setting
from app.teams_approvals import ACTION_NAME, card_response, message_response
from app.teams_bot import _person, _sub, _text
from app.teams_intake import PROCESSING, SLOW_DOWN, TICKET_CREATED, NOT_ACTIVE, _claim, _over_limit, activity_key
from app.time_zones import zone_for_user

log = logging.getLogger("app.teams_bot")

# What the person may type to start (the whole message, case and a trailing . ! ? ignored). A short fixed list, so an ordinary message
# that happens to mention a mailbox still raises a ticket as before.
MAILBOX_WORDS = (
    "mailbox", "mailbox change", "mailbox changes", "set up a mailbox change", "forward", "forwarding", "forward my mail",
    "forward my email", "mail forwarding", "email forwarding",
)
# On their own these could be a report of a problem ("forward", "mailbox"), so while the flow is not on offer they are an ordinary message and
# raise a ticket as before; the others are a plain request for it and are told it is not available.
AMBIGUOUS_WORDS = ("mailbox", "forward", "forwarding", "mail forwarding", "email forwarding")
MENU_OUTCOME = "ignored_mailbox_menu"  # the claim of a message that only showed the menu (its outcome is `ignored_*`: nothing was raised)

NOT_AVAILABLE = "Changes to a mailbox are not available from Teams right now. Please contact IT Support."
NOT_OFFERED = "That kind of request is not available. Start again with \"mailbox\", or contact IT Support."
NO_LONGER = "That card is out of date. Type \"mailbox\" to start again."
NOT_YOURS = "This request is not one of yours."
ALREADY_DONE = "This has already been sent."
FAILED = "Something went wrong and nothing was recorded. Please try again, or use the ticketing site."
UNKNOWN_PERSON = "I could not match your Teams account to an account on the ticketing site, so I cannot do this."
TICK_THE_BOX = "Tick \"I understand\" to confirm."


def _words(text: str) -> str:
    return " ".join(text.lower().split()).rstrip("!?. ")


def is_mailbox_request(text: str, offered: bool = True) -> bool:
    """Whether the message is one of `MAILBOX_WORDS`. While the flow is not on offer (`offered` false) only the words that cannot be a report of
    a problem count: the others stay ordinary messages."""
    words = _words(text)
    return words in MAILBOX_WORDS and (offered or words not in AMBIGUOUS_WORDS)


# ---- What is on offer ----------------------------------------------------------------------------------


@dataclass
class Offer:
    """The request types the person may be offered, from the same list the portal shows (`offered_request_types`)."""

    forwarding: list[RequestType] = field(default_factory=list)
    access: list[RequestType] = field(default_factory=list)

    @property
    def other_forwarding(self) -> bool:
        return any(offers_someone_elses(t) for t in self.forwarding)

    @property
    def other_access(self) -> bool:
        return any(offers_someone_elses(t) for t in self.access)

    @property
    def any(self) -> bool:
        return bool(self.forwarding or self.access)


def offer(session: Session) -> Offer:
    found = Offer()
    for request_type in offered_request_types(session):
        if request_type.mailbox_action not in PORTAL_MAILBOX_ACTIONS:
            continue
        (found.access if request_type.mailbox_action in ACCESS_ACTIONS else found.forwarding).append(request_type)
    return found


def is_offered(session: Session) -> bool:
    return offer(session).any


def type_for(found: Offer, kind: str, whose: str, what: str = "full_access") -> Optional[RequestType]:
    """The request type a request of this kind is raised as, or None when none is on offer. Someone else's mailbox needs a type with an
    approval group. Of several access types, the one named for what was asked (Send As only, else Full access) comes first."""
    candidates = found.forwarding if kind == "forwarding" else found.access if kind == "access" else []
    if whose == OTHER:
        candidates = [t for t in candidates if offers_someone_elses(t)]
    if kind == "access":
        wanted = "send_as" if what == "send_as" else "full_access"
        candidates = sorted(candidates, key=lambda t: t.mailbox_action != wanted)
    return candidates[0] if candidates else None


def menu_for(session: Session) -> Optional[dict]:
    """Card 1, or None when there is nothing to offer."""
    found = offer(session)
    if not found.any:
        return None
    return menu_card(bool(found.forwarding), bool(found.access), found.other_forwarding or found.other_access)


# ---- Reading the card's data ---------------------------------------------------------------------------


def _int(value: Any) -> Optional[int]:
    return value if isinstance(value, int) and not isinstance(value, bool) else None


def _field(data: dict, name: str, limit: int = 100) -> str:
    value = data.get(name)
    return value.strip()[:limit] if isinstance(value, str) else ""


def _oids(raw: Any) -> list[str]:
    """The object ids of a people field: Teams sends a multi-select as one comma separated string. At most one over the most, so the
    form says it is too many."""
    parts = raw if isinstance(raw, list) else raw.split(",") if isinstance(raw, str) else []
    found = []
    for part in parts:
        part = part.strip()[:100] if isinstance(part, str) else ""
        if part and part != NO_ONE and part not in found:
            found.append(part)
    return found[: MAX_PEOPLE + 1]


def _typed(data: dict) -> dict:
    """What was typed on the form, as a dict of strings (the card's inputs, FORM_FIELDS)."""
    typed = {name: _field(data, name, 1000 if name == "people" else 100) for name in FORM_FIELDS}
    typed["people"] = ",".join(_oids(data.get("people")))
    return typed


def _kind_and_whose(data: dict) -> tuple[str, str]:
    kind = _field(data, "k", 20)
    return (kind if kind in ("forwarding", "access") else ""), (OTHER if _field(data, "w", 10) == OTHER else MINE)


def _names(session: Session, person: User, oids: list[str]) -> dict[str, str]:
    """What to call each object id on a card that shows the form again. Each is fetched again; one that cannot be used is shown by its id
    (the portal forgets a refused person; `forget_person` has already done that)."""
    names = {}
    for oid in oids:
        try:
            names[oid] = resolve(session, person, oid).name
        except DirectoryError:
            continue
    return names


def _form_response(session: Session, person: User, kind: str, whose: str, typed: dict, error: str = "") -> dict:
    oids = _oids(typed.get("people"))
    owner = _oids(typed.get("owner"))[:1]
    names = _names(session, person, oids + owner)
    card = form_card(
        kind, whose, zone=zone_for_user(session, person), max_days=count_setting(session, MAILBOX_CHANGE_MAX_DAYS),
        values={**typed, "people": oids, "owner": owner[0] if owner else ""}, names=names, owner_name=names.get(owner[0], "") if owner else "",
        error=error,
    )
    return card_response(card)


# ---- The invoke ----------------------------------------------------------------------------------------


def answer_card(session: Session, activity: dict) -> Optional[dict]:
    """The body to answer an invoke with, for a press on one of the mailbox cards (`bot_cards.MAILBOX_VERBS`)."""
    if _text(activity.get("name")) != ACTION_NAME:
        return None
    verb = _text(_sub(activity, "value", "action", "verb"))
    data = _sub(activity, "value", "action", "data")
    data = data if isinstance(data, dict) else {}
    oid = normal_oid(_person(activity)[0])
    if oid is None:
        return message_response(UNKNOWN_PERSON)
    person = person_for_object_id(session, oid)
    if person is None:
        return message_response(UNKNOWN_PERSON)
    if not person.is_active or is_placeholder_address(person.email):
        return message_response(NOT_ACTIVE)
    if TEAMS_PERSON.hit(oid) is not None:
        return message_response(SLOW_DOWN)  # a burst: the same per-minute limit as messages
    try:
        if verb == VERB_MBX_MENU:
            card = menu_for(session)
            return card_response(card) if card is not None else message_response(NOT_AVAILABLE)
        if verb == VERB_MBX_START:
            return _start(session, person, data)
        if verb in (VERB_MBX_SUBMIT, VERB_MBX_CONFIRM, VERB_MBX_BACK):
            return _form_step(session, person, activity, verb, data)
        if verb == VERB_MBX_CANCEL:
            return _cancel(session, person, data)
        if verb == VERB_MBX_STOP:
            return _stop(session, person, data)
        return message_response(NO_LONGER)
    except Exception:
        log.exception("Teams mailbox: answering a card failed")
        session.rollback()
        return message_response(FAILED)


def _start(session: Session, person: User, data: dict) -> dict:
    found = offer(session)
    if _field(data, "k", 20) == "other":
        if not (found.other_forwarding or found.other_access):
            return message_response(NOT_OFFERED)
        return card_response(other_card(found.other_forwarding, found.other_access))
    kind, whose = _kind_and_whose(data)
    if not kind or type_for(found, kind, whose) is None:
        return message_response(NOT_OFFERED)
    return _form_response(session, person, kind, whose, {})


def _form_step(session: Session, person: User, activity: dict, verb: str, data: dict) -> dict:
    kind, whose = _kind_and_whose(data)
    typed = _typed(data)
    if not kind:
        return message_response(NO_LONGER)
    if verb == VERB_MBX_BACK:
        return _form_response(session, person, kind, whose, typed)
    what = typed["what"] if typed["what"] in ("full_access", "send_as", "both") else "full_access"
    request_type = type_for(offer(session), kind, whose, what)
    if request_type is None:
        return message_response(NOT_OFFERED)
    # Only the Confirm press can confirm, and only with the tick; a form sent again after a change starts at the warning.
    confirmed = verb == VERB_MBX_CONFIRM and _field(data, "understand", 5) == "1"
    rows = rows_for(
        request_type, [(o, "") for o in _oids(typed["people"])], whose=whose, owner_object_id=(_oids(typed["owner"]) or [""])[0] if whose == OTHER else "",
        start_mode=typed["start_mode"], start_date=typed["start_date"], start_time=typed["start_time"], end_date=typed["end_date"],
        end_time=typed["end_time"], full_access=what in ("full_access", "both"), send_as=what in ("send_as", "both"), confirm_access=confirmed,
    )
    access = kind == "access"
    try:
        if access and not confirmed:
            # The portal's checks first, in the portal's order (a refusal for any other reason comes before the warning), then the
            # warning; nothing is raised until it is confirmed.
            prepared = prepare(session, person, request_type, rows)
            session.rollback()  # nothing was written; the locks go
            if prepared.warnings:
                words = str(warning_error(prepared.warnings, len(rows), "Person"))
                return card_response(warning_card(words, {"k": kind, "w": whose, **typed}, TICK_THE_BOX if verb == VERB_MBX_CONFIRM else ""))
        if _over_limit(session, person, datetime.now(timezone.utc)):
            session.rollback()
            return message_response(SLOW_DOWN)
        claim = _claim(session, activity_key(identity_key(person), _claim_id(activity)), PROCESSING)
        if claim is None:
            session.rollback()
            return message_response(ALREADY_DONE)
        from app.portal_mailbox import submit_rows

        tickets = submit_rows(session, person, request_type, rows, channel=TEAMS_CHANNEL)
        for ticket in tickets:
            log_action(session, person.email, "ticket", ticket.id, "raised", "teams")
        claim.outcome, claim.ticket_id = TICKET_CREATED, tickets[0].id
        session.add(claim)
        session.commit()
    except ConfirmAccess as warning:  # the portal's check, a belt for the one above: the warning again
        session.rollback()
        return card_response(warning_card(str(warning), {"k": kind, "w": whose, **typed}, TICK_THE_BOX))
    except MailboxFormError as error:
        session.rollback()
        kept = forget_person(rows, error)
        typed["people"] = ",".join(r.target_object_id for r in kept if r.target_object_id)
        if isinstance(error, OwnerRefused):
            typed["owner"] = ""
        return _form_response(session, person, kind, whose, typed, str(error))
    ticket = tickets[0]
    others = [t.reference for t in tickets[1:]]
    note = "Done. " + (f"Also raised: {', '.join(others)}." if others else "")
    return card_response(confirmation_card(ticket, views(session, ticket, person), approval_note(session, ticket), note.strip()))


def identity_key(person: User) -> str:
    """The id the claim is keyed with: the person's own Entra object id (the press is signed, so it is theirs)."""
    return (person.entra_object_id or "").lower()


def _claim_id(activity: dict) -> str:
    """What makes this press this press: the id Teams gives the activity, so the same press sent again is recognised."""
    return "mailbox:" + (_text(activity.get("id")) or "no-id")


# ---- Cancel and Stop -----------------------------------------------------------------------------------


def _own_ticket(session: Session, person: User, data: dict) -> Optional[Ticket]:
    """The ticket the press names, only if it is the pressing person's own mailbox request. Anything else is the same answer."""
    from app.ticket_service import get_by_number

    number = _int(data.get("t"))
    ticket = get_by_number(session, number) if number is not None and number > 0 else None
    if ticket is None or not identity.is_requester(ticket, person) or not changes_for_ticket(session, ticket):
        return None
    return ticket


def _card_now(session: Session, person: User, ticket: Ticket, note: str) -> dict:
    session.expire_all()
    return card_response(confirmation_card(ticket, views(session, ticket, person), approval_note(session, ticket), note))


def _cancel(session: Session, person: User, data: dict) -> dict:
    ticket = _own_ticket(session, person, data)
    if ticket is None:
        return message_response(NOT_YOURS)
    try:
        cancel_request_by_requester(session, ticket, person.email)
        session.commit()
    except MailboxChangeError:
        session.rollback()
        session.expire_all()
        current = views(session, ticket, person)
        if any(v.can_stop for v in current):
            note = "This change has already started. You can stop it now instead."
        elif ticket.status == TicketStatus.AWAITING_APPROVAL:
            note = "This request is waiting for approval, so it cannot be cancelled here. Open it in the portal to withdraw it."
        else:
            note = "This change has already started or ended, so there is nothing to cancel."
        return _card_now(session, person, ticket, note)
    return _card_now(session, person, ticket, "Cancelled. Nothing was changed on the mailbox.")


def _stop(session: Session, person: User, data: dict) -> dict:
    ticket = _own_ticket(session, person, data)
    if ticket is None:
        return message_response(NOT_YOURS)
    now = datetime.now(timezone.utc)
    on = [c for c in changes_for_ticket(session, ticket) if c.state == MAILBOX_ACTIVE]
    if on and all((c.ends_at if c.ends_at.tzinfo else c.ends_at.replace(tzinfo=timezone.utc)) <= now for c in on):
        return card_response(note_card("This change is already being stopped. You will be told when it has stopped.", ticket))
    try:
        stop_request_now(session, ticket, person.email)
        session.commit()
    except MailboxChangeError:
        session.rollback()
        session.expire_all()
        current = views(session, ticket, person)
        note = "This change has not started yet. You can cancel it instead." if any(v.can_cancel for v in current) else "This change has already ended or is not on, so there is nothing to stop."
        return _card_now(session, person, ticket, note)
    return card_response(note_card("Stopping now. You will be told when it has stopped.", ticket))
