"""The address behind a choice made in the shared people picker (#498).

A form that uses the picker posts the typed address and, when a directory person was chosen, their object id. The id is fetched
again here (`people_directory.resolve`) and the person's mail address is used, never what the text field says: so a doctored id
gets nowhere, and a doctored text field next to a real id changes nothing. With no id the typed address is used as it always was
(an outside address, or the plain email field without scripts). The caller applies its own rules to the address (never-follow,
the follower limit, who may do it).
"""

from typing import Optional

from sqlmodel import Session

from app import people_directory
from app.models import User


class PickRefused(ValueError):
    """The chosen person could not be used; the message says why, for the person who chose."""


def address_for_pick(session: Session, user: User, object_id: Optional[str], typed: Optional[str]) -> str:
    """The address to use: the resolved person's mail when `object_id` is posted, else `typed` as it stands. Raises PickRefused."""
    if (object_id or "").strip():
        try:
            person = people_directory.resolve(session, user, object_id, exclude_self=False, use_blocklist=False)
        except people_directory.DirectoryError as problem:
            raise PickRefused(str(problem))
        return person.mail
    return typed or ""
