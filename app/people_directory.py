"""The people picker's directory (#309): who a person may choose as the other person of a mailbox change.

Two jobs. `search` answers the picker as the person types (GET /portal/people): enabled member accounts that have a mail
address, by name or address, never the person themselves or an address on the `mailbox_target_blocklist` setting. `resolve`
is the rule: the form stores only an Entra object id, and on submit the server fetches that id again and refuses anyone who is
not found, disabled, a guest, without mail, the requester or on the blocklist. The picker is a convenience; `resolve` is the
check, so a doctored id gets nowhere.

With Graph configured the directory is Microsoft Entra ID (`app.graph_client`, `User.Read.All`). On the public app, which holds no Graph secret,
GRAPH_DIRECTORY_IDENTITY=managedIdentity lets directory reads (and only those) use the app's managed identity (#547). With Graph off (local
development, tests) a fake directory built from the local users stands in: an active person with an address, their object id
being their Entra id if they have one, else `local-<id>`.
"""

import logging
import re
from dataclasses import dataclass
from typing import Optional

from sqlalchemy import func, or_
from sqlmodel import Session, select

from app import identity
from app.config import settings
from app.followers import InvalidEmail, normalise_email
from app.models import LinkedIdentity, User
from app.settings_store import MAILBOX_TARGET_BLOCKLIST, get_setting

log = logging.getLogger("app.people")

MIN_QUERY_LENGTH = 2
MAX_RESULTS = 10
LOCAL_PREFIX = "local-"


class DirectoryError(ValueError):
    """The chosen person cannot be used, worded for the person filling in the form."""


class DirectoryUnavailable(DirectoryError):
    """The directory could not be asked (Graph down, throttled, a missing permission), as opposed to answering no."""


@dataclass(frozen=True)
class Person:
    object_id: str
    name: str
    mail: str
    job_title: str = ""
    department: str = ""


def blocklist(session: Session) -> set[str]:
    out = set()
    if settings.graph_shared_mailbox.strip():
        out.add(settings.graph_shared_mailbox.strip().lower())  # the app's own mailbox is never somewhere to send a person's mail
    for part in re.split(r"[,;\s]+", get_setting(session, MAILBOX_TARGET_BLOCKLIST)):
        try:
            out.add(normalise_email(part))
        except InvalidEmail:
            continue
    return out


def _graph_on() -> bool:
    """Whether the directory can be asked: the Graph secret is set, or directory reads use the managed identity (#547)."""
    return settings.graph_configured or settings.graph_directory_by_identity


def directory_available() -> bool:
    """Whether there is a real directory to ask. For callers with no local stand-in (app/requester_profile.py)."""
    return _graph_on()


def _stand_in_allowed() -> None:
    """The local stand-in directory knows only existing accounts, so outside development it must never answer in Graph's place:
    a person with no account would come back as "not found". Raises DirectoryUnavailable there instead."""
    if not settings.is_dev:
        log.warning("the directory cannot be asked (no Graph secret and GRAPH_DIRECTORY_IDENTITY is not managedIdentity)")
        raise DirectoryUnavailable("The directory is not available just now.")


def _log_graph_failure(what: str, error: Exception) -> None:
    """Logs the status and the kind of error, not the text: an httpx error carries the URL, which holds a person's id or search term."""
    status = getattr(getattr(error, "response", None), "status_code", None)
    if status == 403 and settings.graph_directory_by_identity and not settings.graph_configured:
        log.warning("%s failed: Graph refused it (403). The app's managed identity is probably missing the User.Read.All grant, or holds "
                    "a token from before it was made (restart the revision)", what)
    else:
        log.warning("%s failed: %s%s", what, type(error).__name__, f" (HTTP {status})" if status else "")


def _raw_from_user(user: User) -> dict:
    return {
        "id": user.entra_object_id or f"{LOCAL_PREFIX}{user.id}", "displayName": user.display_name, "mail": user.email,
        "jobTitle": "", "department": "", "accountEnabled": bool(user.is_active), "userType": "Member",
    }


