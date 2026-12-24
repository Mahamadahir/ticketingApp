"""The requester's Entra details in the ticket page's End user box, and Call user (issue #250).

Looked up from Graph when an agent opens the ticket, and **never stored**: no column, no log line, no audit entry. All that is
kept is a small in-memory cache per process, for CACHE_SECONDS, at most CACHE_SIZE people. The stored `User.job_title` (email
signatures) is a different thing and is not touched. No mobile number is asked for or shown.

Who is found: by the person's Entra object id where the app knows it, else by address through app/people_directory.py. An
address that is not an internal person's (outside sender, guest) and an anonymised requester give None. A directory that is
off, slow or refusing raises DirectoryUnavailable. Who may see the details or record a call is decided by the route through
app/visibility.py, never here.
"""

import logging
import re
import threading
import time
from collections import OrderedDict
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Optional
from urllib.parse import quote

from sqlmodel import Session, select

from app import people_directory
from app.identity import person_for_address
from app.models import Ticket, TicketEvent, User
from app.people_directory import DirectoryUnavailable
from app.person_data import is_placeholder_address
from app.ticket_service import record_event

log = logging.getLogger("app.people")

LOOKUP_TIMEOUT = 4  # seconds for each Graph call: the box falls back rather than wait
CACHE_SECONDS = 10 * 60
CACHE_SIZE = 500
DOUBLE_CLICK_SECONDS = 10  # a second click by the same agent within this is the same attempt

EVENT_TEAMS_CALL = "teams_call_started"
EVENT_PHONE_CALL = "phone_call_started"
CALL_EVENTS = {"teams": EVENT_TEAMS_CALL, "phone": EVENT_PHONE_CALL}
CALL_WORDING = {EVENT_TEAMS_CALL: "Started a Teams call to the requester", EVENT_PHONE_CALL: "Started a phone call to the requester"}


@dataclass(frozen=True)
class Phone:
    shown: str
    href: str  # tel:...


@dataclass(frozen=True)
class Profile:
    job_title: str
    department: str
    office: str
    phones: tuple[Phone, ...]
    teams_url: str  # "" unless the account is enabled: only then is there anyone to call

    @property
    def fields(self) -> list[tuple[str, str]]:
        """The filled-in text fields, as (label, value)."""
        pairs = [("Job title", self.job_title), ("Department", self.department), ("Office", self.office)]
        return [(label, value) for label, value in pairs if value]


_cache: "OrderedDict[tuple[str, str], tuple[float, Optional[Profile]]]" = OrderedDict()
_cache_lock = threading.Lock()


def clear_cache() -> None:
    with _cache_lock:
        _cache.clear()


def _cached(key) -> tuple[bool, Optional[Profile]]:
    with _cache_lock:
        entry = _cache.get(key)
        if entry is None:
            return False, None
        if time.monotonic() >= entry[0]:
            del _cache[key]
            return False, None
        return True, entry[1]


def _remember(key, profile: Optional[Profile]) -> None:
    with _cache_lock:
        _cache[key] = (time.monotonic() + CACHE_SECONDS, profile)
        _cache.move_to_end(key)
        while len(_cache) > CACHE_SIZE:
            _cache.popitem(last=False)


def _tel(number: str) -> str:
    """The number as a tel: link: digits, with a leading + for an international number (written "+44", "(+44)" or "0044"),
    without the "(0)" that follows a country code, and without a trailing extension."""
    number = re.split(r"[A-Za-z;,#]", number, maxsplit=1)[0]
    start = number.lstrip("( ")
    international = start.startswith(("+", "00"))
    if international:
        number = start.replace("(0)", "")
    digits = re.sub(r"\D", "", number)
    if international and not start.startswith("+"):
        digits = digits[2:]
    return f"tel:{'+' if international else ''}{digits}" if digits else ""


def _profile(raw: dict) -> Optional[Profile]:
    """What the box shows of a Graph user, or None for a guest (an outside person, whatever the directory holds)."""
    if str(raw.get("userType") or "").strip().lower() == "guest":
        return None

    def text(key: str) -> str:
        return (raw.get(key) or "").strip()

    numbers = (str(n or "").strip() for n in raw.get("businessPhones") or [])
    phones = tuple(Phone(shown=number, href=_tel(number)) for number in numbers if number)
    upn = text("userPrincipalName")
    can_be_called = raw.get("accountEnabled") is True and upn
    return Profile(
        job_title=text("jobTitle"), department=text("department"), office=text("officeLocation"), phones=phones,
        teams_url=f"https://teams.microsoft.com/l/call/0/0?users={quote(upn, safe='')}" if can_be_called else "",
    )


def lookup(session: Session, address: str) -> Optional[Profile]:
    """The details of the requester with this address, None when there are none to show (not an internal person, or
    anonymised: then Graph is not asked). DirectoryUnavailable when the directory could not be asked. Commits `session`
    (which must hold no changes) before calling Graph, so a slow Graph holds no database connection."""
    address = (address or "").strip().lower()
    if not address or is_placeholder_address(address):
        return None
    if not people_directory.directory_available():
        raise DirectoryUnavailable("The directory is not available just now.")
    person = person_for_address(session, address)
    oid = (person.entra_object_id or "").strip().lower() if person is not None else ""
    key = ("oid", oid) if oid else ("address", address)
    found, profile = _cached(key)
    if found:
        return profile
    if oid:
        session.commit()
    else:
        match = people_directory.internal_person(session, address, timeout=LOOKUP_TIMEOUT, release_connection=True)
        oid = match.object_id if match is not None else ""
    profile = None
    if oid:
        from app.graph_client import graph_client  # resolved now, so tests can swap the methods

        try:
            raw = graph_client.user_profile(oid, LOOKUP_TIMEOUT)
            profile = _profile(raw) if raw is not None else None
        except Exception as error:  # the network, a throttle, a missing permission, an answer that is not what Graph documents
            status = getattr(getattr(error, "response", None), "status_code", None)
            # The kind of error only: its text holds the URL, which holds the person's id.
            log.warning("requester details lookup failed: %s%s", type(error).__name__, f" (HTTP {status})" if status else "")
            raise DirectoryUnavailable("The directory could not be asked just now.")
    _remember(key, profile)
    return profile


def record_call(session: Session, ticket: Ticket, actor: User, kind: str) -> None:
    """Records "Started a ... call to the requester" (`kind` is teams or phone), once for a double click. The caller has
    checked access; does not commit. No number and nothing from the directory goes into the event."""
    event_type = CALL_EVENTS[kind]
    session.refresh(ticket, with_for_update=True)  # the two requests of a double click queue here
    since = datetime.now(timezone.utc) - timedelta(seconds=DOUBLE_CLICK_SECONDS)
    again = session.exec(
        select(TicketEvent.id).where(
            TicketEvent.ticket_id == ticket.id, TicketEvent.event_type == event_type, TicketEvent.actor_email == actor.email,
            TicketEvent.created_at >= since,
        )
    ).first()
    if again is None:
        record_event(session, ticket, event_type, actor.email)
