"""The request catalogue (phase 1H): the kinds of service request people can raise, and who
approves each. Admins manage it; the request form lists the active types.

A type points at one approval group (app/approval_groups.py) and carries the two percentages that
settle a request (app/approvals.py): how much of the group must approve for it to pass, and how much
must decline for it to fail. An active type must have a group with at least one member.

A type can also carry defaults: a team, a category, an impact and an urgency (#133). The admin gives them the same
checks as triage (an active category that belongs to the team). With all four set, a portal request of the type
triages itself when raised (`self_triage`); with some set they only prefill the triage form.
"""

from dataclasses import dataclass
from typing import Optional

from sqlalchemy import func
from sqlalchemy.exc import IntegrityError
from sqlmodel import Session, select

from app.approval_groups import members_of
from app.approvals import PercentError, check_percentages
from app.audit import log_action
from app.categories import is_selectable, path_of, team_id_for
from app.mailbox_executor import is_enabled as mailbox_changes_enabled
from app.models import MAILBOX_KINDS, ApprovalGroup, Category, RequestType, Team, Ticket, TicketSource, TicketType
from app.request_icons import DEFAULT_ICON, ICONS, PROBLEM_ICON, icon_path
from app.request_questions import missing_required
from app.sla import Level
from app.triage import triage_ticket

MAX_NAME_LENGTH = 100

DEFAULT_APPROVAL_NOTICE = "This needs approval before we start."

# The first card of the New request page and the first tile on My requests: the plain problem report (an incident), which
# is not a request type.
PROBLEM_TITLE = "Something is not working"
PROBLEM_TEXT = "A fault with your laptop, an app, printing or the network."
MAX_DESCRIPTION_LENGTH = 1000


class RequestTypeError(ValueError):
    """A reason a request type cannot be saved, worded for the admin."""


def _clean(name: str, description: str) -> tuple[str, str]:
    name, description = (name or "").strip(), (description or "").strip()
    if not name:
        raise RequestTypeError("A request type needs a name")
    if len(name) > MAX_NAME_LENGTH:
        raise RequestTypeError(f"The name can be at most {MAX_NAME_LENGTH} characters")
    if len(description) > MAX_DESCRIPTION_LENGTH:
        raise RequestTypeError(f"The description can be at most {MAX_DESCRIPTION_LENGTH} characters")
    return name, description


def _clean_icon(icon: Optional[str]) -> Optional[str]:
    icon = (icon or "").strip() or None
    if icon is not None and icon not in ICONS:
        raise RequestTypeError("Choose an icon from the list")
    return icon


def _name_taken(session: Session, name: str, except_id: Optional[int]) -> bool:
    query = select(RequestType.id).where(func.lower(RequestType.name) == name.lower())
    if except_id is not None:
        query = query.where(RequestType.id != except_id)
    return session.exec(query).first() is not None


def _checked(session: Session, group_id: Optional[int], pass_percent: int, is_active: bool, mailbox_action: Optional[str] = None) -> None:
    if group_id is not None and session.get(ApprovalGroup, group_id) is None:
        raise RequestTypeError("That approval group does not exist")
    try:
        check_percentages(pass_percent)
    except PercentError as error:
        raise RequestTypeError(str(error))
    if mailbox_action and group_id is None:
        return  # a mailbox type may have no group: only the person's own mailbox is offered then (`offers_someone_elses`)
    if is_active and not members_of(session, group_id, active_only=True):
        raise RequestTypeError(
            "An active request type needs an approval group with at least one member (switch it off to save it without one)"
        )


MAX_LEAD_DAYS = 365

# The mailbox actions that have a portal form so far (#309: forwarding; #310: Full access and Send As, which open the one "give someone access" form). A type with
# another action can be saved but is not offered to anyone yet.
PORTAL_MAILBOX_ACTIONS = ("forwarding", "full_access", "send_as")
MAILBOX_ACTION_LABELS = {
    "forwarding": "Forward the person's own mail",
    "full_access": "Full access to a mailbox",
    "send_as": "Send as",
}