def _refusal(raw: dict) -> Optional[str]:
    """Why a directory entry cannot be chosen, or None. The same test for what the picker lists and what a submit accepts."""
    if raw.get("accountEnabled") is not True:
        return "That person's account is switched off, so mail cannot go to them. Choose someone else."
    if str(raw.get("userType") or "").strip().lower() == "guest":  # a blank or missing userType is a member (older accounts have none)
        return "Mail can only go to people inside the organisation. Choose someone else."
    if not (raw.get("mail") or "").strip():
        return "That person has no mailbox to send mail to. Choose someone else."
    return None


def _person(raw: dict) -> Person:
    return Person(
        object_id=str(raw["id"]).lower(), name=(raw.get("displayName") or raw.get("mail") or "").strip(),
        mail=raw["mail"].strip().lower(), job_title=(raw.get("jobTitle") or "").strip(), department=(raw.get("department") or "").strip(),
    )


def _is_self(session: Session, user: User, person: Person) -> bool:
    return person.mail in identity.requester_emails(user) or (
        user.entra_object_id is not None and person.object_id == user.entra_object_id.lower()
    )


def _local_search(session: Session, text: str) -> list[dict]:
    like = f"%{text.lower()}%"
    users = session.exec(
        select(User)
        .where(User.is_active, User.is_break_glass.is_(False), or_(func.lower(User.display_name).like(like), func.lower(User.email).like(like)))
        .order_by(User.display_name)
        .limit(50)
    ).all()
    return [_raw_from_user(u) for u in users]


def search(
    session: Session, user: User, text: str, *, exclude_self: bool = True, use_blocklist: bool = True,
) -> list[Person]:
    """At most MAX_RESULTS people who could be chosen, matching `text` (at least MIN_QUERY_LENGTH characters, else none). Raises
    DirectoryError when the directory could not be asked. The mailbox picker keeps the two exclusions (the person themselves,
    the `mailbox_target_blocklist`); the agent's End user picker (#279) turns both off, since neither is about a requester."""
    text = (text or "").strip()
    if len(text) < MIN_QUERY_LENGTH:
        return []
    if _graph_on():
        from app.graph_client import graph_client  # resolved now, so tests can swap the methods

        try:
            rows = graph_client.search_users(text)
        except Exception as error:  # the network, a throttle, a missing permission: the picker says so, the log has the detail
            _log_graph_failure("people search", error)
            raise DirectoryUnavailable("The directory could not be searched just now. Try again in a minute.")
    else:
        _stand_in_allowed()
        rows = _local_search(session, text)
    blocked = blocklist(session) if use_blocklist else set()
    found: list[Person] = []
    for raw in rows:
        if not raw.get("id") or _refusal(raw) is not None:
            continue
        person = _person(raw)
        if person.mail in blocked or (exclude_self and _is_self(session, user, person)):
            continue
        found.append(person)
        if len(found) == MAX_RESULTS:
            break
    return found


def resolve(session: Session, user: User, object_id: str, *, exclude_self: bool = True, use_blocklist: bool = True) -> Person:
    """The person with this object id, fetched again now, or DirectoryError saying why they cannot be chosen. The same two
    exclusions as `search`, switched off together with it."""
    object_id = (object_id or "").strip().lower()
    if not object_id:
        raise DirectoryError("Choose who to forward your mail to")
    if _graph_on():
        from app.graph_client import graph_client

        try:
            raw = graph_client.get_user(object_id)
        except Exception as error:
            _log_graph_failure("people lookup", error)
            raise DirectoryUnavailable("We could not check that person just now. Try again in a minute.")
    else:
        _stand_in_allowed()
        if object_id.startswith(LOCAL_PREFIX) and object_id[len(LOCAL_PREFIX):].isdigit():
            found = session.get(User, int(object_id[len(LOCAL_PREFIX):]))
        else:
            found = session.exec(select(User).where(func.lower(User.entra_object_id) == object_id)).first()
        raw = _raw_from_user(found) if found is not None and not found.is_break_glass else None
    if raw is None or str(raw.get("id") or "").lower() != object_id:  # Graph also reads a sign-in name here: only an id will do
        raise DirectoryError("That person could not be found. Search again and choose them from the list.")
    reason = _refusal(raw)
    if reason is not None:
        raise DirectoryError(reason)
    person = _person(raw)
    if exclude_self and _is_self(session, user, person):
        raise DirectoryError("You cannot send your mail to yourself. Choose someone else.")
    if use_blocklist and person.mail in blocklist(session):
        raise DirectoryError("Mail cannot be sent to that address. Choose someone else.")
    return person


