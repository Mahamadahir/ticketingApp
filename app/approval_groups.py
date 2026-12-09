"""Approval groups (phase 4C-1): named sets of people who vote on requests.

A request type points at one group (app/request_types.py); when a request of that type is triaged,
the group's members become its voters (app/approvals.py). Admins manage groups under Admin >
Approval groups. A member needs an account (they sign in once first) and need not be an agent:
approvers are often managers. Groups are never deleted, so an approval keeps the group it was asked of.
"""

from typing import Optional

from sqlalchemy import func
from sqlalchemy.exc import IntegrityError
from sqlmodel import Session, select

from app import identity, people_directory
from app.followers import InvalidEmail, normalise_email
from app.models import ApprovalGroup, ApprovalGroupMember, RequestType, User

MAX_NAME_LENGTH = 100
MAX_NOTICE_LENGTH = 200


class ApprovalGroupError(ValueError):
    """A reason a group cannot be saved, worded for the admin."""


def _clean_name(name: str) -> str:
    name = (name or "").strip()
    if not name:
        raise ApprovalGroupError("A group needs a name")
    if len(name) > MAX_NAME_LENGTH:
        raise ApprovalGroupError(f"The name can be at most {MAX_NAME_LENGTH} characters")
    return name


def _name_taken(session: Session, name: str, except_id: Optional[int]) -> bool:
    query = select(ApprovalGroup.id).where(func.lower(ApprovalGroup.name) == name.lower())
    if except_id is not None:
        query = query.where(ApprovalGroup.id != except_id)
    return session.exec(query).first() is not None


def _flush(session: Session) -> None:
    """Writes now, so two admins using the same name or adding the same person at once get the
    friendly error (the database constraint is the last line of defence)."""
    try:
        session.flush()
    except IntegrityError:
        session.rollback()
        raise ApprovalGroupError("That was already done by someone else")


def create_group(session: Session, name: str) -> ApprovalGroup:
    name = _clean_name(name)
    if _name_taken(session, name, None):
        raise ApprovalGroupError("There is already an approval group with that name")
    group = ApprovalGroup(name=name)
    session.add(group)
    _flush(session)
    return group


def rename_group(session: Session, group: ApprovalGroup, name: str) -> ApprovalGroup:
    name = _clean_name(name)
    if _name_taken(session, name, group.id):
        raise ApprovalGroupError("There is already an approval group with that name")
    group.name = name
    session.add(group)
    _flush(session)
    return group


def set_notice(session: Session, group: ApprovalGroup, notice: Optional[str]) -> ApprovalGroup:
    """The sentence the New request form shows for a kind this group approves; blank restores the default wording."""
    notice = (notice or "").strip()
    if len(notice) > MAX_NOTICE_LENGTH:
        raise ApprovalGroupError(f"The notice can be at most {MAX_NOTICE_LENGTH} characters")
    group.request_notice = notice or None
    session.add(group)
    session.flush()
    return group


def set_pauses_sla(session: Session, group: ApprovalGroup, pauses: bool) -> ApprovalGroup:
    """Whether the SLA clock stops while a request waits for this group (#421). Only rounds that start later copy it:
    a request already waiting keeps the switch it started with."""
    group.pauses_sla = pauses
    session.add(group)
    session.flush()
    return group


def all_groups(session: Session) -> list[ApprovalGroup]:
    return list(session.exec(select(ApprovalGroup).order_by(func.lower(ApprovalGroup.name))).all())


def members_of(session: Session, group_id: Optional[int], active_only: bool = False) -> list[User]:
    """The group's members. `active_only` leaves out inactive accounts (app/entra_check.py): the voters
    an approval counts, and the people a request type needs. The admin page lists everyone."""
    if group_id is None:
        return []
    query = (
        select(User)
        .join(ApprovalGroupMember, ApprovalGroupMember.user_id == User.id)
        .where(ApprovalGroupMember.group_id == group_id)
        .order_by(User.email)
    )
    if active_only:
        query = query.where(User.is_active)
    return list(session.exec(query).all())


def is_member(session: Session, group_id: int, user_id: int) -> bool:
    return session.exec(
        select(ApprovalGroupMember.id).where(
            ApprovalGroupMember.group_id == group_id, ApprovalGroupMember.user_id == user_id
        )
    ).first() is not None