def _clean_mailbox_action(value: Optional[str]) -> Optional[str]:
    value = (value or "").strip() or None
    if value is not None and value not in MAILBOX_KINDS:
        raise RequestTypeError("Choose a mailbox action from the list")
    return value


@dataclass(frozen=True)
class TypeDefaults:
    """What an admin chose for a type's defaults (all optional)."""

    team_id: Optional[int] = None
    category_id: Optional[int] = None
    impact: Optional[str] = None
    urgency: Optional[str] = None


def _check_defaults(session: Session, defaults: TypeDefaults) -> None:
    """The same checks as triage: the team exists, the category is in use (and so is its parent) and, with both
    chosen, the category belongs to that team; impact and urgency are real levels."""
    team = session.get(Team, defaults.team_id) if defaults.team_id is not None else None
    if defaults.team_id is not None and team is None:
        raise RequestTypeError("That team does not exist")
    category = session.get(Category, defaults.category_id) if defaults.category_id is not None else None
    if defaults.category_id is not None:
        if category is None or not is_selectable(session, category):
            raise RequestTypeError("That category is no longer in use")
        category_team = team_id_for(session, category)
        if category_team is None:
            raise RequestTypeError(
                "That category has no team yet. Ask a super admin to give it one "
                "(for 'Other', set a default triage team under Settings)."
            )
        if team is not None and category_team != team.id:
            raise RequestTypeError(f"That category belongs to a different team than {team.name}")
    for value, label in ((defaults.impact, "impact"), (defaults.urgency, "urgency")):
        if value is not None and value not in {level.value for level in Level}:
            raise RequestTypeError(f"Choose the {label} from the list")


def _mailbox_defaults(action: Optional[str], defaults: TypeDefaults) -> TypeDefaults:
    """A mailbox action type with a blank impact or urgency gets Low for it (#325): impact times urgency sets the priority and SLA,
    and a mailbox change is routine. The team and category are the admin's choice and are never guessed."""
    if not action or (defaults.impact is not None and defaults.urgency is not None):
        return defaults
    return TypeDefaults(defaults.team_id, defaults.category_id, defaults.impact or Level.LOW.value, defaults.urgency or Level.LOW.value)


def offers_someone_elses(request_type: RequestType) -> bool:
    """Whether the portal form of this mailbox type offers "Someone else's" mailbox (#311): only a type with an approval group, because
    a request for someone else's mailbox is approved by the owner or by an IT approver from that group. Requests for the person's own
    mailbox need no approval whatever the type has."""
    return bool(request_type.mailbox_action) and request_type.approval_group_id is not None


def _check_mailbox_action(action: Optional[str], group_id: Optional[int], defaults: TypeDefaults, is_active: bool = True) -> None:
    """A type that makes a mailbox change is raised by the portal form with no one to triage it, so it must triage itself: to be
    offered (active) all four defaults. An inactive one may still lack its team and category (the seeded types wait like that until
    an admin sets them). It may have an approval group (#311), which then only applies to requests about SOMEONE ELSE'S mailbox: the
    person's own mailbox needs no approval."""
    if not action:
        return
    if is_active and None in (defaults.team_id, defaults.category_id, defaults.impact, defaults.urgency):
        raise RequestTypeError(
            "A request type with a mailbox action must triage itself: choose its default team, category, impact and urgency"
        )


def self_triage_defaults(session: Session, request_type: RequestType) -> Optional[Category]:
    """The category a portal request of this type is triaged into by itself, or None when the type's defaults are
    not all set or no longer hold (the category was switched off, or moved to another team): such a request
    waits in New for an agent, as it always did."""
    if None in (
        request_type.default_team_id, request_type.default_category_id,
        request_type.default_impact, request_type.default_urgency,
    ):
        return None
    try:
        defaults = TypeDefaults(
            request_type.default_team_id, request_type.default_category_id,
            request_type.default_impact, request_type.default_urgency,
        )
        _check_defaults(session, defaults)
    except RequestTypeError:
        return None
    return session.get(Category, request_type.default_category_id)