def _rows_for(session: Session, text: str, timeout: Optional[float] = None) -> list[dict]:
    """Directory rows matching `text` (name or address), from Graph or the local stand-in. DirectoryError when Graph fails."""
    if _graph_on():
        from app.graph_client import graph_client

        try:
            return list(graph_client.search_users(text) if timeout is None else graph_client.search_users(text, timeout=timeout))
        except Exception as error:
            _log_graph_failure("people lookup", error)
            raise DirectoryUnavailable("The directory could not be searched just now.")
    _stand_in_allowed()
    return _local_search(session, text)


def internal_person(
    session: Session, address: str, *, timeout: Optional[float] = None, release_connection: bool = False,
) -> Optional[Person]:
    """The enabled member account with a mailbox that owns this address (the picker's own test, `_refusal`: a guest, a disabled
    account and an outside address are not), or None. Every address of the person counts, so a linked address is as good as
    their main one (app/identity.py). The Person carries the directory's name, job title and department. Raises DirectoryError
    when the directory could not be asked. A page that must not wait passes a short `timeout` for each Graph call, and
    `release_connection` to end the (read-only) transaction before the first one, so a slow Graph holds no database connection."""
    candidates = sorted(identity.addresses_of(session, address))
    if release_connection:
        session.commit()
    for candidate in candidates:
        for raw in (_rows_for(session, candidate) if timeout is None else _rows_for(session, candidate, timeout)):
            if raw.get("id") and _refusal(raw) is None and (raw.get("mail") or "").strip().lower() == candidate:
                return _person(raw)
    return None


def is_internal(session: Session, address: str) -> bool:
    """Whether this address belongs to an internal person (`internal_person`). Raises DirectoryError like it."""
    return internal_person(session, address) is not None


def people_named(session: Session, name: str) -> list[Person]:
    """Enabled members whose display name is exactly `name` (any case), for reading a forward that shows a name and no
    address. The caller uses the answer only when it holds one person. Raises DirectoryError when the directory could not be
    asked."""
    wanted = " ".join((name or "").lower().split())
    if len(wanted) < MIN_QUERY_LENGTH:
        return []
    found: dict[str, Person] = {}
    for raw in _rows_for(session, wanted):
        if not raw.get("id") or _refusal(raw) is not None:
            continue
        if " ".join((raw.get("displayName") or "").lower().split()) == wanted:
            person = _person(raw)
            found[person.mail] = person
    return list(found.values())


def local_search(session: Session, text: str) -> list[Person]:
    """The `local` mode of the shared people picker (#497): people who already have an account in this app, by name or address,
    at most MAX_RESULTS, at least MIN_QUERY_LENGTH characters. Nothing is asked of Graph. Inactive accounts are listed (marked in
    `job_title`) because an old account is often what an admin wants to link; break-glass accounts never are; a person merged
    into another account is not offered twice. The object id is `local-<id>`, the stand-in `resolve` also reads."""
    text = (text or "").strip()
    if len(text) < MIN_QUERY_LENGTH:
        return []
    like = f"%{text.lower()}%"
    users = session.exec(
        select(User)
        .where(
            User.is_break_glass.is_(False),
            User.id.not_in(select(LinkedIdentity.secondary_user_id).where(
                LinkedIdentity.status == identity.LINK_ACTIVE, LinkedIdentity.secondary_user_id.is_not(None))),
            or_(func.lower(User.display_name).like(like), func.lower(User.email).like(like)),
        )
        .order_by(User.display_name, User.email)
        .limit(MAX_RESULTS)
    ).all()
    return [
        Person(object_id=u.entra_object_id or f"{LOCAL_PREFIX}{u.id}", name=(u.display_name or u.email).strip(), mail=u.email.strip().lower(),
               job_title="" if u.is_active else "Inactive account")
        for u in users
    ]