def add_member(session: Session, group: ApprovalGroup, email: str) -> User:
    """Adds the person with this address. They must already have an account, so a typo cannot
    silently leave a request without its voter."""
    try:
        email = normalise_email(email)
    except InvalidEmail:
        raise ApprovalGroupError(f"{(email or '').strip()} is not a valid email address")
    user = identity.person_for_address(session, email)  # a linked address is the main person
    if user is None:
        raise ApprovalGroupError(f"{email} has no account yet: pick them from the directory, or they need to sign in once first")
    return _add(session, group, user, email)


def _add(session: Session, group: ApprovalGroup, user: User, named: Optional[str] = None) -> User:
    """The rules for any member, however they were found: active, not a break-glass account, not already in. `named` is the
    address the admin typed, used in the messages (it may be a linked address of `user`)."""
    who = named if named and named.lower() != user.email.lower() else user.email
    if user.is_break_glass:
        raise ApprovalGroupError(f"{who} is a break-glass account, so cannot be an approver")
    if not user.is_active:
        raise ApprovalGroupError(f"{who} is inactive, so cannot be an approver")
    if is_member(session, group.id, user.id):
        raise ApprovalGroupError(f"{who} is already in this group" + (f" (as {user.email})" if who != user.email else ""))
    session.add(ApprovalGroupMember(group_id=group.id, user_id=user.id))
    _flush(session)
    return user


def add_member_from_directory(session: Session, group: ApprovalGroup, admin: User, object_id: str) -> tuple[User, bool]:
    """Adds anyone in the directory (#497) and says whether an account was created for them. The object id the picker posted is
    fetched again (`people_directory.resolve`; the displayed name is never trusted). A person with no account gets one now from
    the directory's id, name and address through the same function a first sign-in uses (`identity.user_for_directory_person`),
    so their later sign-in finds this account on the object id and makes no second one. Does not commit."""
    try:
        person = people_directory.resolve(session, admin, object_id, exclude_self=False, use_blocklist=False)
    except people_directory.DirectoryError as problem:
        raise ApprovalGroupError(str(problem))
    created = False
    if person.object_id.startswith(people_directory.LOCAL_PREFIX):  # the stand-in directory used with Graph off: an account already
        user = session.get(User, int(person.object_id[len(people_directory.LOCAL_PREFIX):]))
        user = (identity.merged_into(session, user) or user) if user is not None else None
    else:
        try:
            user, created = identity.user_for_directory_person(
                session, person.object_id, person.mail, person.name, admin_email=admin.email
            )
        except identity.SsoRefused as refused:
            raise ApprovalGroupError(refused.message)
    if user is None:
        raise ApprovalGroupError("That person could not be found. Search again and choose them from the list.")
    return _add(session, group, user), created


def remove_member(session: Session, group: ApprovalGroup, user_id: int) -> User:
    """Takes someone out. They stay a voter on approvals already asked (the number of voters is fixed
    then) but can no longer answer them; a super admin can waive a request that can never be decided."""
    user = session.get(User, user_id)
    row = None
    if user is not None:
        session.exec(select(ApprovalGroup.id).where(ApprovalGroup.id == group.id).with_for_update()).first()
        row = session.exec(
            select(ApprovalGroupMember).where(
                ApprovalGroupMember.group_id == group.id, ApprovalGroupMember.user_id == user_id
            )
        ).first()
    if row is None or user is None:
        raise ApprovalGroupError("That person is not in this group")
    in_use = group_is_used_by_active_type(session, group.id)
    if in_use and len(members_of(session, group.id)) == 1:
        raise ApprovalGroupError(f"{in_use} is available on the request form and uses this group: it cannot be left empty")
    session.delete(row)
    session.flush()
    return user


def group_is_used_by_active_type(session: Session, group_id: int) -> Optional[str]:
    """The name of an active request type that uses the group, or None."""
    return session.exec(
        select(RequestType.name).where(RequestType.approval_group_id == group_id, RequestType.is_active).limit(1)
    ).first()


def types_using(session: Session, group_id: int) -> list[RequestType]:
    return list(
        session.exec(
            select(RequestType).where(RequestType.approval_group_id == group_id).order_by(func.lower(RequestType.name))
        ).all()
    )