def self_triage(session: Session, ticket: Ticket, request_type: RequestType) -> bool:
    """Triages a just-raised portal request through the real `triage_ticket` with the system as the actor, when its
    type's defaults are all set: the type becomes Service Request, the type's team (through its category) and
    priority apply, the SLA starts, and approvals start as for an agent's triage (Awaiting approval with a group,
    else Open unassigned in the team queue). Returns whether it did. Only when the type's required form questions
    are answered (app/request_questions.py). An email- or Teams-raised ticket never comes
    here. Records the triaged event (naming the type) and a `triaged_automatically` audit entry. Does not commit."""
    if ticket.triaged_at is not None or ticket.source != TicketSource.PORTAL:
        return False
    category = self_triage_defaults(session, request_type)
    if category is None:
        return False
    if missing_required(session, ticket):
        # Cannot happen from the portal form, which enforces them; a request without its answers waits for an agent.
        return False
    triage_ticket(
        session, ticket, None, ticket_type=TicketType.SERVICE_REQUEST, category=category,
        impact=Level(request_type.default_impact), urgency=Level(request_type.default_urgency),
        request_type=request_type, automatic_from=request_type,
    )
    log_action(
        session, "system", "ticket", ticket.id, "triaged_automatically",
        f"{request_type.name}: {path_of(session, category)}",
    )
    # No agent step: everything the rules produce is made (now, or once approved). Imported here because
    # app.subrequests builds on the splitting machinery, which builds on app.triage.
    from app.subrequests import after_triage

    after_triage(session, ticket, None)
    return True


def _check_days(*counts: Optional[int]) -> None:
    for count in counts:
        if count is not None and not 0 <= count <= MAX_LEAD_DAYS:
            raise RequestTypeError(f"A number of days must be from 0 to {MAX_LEAD_DAYS}, or blank to use the setting")


MAX_FIRST_RESPONSE_MINUTES = 525600
MAX_FULFILMENT_DAYS = 3650


def _check_targets(first_response_minutes: Optional[int], fulfilment_days: Optional[int]) -> None:
    """The kind's own SLA targets (#420): blank uses the Service level settings."""
    if first_response_minutes is not None and not 1 <= first_response_minutes <= MAX_FIRST_RESPONSE_MINUTES:
        raise RequestTypeError(f"The first response target must be a whole number of minutes from 1 to {MAX_FIRST_RESPONSE_MINUTES}, or blank to use the setting")
    if fulfilment_days is not None and not 1 <= fulfilment_days <= MAX_FULFILMENT_DAYS:
        raise RequestTypeError(f"The fulfilment target must be a whole number of days from 1 to {MAX_FULFILMENT_DAYS}, or blank to use the setting")


def _flush(session: Session) -> None:
    """Writes now, so two admins saving the same name at once get the friendly error
    (the database index is the last line of defence) rather than a server error."""
    try:
        session.flush()
    except IntegrityError:
        session.rollback()
        raise RequestTypeError("There is already a request type with that name")


def create_request_type(
    session: Session, name: str, description: str, group_id: Optional[int],
    pass_percent: int, is_active: bool = True, offers_required_by: bool = False,
    due_days_before: Optional[int] = None, queue_lead_days: Optional[int] = None,
    defaults: Optional[TypeDefaults] = None, subrequests_need_own_approval: bool = False,
    approvers_may_self_approve: bool = False, is_featured: bool = False, icon: Optional[str] = None,
    mailbox_action: Optional[str] = None, any_one_approver: bool = False,
    first_response_minutes: Optional[int] = None, fulfilment_days: Optional[int] = None,
) -> RequestType:
    name, description = _clean(name, description)
    _check_targets(first_response_minutes, fulfilment_days)
    icon = _clean_icon(icon)
    mailbox_action = _clean_mailbox_action(mailbox_action)
    _check_days(due_days_before, queue_lead_days)
    defaults = defaults or TypeDefaults()
    defaults = _mailbox_defaults(mailbox_action, defaults)
    _check_defaults(session, defaults)
    _check_mailbox_action(mailbox_action, group_id, defaults, is_active)
    if _name_taken(session, name, None):
        raise RequestTypeError("There is already a request type with that name")
    _checked(session, group_id, pass_percent, is_active, mailbox_action)
    request_type = RequestType(
        name=name, description=description, is_active=is_active, approval_group_id=group_id,
        pass_percent=pass_percent, offers_required_by=offers_required_by,
        due_days_before=due_days_before, queue_lead_days=queue_lead_days,
        default_team_id=defaults.team_id, default_category_id=defaults.category_id,
        default_impact=defaults.impact, default_urgency=defaults.urgency,
        subrequests_need_own_approval=subrequests_need_own_approval, approvers_may_self_approve=approvers_may_self_approve,
        is_featured=is_featured, icon=icon, mailbox_action=mailbox_action, any_one_approver=any_one_approver,
        first_response_minutes=first_response_minutes, fulfilment_days=fulfilment_days,
    )
    session.add(request_type)
    _flush(session)
    return request_type


