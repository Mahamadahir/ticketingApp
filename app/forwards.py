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
  follows. Words above it: the forwarder is the requester and the original sender follows (an agent forwarder is not, unless the original sender is outside the organisation: see below).
- An agent whose first line is a trigger word and a category (`Resolved - Email Forwarding`) logs a finished job instead
  (app/logged_resolved.py, #415): a ticket for the original sender, triaged, assigned to the agent and resolved, with no email.
- A forward passed from agent to agent ("look through agents", #523): the chain of forwarded blocks is read from the outside in
  (`read_chain`, at most `MAX_CHAIN` blocks, the event says when more were left; a block is looked inside only when its own Subject
  starts FW: or Fwd:, so a quoted reply history in the original mail is not read as more hops). An agent (`logged_resolved.is_agent`; a linked
  address counts) is never the requester: their words above a block are kept as an internal note naming them and the next
  sender is looked at. The requester is the first sender who is not an agent; a non-agent who wrote words above the next block is
  the requester and the next sender follows (as above), one who wrote nothing is passed through and follows. When every sender is
  an agent the innermost is the requester. The outermost forwarder always follows; other agents in the chain are not added.
  Looking through agents reaches only people inside the organisation (`people_directory.internal_person`; when the directory
  cannot be asked the sender is treated as outside and the event says so): when an agent wrote words and the first non-agent sender
  after them is outside, the walk stops at that agent (the innermost one who wrote words), who is the requester with that message
  (not a note) and the outside sender follows, as for a forward with words. With no agent words an outside original sender is the
  requester as ever, and a `Resolved - <category>` forward always takes the original sender, inside or not.
- The original sender is read from the block's "From:" line (`Name <address>`, `Name [mailto:address]` or a bare address). A
  line with only a name is looked up in the directory and used when exactly one enabled person has that name. When no single
  address can be found, or it is the shared mailbox, the MSP or a never-follow address, the forwarder stays the requester and
  the event says why.

The ticket page (app/thread.py) shows the opening message as a forward (#531): `ForwardDecision.block_index` (the requester's block) and
`forwarder_wrote` are stored on that message by ingest (`Message.forward_block`, `forward_wrote`), and each `ForwardParts` carries the
block's To and Cc and where its header ends.

What the requester reads of that message (#535) is `requester_text`: when the forward came through agents (the requester's block is not the
first, or the outer forwarder is anyone but the requester, agent or not: `Message.forward_agent`, `forward_relayed`, #558) only their own block's original, `original_text`, the same cut the
agent page shows open; an agent's words above the forward are the internal note (`Message.forward_noted`, so the box shows a muted line).

Nothing here writes; it only reads the mail and the directory. Only the real text of Graph forwards is unproved: the staging
checklist in docs/build-plan.md.
"""

import hashlib
import hmac
import logging
import re
from dataclasses import dataclass, field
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
_RECIPIENT_LINE = re.compile(r"^\s*\**(To|Cc)\**\s*:\s*(.*\S)?\s*$", re.IGNORECASE)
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
    to: str = ""  # the block's To: line (a wrapped list joined), after the label ("" when there is none)
    cc: str = ""  # the block's Cc: line, likewise
    body_from: int = 0  # the index of the first line below the block's header: where the forwarded mail's own text begins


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


MAX_CHAIN = 5  # how many nested forwarded blocks are read (#523); deeper ones are left unread and the event says so
_WRAPPED_ADDRESSES = re.compile(r"[;<@]")  # a To:/Cc: list that wrapped onto the next line is still the header, not words
_RULE_LINE = re.compile(r"^\s*_{10,}\s*$")


def _block_at(lines: list[str], offset: int) -> Optional[tuple[ForwardParts, int]]:
    """The forwarded block that starts at or after line `offset`: (its parts, the index of the first line below its header), or None
    when there is no marker, or no From: line within `_BLOCK_LINES` of it (a plain "wrote:" quote is a reply's history)."""
    cut_in = quote_start(lines[offset:])
    if cut_in is None:
        return None
    cut = offset + cut_in
    for at in range(cut, min(cut + _BLOCK_LINES, len(lines))):
        found = _FROM_LINE.match(lines[at])
        if found:
            sent = subject = ""
            recipient_values = {"to": "", "cc": ""}
            last_recipient = ""
            end = min(at + 1 + _BLOCK_TAIL, len(lines))
            recipients = False  # the last header line was a To: or Cc: line, which may wrap onto the next line
            for k in range(at + 1, end):
                tail = lines[k]
                header = _HEADER_LINE.match(tail)
                if header:
                    recipients = header.group(1).lower() in ("to", "cc")
                    if recipients and (r := _RECIPIENT_LINE.match(tail)):
                        last_recipient = r.group(1).lower()
                        recipient_values[last_recipient] = (r.group(2) or "").strip()
                elif recipients and tail.strip() and _WRAPPED_ADDRESSES.search(tail) and last_recipient:
                    recipient_values[last_recipient] = f"{recipient_values[last_recipient]} {tail.strip()}".strip()
                if not sent and (m := _SENT_LINE.match(tail)):
                    sent = m.group(1)
                elif not subject and (m := _SUBJECT_LINE.match(tail)):
                    subject = m.group(1)
                elif tail.strip() and not header and not (recipients and _WRAPPED_ADDRESSES.search(tail)):
                    end = k  # the block ended: its first line of text
                    break
                elif not tail.strip():
                    recipients = False
            above = "\n".join(line for line in lines[offset:cut] if not _RULE_LINE.match(line)).strip()
            return ForwardParts(
                above=above, from_text=found.group(1), sent=sent, subject=subject, to=recipient_values["to"], cc=recipient_values["cc"],
                body_from=end,
            ), end
    return None


def read_chain(subject: str, body: str) -> tuple[list[ForwardParts], bool]:
    """(the forwarded blocks from the outside in, whether more were left unread). Each block's `above` is what was written above it:
    the forwarder's words for the first, the previous block's sender's words for the next (#523). Empty when the mail is not a
    forward: no FW:/Fwd: subject, no forwarded block, or a block with no From: line. At most `MAX_CHAIN` blocks are read."""
    if not _FORWARD_SUBJECT.match(subject or ""):
        return [], False
    lines = lines_of(body)
    chain: list[ForwardParts] = []
    offset = 0
    while True:
        found = _block_at(lines, offset)
        if found is None:
            return chain, False
        if len(chain) == MAX_CHAIN:
            return chain, True
        chain.append(found[0])
        offset = found[1]
        if not _FORWARD_SUBJECT.match(found[0].subject):
            # Only a block that was itself forwarded (its Subject starts FW: or Fwd:) holds a forwarded block below it: any other
            # "From:" lines further down are that mail's own quoted history, not hops (#523).
            return chain, False


def read_forward(subject: str, body: str) -> Optional[ForwardParts]:
    """The outermost forwarded block, or None when the mail is not a forward (see `read_chain`)."""
    chain, _ = read_chain(subject, body)
    return chain[0] if chain else None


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


def original_text(message) -> Optional[str]:
    """The forwarded mail of the requester's block, from its header down (#531, #535), or None when the message is not a forward
    that ingest decided or its text no longer reads as one. The one cut the agent page and everything the requester sees share."""
    if message.forward_block is None:
        return None
    chain, _ = read_chain("FW:", message.body)  # the ticket was opened by a forward: the subject was checked then
    if message.forward_block >= len(chain):
        return None
    return "\n".join(lines_of(message.body)[chain[message.forward_block].body_from:]).strip("\n")


def requester_text(message) -> str:
    """What the requester may read of `message` (#535). An opening forward that came through agents (the requester's block is not the
    first, or the outer forwarder is an agent) is cut to their own block's original text: their email, without an agent's words, an
    agent's signature or the agents' forward headers. A requester who forwarded their own email, and any other message, whole."""
    if message.forward_block is None or (message.forward_block == 0 and not message.forward_agent and not message.forward_relayed):
        return message.body
    cut = original_text(message)
    return "" if cut is None else cut  # never fails open: a body that no longer reads as the decided chain shows the requester nothing of the agents' words


@dataclass
class ForwardNote:
    """What an agent in a forwarded chain wrote above a block (#523): kept on the ticket as an internal note, never emailed."""

    agent_name: str
    text: str


@dataclass
class ForwardDecision:
    requester: str  # who is the requester
    followers: list[str] = field(default_factory=list)  # who follows, if anyone (the forwarder first)
    notes: list[ForwardNote] = field(default_factory=list)  # agents' words in the chain, each an internal note (not the logged job's own)
    detail: str = ""  # the event text; empty when nothing changed and nothing needs saying
    applied: bool = False  # the original sender is the requester or a follower (the rule was applied)
    # An internal, authenticated forward (#380): never handled as a reply, whatever the conversation or Message-ID says.
    never_reply: bool = False
    empty: bool = False  # nothing was written above the block (after the "Treat as empty" rules): the forward may join a ticket
    fingerprint: Optional[str] = None  # "the same email" (fingerprint_of), stored on the ticket the forward opens; None when unreadable
    # An agent's "Resolved - category" forward (#415, app/logged_resolved.py): the ticket is triaged, assigned and resolved at once and
    # nobody is emailed. None for every other forward.
    logged: Optional["logged_resolved.LoggedResolved"] = None
    # How the message that opens the ticket is shown (#531): the position in the chain of the requester's block (the one `decide` chose;
    # the first block when the forwarder is the requester), and whether the forwarder wrote anything above it. None when the forward's
    # senders could not be read, so the message is shown as any mail.
    block_index: Optional[int] = None
    forwarder_wrote: bool = False
    # (#535) The forwarder is an agent and not the requester (the requester never sees their words or the header blocks above their own
    # block), and their words were kept as an internal note (a logged job's words are its notes instead, so not this).
    forwarder_agent: bool = False
    forwarder_noted: bool = False
    # (#558) The outer forwarder is not the requester (agent or not): the requester reads only their own block, never the forwarder's words,
    # signature or the header above it. False when the requester forwarded their own email.
    forwarder_relayed: bool = False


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
    chain, truncated = read_chain(subject, body)
    if not chain:
        return None
    parts = chain[0]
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
    return _decide_chain(session, forwarder, who, chain, truncated)


def _usable_address(session: Session, parts: ForwardParts) -> tuple[Optional[str], str]:
    """(a block sender's address, "") when the sender can be the requester or a follower, else (None, why not): unreadable, the support
    mailbox, the MSP or a never-follow address."""
    address, why = original_address(session, parts.from_text)
    if address is not None and (
        address == settings.graph_shared_mailbox.strip().lower() or is_msp(session, address) or is_listed(session, address)
    ):
        return None, "it is the support mailbox, the MSP or an address on the never-follow list"
    return address, why


def _own_lines(session: Session, address: str) -> tuple[str, ...]:
    """The name, job title and department the directory holds for this address: lines of theirs in their own words are signature."""
    try:
        who = people_directory.internal_person(session, address)
    except people_directory.DirectoryError:
        return ()
    return (who.name, who.job_title, who.department) if who is not None else ()


def _decide_chain(session: Session, forwarder: str, who, chain: list[ForwardParts], truncated: bool) -> ForwardDecision:
    """The owner's "look through agents" rules (#523). `chain` is the forwarded blocks from the outside in; the senders are
    forwarder (T0) then each block's sender (T1..Tn), and the words above block j were written by T(j-1).

    Walking from the outside: an agent's words never make them the requester (they are kept as an internal note, and the next
    sender is looked at); a sender who is not an agent and wrote nothing above the next block is passed through (they follow);
    one who wrote something is the requester and the next sender follows (the rule for a forward with words, unchanged); the
    last sender in the chain is the requester when nothing stopped the walk before (so for all agents, the innermost). Only the
    outermost forwarder follows among agents."""
    senders = [forwarder]
    judged: list = []  # the judged words above block j+1, written by senders[j], for each j walked
    notes_for: list[tuple[int, str]] = []  # (the index of the agent in `senders`, their words)
    agents: dict[int, object] = {}
    requester_at = -1
    follower_at: Optional[int] = None
    rule_four = False  # the requester wrote words above the next block, or stands in for an outside sender: `follower_at` follows
    words_agent: Optional[int] = None  # the innermost agent who wrote words, until the first non-agent sender is reached (A1)
    unsure: list[str] = []  # senders whose being inside could not be checked (the directory failed): treated as outside, the event says so

    def stop_at_agent(at: int) -> Optional[int]:
        """A1 (owner, 14 Dec 2026): the first non-agent sender, at `at`, is reached after an agent wrote words. Looking through agents
        reaches only people inside the organisation, so when that sender is outside the walk stops at the agent who wrote the words
        (today's forward-with-words rule) and this gives that agent's index; else None. Never for a `Resolved - <category>` forward:
        its requester is the original sender, inside or not."""
        nonlocal words_agent
        agent_at, words_agent = words_agent, None
        if agent_at is None:
            return None
        try:
            if people_directory.internal_person(session, senders[at]) is not None:
                return None
        except people_directory.DirectoryError:
            unsure.append(senders[at])
        if 0 in agents and judged[0].text and logged_resolved.read(session, agents[0], judged[0].text, "") is not None:
            return None
        return agent_at

    j = 0
    while True:
        if j == len(chain):
            requester_at = j
            if not logged_resolved.is_agent(identity.person_for_address(session, senders[j])):
                stop = stop_at_agent(j)
                if stop is not None:
                    requester_at, follower_at, rule_four = stop, j, True
            break
        address, why = _usable_address(session, chain[j])
        if address is None:
            return ForwardDecision(
                requester=forwarder, never_reply=True,
                detail=f"Forwarded by {forwarder}. The original sender could not be read ({why}), so the forwarder is the requester."
                + _chain_note(truncated),
            )
        if j == 0 and address in identity.addresses_of(session, forwarder):
            return ForwardDecision(requester=forwarder, never_reply=True)  # their own mail to themselves: nothing to change, but still no reply
        senders.append(address)
        sender_here = senders[j]
        # Lines the mail program or the writer's signature put above the block do not count as text (#359).
        if j == 0:
            own = (who.name, who.job_title, who.department)
        else:
            own = _own_lines(session, sender_here) if chain[j].above.strip() else ()
        words = judge_above(session, chain[j].above, own)
        judged.append(words)
        agent = identity.person_for_address(session, sender_here)
        if logged_resolved.is_agent(agent):
            agents[j] = agent
            if words.text:
                notes_for.append((j, words.text))
                words_agent = j
            j += 1
            continue
        stop = stop_at_agent(j)
        if stop is not None:
            requester_at, follower_at, rule_four = stop, j, True
            break
        if words.text:
            requester_at, rule_four = j, True
            break
        j += 1

    if rule_four and follower_at is None:
        follower_at = requester_at + 1
    block_at = max(requester_at, follower_at or 0, 1)  # the block whose sender and Sent time name "the same email" (#380)
    address = senders[block_at]
    parts = chain[block_at - 1]
    ignored_total = sum(w.ignored for w in judged)
    ignored = f" ({ignored_total} line{'s' if ignored_total != 1 else ''} treated as empty)" if ignored_total else ""
    fingerprint = fingerprint_of(address, parts)

    followers: list[str] = []
    if requester_at != 0:
        followers.append(forwarder)  # the outermost forwarder follows, agent or not
    for k in range(1, requester_at):
        if k not in agents:
            followers.append(senders[k])  # a non-agent who passed it on without words follows, as an empty forward's forwarder does
    if follower_at is not None and senders[follower_at] != senders[requester_at]:
        followers.append(senders[follower_at])
    followers = [f for f in dict.fromkeys(followers) if f != senders[requester_at]]

    first_words = judged[0].text
    logged = logged_resolved.read(session, agents[0], first_words, parts.sent) if 0 in agents and first_words else None
    # The outermost agent's own words become the logged job's notes when it is one; every other agent's are an internal note.
    notes = [
        ForwardNote(agent_name=agents[k].display_name or agents[k].email, text=text)
        for k, text in notes_for if not (k == 0 and logged is not None) and not (rule_four and k == requester_at)
    ]  # an agent who is the requester wrote a message, not a note
    chain_note = _chain_note(truncated)
    if logged is not None:
        # An agent logging a finished job: the requester is found by the chain rule and the agent follows, but unlike an empty forward it
        # never joins an open ticket (the same email forwarded twice makes two tickets). The event is written by `logged_resolved.apply`.
        extra = f"Passed through {', '.join(senders[1:requester_at])}." if requester_at > 1 else ""
        return ForwardDecision(
            requester=senders[requester_at], followers=followers, notes=notes, applied=True, never_reply=True, fingerprint=fingerprint,
            logged=logged, detail=" ".join(x for x in (ignored.strip(), extra, chain_note.strip()) if x),
            block_index=max(requester_at - 1, 0), forwarder_wrote=bool(first_words),
            forwarder_agent=0 in agents and requester_at != 0, forwarder_relayed=requester_at != 0,
        )
    passed = senders[1:requester_at] if requester_at > 1 else []
    head = f"Forwarded by {forwarder}"
    if passed:
        head += f", passed through {', '.join(passed)}"
    if rule_four:
        clause = f"; {senders[requester_at]} is the requester and {senders[follower_at]} follows"
        if requester_at == 0:
            head += " with a message"
        else:
            clause += f" ({senders[requester_at]} wrote a message above it)"
    else:
        clause = f"; {senders[requester_at]} is the requester"
    kept = ""
    if notes:
        kept = f" The words {', '.join(dict.fromkeys(n.agent_name for n in notes))} wrote above the forwarded mail are kept as an internal note."
    doubt = f" The directory could not be asked whether {', '.join(unsure)} is inside the organisation, so they were treated as outside." if unsure else ""
    return ForwardDecision(
        requester=senders[requester_at], followers=followers, notes=notes, applied=True, never_reply=True,
        empty=not any(w.text for w in judged), fingerprint=fingerprint,
        block_index=max(requester_at - 1, 0), forwarder_wrote=bool(first_words),
        forwarder_agent=0 in agents and requester_at != 0, forwarder_noted=0 in agents and requester_at != 0 and bool(first_words),
        forwarder_relayed=requester_at != 0,
        detail=f"{head}{clause}{ignored}.{kept}{doubt}{chain_note}",
    )


def _chain_note(truncated: bool) -> str:
    if not truncated:
        return ""
    return f" Only the first {MAX_CHAIN} forwarded messages in the chain were read; any deeper ones were not."
