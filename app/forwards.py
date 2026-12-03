"""Forwards (#347): an email that opens a ticket and was forwarded to the mailbox by someone inside the organisation.

`read_forward` says whether a mail is a forward (the subject starts FW:, Fw: or Fwd:, and the body has a forwarded header block
with a "From:" line) and what is in it: the words written above the block and the original sender. `decide` applies the owner's
rules (27 Nov 2026) and returns who is the requester and who follows; app/inbound.py acts on it and records the event.

- Only an internal forwarder (an enabled member account with a mailbox, app/people_directory.py; a linked address counts)
  whose mail Exchange also authenticated as internal (`inbound.authenticated_as_internal`, #356): the From address alone can be
  forged. An outside forwarder is the requester as ever, with nobody added; an internal-looking one whose mail was not
  authenticated is the same, with an event saying the rules were not applied.
- Nothing written above the forwarded block ("Treat as empty" rules and the forwarder's own signature lines do not count as
  writing, app/treat_as_empty.py, #359): the original sender is the requester, even an outside one, and the forwarder
  follows. Words above it: the forwarder is the requester and the original sender follows.
- An agent whose first line is a trigger word and a category (`Resolved - Email Forwarding`) logs a finished job instead
  (app/logged_resolved.py, #415): a ticket for the original sender, triaged, assigned to the agent and resolved, with no email.
- The original sender is read from the block's "From:" line (`Name <address>`, `Name [mailto:address]` or a bare address). A
  line with only a name is looked up in the directory and used when exactly one enabled person has that name. When no single
  address can be found, or it is the shared mailbox, the MSP or a never-follow address, the forwarder stays the requester and
  the event says why.

Nothing here writes; it only reads the mail and the directory. Only the real text of Graph forwards is unproved: the staging
checklist in docs/build-plan.md.
"""

import hashlib
import hmac
import logging
import re
from dataclasses import dataclass
from typing import Optional

from sqlmodel import Session, select

from app import identity, logged_resolved, people_directory
from app.config import settings
from app.followers import InvalidEmail, normalise_email
from app.intake import ticket_subject
from app.never_follow import is_listed, is_msp
from app.quoted_text import lines_of, quote_start
from app.treat_as_empty import judge_above

log = logging.getLogger("app.forwards")

EVENT_MAIL_FORWARDED = "mail_forwarded"

_FORWARD_SUBJECT = re.compile(r"^\s*(?:fw|fwd)\s*:", re.IGNORECASE)
_FROM_LINE = re.compile(r"^\s*\**From\**\s*:\s*(.*\S)\s*$", re.IGNORECASE)
_ADDRESS = re.compile(r"[A-Za-z0-9._%+'\-]+@[A-Za-z0-9.\-]+\.[A-Za-z]{2,}")
_ANGLE = re.compile(r"(?:<|\[mailto:)\s*(" + _ADDRESS.pattern + r")")
_BLOCK_LINES = 8  # how far below the marker the From: line may sit


_SENT_LINE = re.compile(r"^\s*\**(?:Sent|Date)\**\s*:\s*(.*\S)\s*$", re.IGNORECASE)
_SUBJECT_LINE = re.compile(r"^\s*\**Subject\**\s*:\s*(.*\S)\s*$", re.IGNORECASE)
_HEADER_LINE = re.compile(r"^\s*\**(From|Sent|Date|To|Cc|Subject)\**\s*:", re.IGNORECASE)
_MONTHS = {m: n for n, m in enumerate(("jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov", "dec"), 1)}
_TIME = re.compile(r"\b(\d{1,2}):(\d{2})(?::\d{2})?(?:\s*([AaPp])\.?[Mm]\.?)?")
_YEAR = re.compile(r"\b((?:19|20)\d{2})\b")
_NUMERIC_DATE = re.compile(r"\b(\d{1,2})[/.](\d{1,2})[/.]((?:19|20)\d{2})\b")
_MONTH_WORD = re.compile(r"\b(" + "|".join(_MONTHS) + r")[a-z]*\b", re.IGNORECASE)
_BLOCK_TAIL = 12  # how far below the From: line the Sent and Subject lines may sit


@dataclass
class ForwardParts:
    above: str  # what the forwarder wrote above the forwarded block ("" when nothing)
    from_text: str  # the block's From: line, after "From:"
    sent: str = ""  # the block's Sent: (or Date:) line, after the label ("" when there is none)
    subject: str = ""  # the block's Subject: line, after the label