def update_request_type(
    session: Session, request_type: RequestType, name: str, description: str, group_id: Optional[int],
    pass_percent: int, is_active: bool, offers_required_by: Optional[bool] = None,
    due_days_before: Optional[int] = None, queue_lead_days: Optional[int] = None,
    defaults: Optional[TypeDefaults] = None, subrequests_need_own_approval: Optional[bool] = None,
    approvers_may_self_approve: Optional[bool] = None, is_featured: Optional[bool] = None,
    icon: Optional[str] = None, set_icon: bool = False, mailbox_action: Optional[str] = None, set_mailbox_action: bool = False,
    any_one_approver: Optional[bool] = None,
    first_response_minutes: Optional[int] = None, fulfilment_days: Optional[int] = None, set_targets: bool = False,
) -> RequestType:
    """Blank (None) day counts mean "use the setting". The kind's SLA targets (`first_response_minutes`, `fulfilment_days`)
    change only with `set_targets` (the admin form always sends them, blank clearing them); changing them never touches a
    ticket that already has its deadlines. `defaults` None leaves the type's defaults as they are, and so
    does `subrequests_need_own_approval` None. The icon changes only with `set_icon` (the admin form always sends it, even
    blank); a caller that does not know about icons leaves it as it is. The mailbox action changes only with
    `set_mailbox_action`, likewise; whichever action the type ends up with is checked against the group and defaults it ends up with."""
    name, description = _clean(name, description)
    icon = _clean_icon(icon) if set_icon else request_type.icon
    action = _clean_mailbox_action(mailbox_action) if set_mailbox_action else request_type.mailbox_action
    _check_days(due_days_before, queue_lead_days)
    if set_targets:
        _check_targets(first_response_minutes, fulfilment_days)
    effective = defaults or TypeDefaults(
        request_type.default_team_id, request_type.default_category_id, request_type.default_impact, request_type.default_urgency
    )
    filled = _mailbox_defaults(action, effective)
    if filled != effective or defaults is not None:
        defaults = filled
    if defaults is not None:
        _check_defaults(session, defaults)
    _check_mailbox_action(action, group_id, filled, is_active)
    if _name_taken(session, name, request_type.id):
        raise RequestTypeError("There is already a request type with that name")
    _checked(session, group_id, pass_percent, is_active, action)
    request_type.name, request_type.description, request_type.is_active = name, description, is_active
    request_type.approval_group_id = group_id
    request_type.pass_percent = pass_percent
    if offers_required_by is not None:
        request_type.offers_required_by = offers_required_by
    request_type.due_days_before, request_type.queue_lead_days = due_days_before, queue_lead_days
    if subrequests_need_own_approval is not None:
        request_type.subrequests_need_own_approval = subrequests_need_own_approval
    if approvers_may_self_approve is not None:
        request_type.approvers_may_self_approve = approvers_may_self_approve
    if is_featured is not None:
        request_type.is_featured = is_featured
    if any_one_approver is not None:
        request_type.any_one_approver = any_one_approver
    request_type.icon = icon
    request_type.mailbox_action = action
    if set_targets:
        request_type.first_response_minutes, request_type.fulfilment_days = first_response_minutes, fulfilment_days
    if defaults is not None:
        request_type.default_team_id, request_type.default_category_id = defaults.team_id, defaults.category_id
        request_type.default_impact, request_type.default_urgency = defaults.impact, defaults.urgency
    session.add(request_type)
    _flush(session)
    return request_type