def read_sent(text: str) -> Optional[str]:
    """The date and time of a forwarded block's Sent line as written, to the minute ("2026-11-30T10:15"), or None when the
    day, month, year or time cannot all be read. Outlook writes "Monday, 30 November 2026 10:15" or "November 30, 2026 10:15 AM",
    Gmail "Mon, 30 Nov 2026 at 10:15"; a numeric date is read day first. The time zone is not converted: the forwarder's mail
    program shows its own, so forwarders in different zones may read different times (the fingerprint then does not match and
    the forward makes its own ticket, which agents merge)."""
    time = _TIME.search(text or "")
    if time is None:
        return None
    hour, minute = int(time.group(1)), int(time.group(2))
    if time.group(3):
        if not 1 <= hour <= 12:
            return None
        hour = hour % 12 + (12 if time.group(3).lower() == "p" else 0)
    rest = text[: time.start()] + " " + text[time.end():]
    numeric = _NUMERIC_DATE.search(rest)
    if numeric:
        day, month, year = int(numeric.group(1)), int(numeric.group(2)), int(numeric.group(3))
    else:
        year_found, month_found = _YEAR.search(rest), _MONTH_WORD.search(rest)
        if year_found is None or month_found is None:
            return None
        year, month = int(year_found.group(1)), _MONTHS[month_found.group(1).lower()]
        digits = re.search(r"\b(\d{1,2})(?:st|nd|rd|th)?\b", rest.replace(year_found.group(1), " "))
        if digits is None:
            return None
        day = int(digits.group(1))
    if not (1 <= day <= 31 and 1 <= month <= 12 and 0 <= hour <= 23 and 0 <= minute <= 59):
        return None
    return f"{year:04d}-{month:02d}-{day:02d}T{hour:02d}:{minute:02d}"


def fingerprint_of(address: Optional[str], parts: ForwardParts) -> Optional[str]:
    """"The same email" as one value (#380): a keyed hash of the original sender's address, the Sent date and time to the minute and the
    normalised subject (lower case, spaces collapsed, RE:/FW: prefixes removed as `intake.ticket_subject` does). None when any of
    the three cannot be read: the forward then has no fingerprint and makes a new ticket."""
    sent = read_sent(parts.sent)
    subject = " ".join(ticket_subject(parts.subject).lower().split())
    if not address or sent is None or not subject:
        return None
    # Keyed (not a bare hash of an address, which could be confirmed by guessing): changing the secret only stops old forwards matching.
    key = settings.session_secret_key.encode("utf-8")
    return hmac.new(key, f"{address.strip().lower()}\n{sent}\n{subject}".encode("utf-8"), hashlib.sha256).hexdigest()


def read_forward(subject: str, body: str) -> Optional[ForwardParts]:
    """The parts of a forward, or None when the mail is not one: no FW:/Fwd: subject, no forwarded block, or a block with no
    From: line (a plain "wrote:" quote is a reply's history, not a forward)."""
    if not _FORWARD_SUBJECT.match(subject or ""):
        return None
    lines = lines_of(body)
    cut = quote_start(lines)
    if cut is None:
        return None
    for at in range(cut, min(cut + _BLOCK_LINES, len(lines))):
        found = _FROM_LINE.match(lines[at])
        if found:
            sent = subject = ""
            for tail in lines[at + 1 : at + 1 + _BLOCK_TAIL]:
                if not sent and (m := _SENT_LINE.match(tail)):
                    sent = m.group(1)
                elif not subject and (m := _SUBJECT_LINE.match(tail)):
                    subject = m.group(1)
                elif tail.strip() and not _HEADER_LINE.match(tail):
                    break  # the block ended: its first line of text
            return ForwardParts(above="\n".join(lines[:cut]).strip(), from_text=found.group(1), sent=sent, subject=subject)
    return None


def is_forward_message(session: Session, ticket, message) -> bool:
    """Whether `message` is the one a forward opened `ticket` with (#380): the ticket's first inbound message, on a ticket with a
    fingerprint or a forward event. A forward is never a reply, so such a message is never relayed to followers. A reply that merely
    quotes a From/Sent/To/Subject block is not one."""
    from app.models import Message, MessageDirection, TicketEvent

    first = session.exec(
        select(Message.id).where(Message.ticket_id == ticket.id, Message.direction == MessageDirection.INBOUND).order_by(Message.id).limit(1)
    ).first()
    if first is None or first != message.id:
        return False
    if ticket.forward_fingerprint:
        return True
    return session.exec(
        select(TicketEvent.id).where(TicketEvent.ticket_id == ticket.id, TicketEvent.event_type == EVENT_MAIL_FORWARDED).limit(1)
    ).first() is not None


@dataclass
class ForwardDecision:
    requester: str  # who is the requester
    follower: Optional[str] = None  # who follows, if anyone
    detail: str = ""  # the event text; empty when nothing changed and nothing needs saying
    applied: bool = False  # the original sender is the requester or a follower (the rule was applied)
    # An internal, authenticated forward (#380): never handled as a reply, whatever the conversation or Message-ID says.
    never_reply: bool = False
    empty: bool = False  # nothing was written above the block (after the "Treat as empty" rules): the forward may join a ticket
    fingerprint: Optional[str] = None  # "the same email" (fingerprint_of), stored on the ticket the forward opens; None when unreadable
    # An agent's "Resolved - category" forward (#415, app/logged_resolved.py): the ticket is triaged, assigned and resolved at once and
    # nobody is emailed. None for every other forward.
    logged: Optional["logged_resolved.LoggedResolved"] = None