def request_type_of(session: Session, ticket) -> Optional[tuple[RequestType, Optional[ApprovalGroup]]]:
    """The request type a ticket was raised as, with its approval group, or None."""
    if ticket.request_type_id is None:
        return None
    request_type = session.get(RequestType, ticket.request_type_id)
    if request_type is None:
        return None
    group = session.get(ApprovalGroup, request_type.approval_group_id) if request_type.approval_group_id else None
    return request_type, group


def all_request_types(session: Session) -> list[RequestType]:
    return list(session.exec(select(RequestType).order_by(func.lower(RequestType.name))).all())


def active_request_types(session: Session) -> list[RequestType]:
    return list(
        session.exec(
            select(RequestType).where(RequestType.is_active).order_by(func.lower(RequestType.name))
        ).all()
    )


TILE_COUNT = 4


@dataclass(frozen=True)
class Card:
    """A choice of the New request page or a tile of My requests: where it leads, its icon, title and one line.
    `request_type` is None for the plain problem report."""

    request_type: Optional[RequestType]
    title: str
    text: str
    icon: str

    @property
    def href(self) -> str:
        return f"/portal/new?request_type_id={self.request_type.id}" if self.request_type else "/portal/new"


def problem_card() -> Card:
    return Card(None, PROBLEM_TITLE, PROBLEM_TEXT, PROBLEM_ICON)


def card_for(request_type: RequestType) -> Card:
    return Card(request_type, request_type.name, request_type.description, request_type.icon or DEFAULT_ICON)


def is_offered(request_type: RequestType) -> bool:
    """Whether the portal shows this kind of request: an ordinary one always; one with a mailbox action only when that action has
    its form (`PORTAL_MAILBOX_ACTIONS`) and the feature is switched on in this environment (MAILBOX_EXECUTOR is set), so a
    person is never offered a request that could only fail."""
    if not request_type.mailbox_action:
        return True
    return request_type.mailbox_action in PORTAL_MAILBOX_ACTIONS and mailbox_changes_enabled()


def offered_request_types(session: Session) -> list[RequestType]:
    return [t for t in active_request_types(session) if is_offered(t)]


def portal_cards(session: Session) -> list[Card]:
    """The choices of step 1 on New request: "Something is not working" first, then every active request type on offer."""
    return [problem_card()] + [card_for(t) for t in offered_request_types(session)]


def portal_tiles(session: Session) -> list[Card]:
    """The quick-start tiles on the portal's My requests page: "Something is not working" first, then at most three of the
    active request types, the ones an admin marked as featured first (in the catalogue's order), else the first three of
    the catalogue. Always a subset of `portal_cards`, so a tile never leads to a kind that page refuses."""
    types = offered_request_types(session)
    featured = [t for t in types if t.is_featured]
    return [problem_card()] + [card_for(t) for t in (featured or types)[: TILE_COUNT - 1]]


def approval_notice(session: Session, request_type: RequestType, viewer=None) -> Optional[str]:
    """The blue notice of the New request form for a kind that needs approval, in the approval group's own words or the
    default; None for a kind with no approval group, and for a member of the group on a kind that lets approvers approve
    their own requests (their own approval is recorded at once, so nothing waits)."""
    group = session.get(ApprovalGroup, request_type.approval_group_id) if request_type.approval_group_id else None
    if group is None or request_type.mailbox_action:
        return None  # a mailbox kind needs approval only for someone else's mailbox, which its own form explains (#311)
    if viewer is not None and request_type.approvers_may_self_approve and viewer.id in {
        u.id for u in members_of(session, group.id, active_only=True)
    }:
        return None
    return (group.request_notice or "").strip() or DEFAULT_APPROVAL_NOTICE