def original_address(session: Session, from_text: str) -> tuple[Optional[str], str]:
    """(the original sender's address or None, why not). An address in the line wins; a bare name must match exactly one
    enabled person in the directory."""
    # The address in <...> or [mailto:...] is the real one; a display name that looks like an address must not win.
    angled = _ANGLE.search(from_text)
    found = angled.group(1) if angled else (_ADDRESS.search(from_text) or [None])[0]
    if found:
        try:
            return normalise_email(found), ""
        except InvalidEmail:
            return None, "its address is not a valid email address"
    name = from_text.strip().strip("\"'").strip()
    if not name:
        return None, "the From line is empty"
    try:
        people = people_directory.people_named(session, name)
    except people_directory.DirectoryError:
        return None, "the directory could not be asked to find them by name"
    if len(people) == 1:
        return people[0].mail, ""
    return None, ("no one in the directory has that name" if not people else "more than one person has that name")


def decide(session: Session, forwarder: str, subject: str, body: str, authenticated: bool = True) -> Optional[ForwardDecision]:
    """What a forward of `body` from `forwarder` means for who the requester is, or None to carry on as for any mail (not a
    forward, an outside forwarder, or the original sender is the forwarder). The forwarder's address is the normalised one.
    `authenticated` is whether Exchange authenticated the mail as internal (#356); the internal rules need that and the
    directory both."""
    parts = read_forward(subject, body)
    if parts is None:
        return None
    try:
        who = people_directory.internal_person(session, forwarder)
    except people_directory.DirectoryError:
        log.warning("forward from %s: the directory could not be asked, so it was treated as from outside", forwarder)
        return ForwardDecision(
            requester=forwarder,
            detail="Forwarded mail: the directory could not be asked whether the forwarder is inside the organisation, so the forwarder is the requester.",
        )
    if who is None:
        return None
    if not authenticated:
        # A forward of their own mail changes nothing either way, so it gets no misleading event (the address read here is
        # the line's own, never a directory lookup).
        angled = _ANGLE.search(parts.from_text)
        written = angled.group(1) if angled else (_ADDRESS.search(parts.from_text) or [None])[0]
        try:
            if written and normalise_email(written) in identity.addresses_of(session, forwarder):
                return None
        except InvalidEmail:
            pass
        log.warning("forward from %s: the mail was not authenticated as internal, so the forward rules were not applied", forwarder)
        return ForwardDecision(
            requester=forwarder,
            detail=(
                f"Forwarded by {forwarder}. The forward rules were not applied because the mail was not authenticated as "
                "internal by Exchange, so the forwarder is the requester."
            ),
        )
    address, why = original_address(session, parts.from_text)
    mailbox = settings.graph_shared_mailbox.strip().lower()
    if address is not None and address in identity.addresses_of(session, forwarder):
        return ForwardDecision(requester=forwarder, never_reply=True)  # their own mail to themselves: nothing to change, but still no reply
    if address is not None and (address == mailbox or is_msp(session, address) or is_listed(session, address)):
        why = "it is the support mailbox, the MSP or an address on the never-follow list"
        address = None
    if address is None:
        return ForwardDecision(
            requester=forwarder, never_reply=True,
            detail=f"Forwarded by {forwarder}. The original sender could not be read ({why}), so the forwarder is the requester.",
        )
    # Lines the mail program or the forwarder's signature put above the block do not count as text (#359).
    judged = judge_above(session, parts.above, (who.name, who.job_title, who.department))
    ignored = f" ({judged.ignored} line{'s' if judged.ignored != 1 else ''} treated as empty)" if judged.ignored else ""
    fingerprint = fingerprint_of(address, parts)
    logged = logged_resolved.read(session, identity.person_for_address(session, forwarder), judged.text, parts.sent) if judged.text else None
    if logged is not None:
        # An agent logging a finished job: the original sender is the requester and the agent follows, but unlike an empty forward it
        # never joins an open ticket (the same email forwarded twice makes two tickets). The event is written by `logged_resolved.apply`.
        return ForwardDecision(
            requester=address, follower=forwarder, applied=True, never_reply=True, fingerprint=fingerprint, logged=logged,
            detail=ignored.strip(),  # the event is written by `logged_resolved.apply`; this is only what it adds to it
        )
    if judged.text:
        # Something typed: always a new ticket, never a join (the forwarder's words are for IT, not for the original sender).
        return ForwardDecision(
            requester=forwarder, follower=address, applied=True, never_reply=True, fingerprint=fingerprint,
            detail=f"Forwarded by {forwarder} with a message; {forwarder} is the requester and {address} follows{ignored}.",
        )
    return ForwardDecision(
        requester=address, follower=forwarder, applied=True, never_reply=True, empty=True, fingerprint=fingerprint,
        detail=f"Forwarded by {forwarder}; {address} is the requester{ignored}.",
    )
