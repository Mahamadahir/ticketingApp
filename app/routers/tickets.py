import functools
import logging
from enum import Enum
from datetime import datetime, timedelta, timezone
from html import escape
from typing import Literal, Optional
from urllib.parse import urlencode

from fastapi import APIRouter, Depends, File, Form, HTTPException, Query, Request, UploadFile
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse, Response
from app.rate_limit import PEOPLE_SEARCH, rate_limited
from app.list_views import checked_sort, sort_link, wants_fragment, wants_results_only
from app.templating import is_htmx, templates
from sqlalchemy import func, or_
from sqlmodel import Session, select

from app import reply_files
from app.audit import log_action
from app import ticket_presence
from app.auth import get_current_user_passively, require_roles
from app.database import get_session
from app.feedback import feedback_for_ticket
from app.forms import MAX_MESSAGE_LENGTH, answers_from_pairs, form_answers, optional_int
from app.picked_address import PickRefused, address_for_pick
from app.followers import (
    MAX_EXTERNAL_FOLLOWERS,
    InvalidEmail,
    NeverFollowListed,
    TooManyFollowers,
    add_follower,
    copyable_followers,
    followers_of,
    remove_follower,
)
from app.backdating import FORMAT as MOMENT_FORMAT, backdate_ticket, may_backdate
from app.merging import merge_card_context, merge_context
from app.categories import CategoryError, create_category, is_selectable, path_of, selectable, team_id_for
from app.msp import (
    MspError,
    check_can_send,
    compose as compose_msp,
    compose_forward,
    dismiss_forward,
    forward_message,
    hold_ticket,
    may_hold,
    pending_forwards,
    release_hold,
    send_to_msp,
)
from app.msp_actions import (
    OUTCOME_CLOSED,
    OUTCOME_RESOLVED,
    OUTCOME_TAKEN_BACK,
    check_can_take_back,
    compose_release,
    linked_to_mark,
    linked_with_msp_through,
    send_with_linked,
    take_back as take_back_from_msp,
)
from app.escalation import EscalationError, escalate_ticket as escalate, escalation_target, escalators_of
from app.raising import source_label
from app.requester_change import NotAllowed, RequesterChangeError, change_requester, typed_address
from app.request_questions import QuestionError, answer_rows, form_rows, save_answers
from app.request_types import active_request_types, request_type_of
from app.subrequests import TemplateError, after_triage as make_subrequests, answers_changed_note, pending_subjects, preview as preview_subrequests
from app.ticket_types import scheduled_date, takes_due_date, takes_priority
from app.required_by import (
    RequiredByError,
    apply_form_dates,
    offers_required_by,
    parse_required_by,
    parse_due,
    prepare_scheduled,
    set_due,
    set_required_by,
)
from app.settings_store import (
    MAILBOX_CHANGE_MAX_DAYS, PROBLEM_REVIEW_MAX_DAYS, REQUIRED_BY_LEAD_DAYS, SPLIT_EMAIL_ENABLED, count_setting, get_flag,
)
from app.problem_reviews import ReviewError, last_review, record_review, review_offered
from app.canned import active_canned, fill as fill_canned
from app.approvals import MAX_COMMENT_LENGTH as MAX_APPROVAL_COMMENT, SUPERSEDED, ApprovalError, approval_group_of, current_approval, describe_rule, is_waiting_for_approvers, votes_of, waive
from app.notifications import AWAITING_YOU, mentionable_agents, notify_agent_emailed, notify_assigned, notify_mentions
from app.identity import person_for_address, requester_emails
from app.presence import agent_label
from app.ticket_actions import CARDS, action_chips
from app import agent_mailbox, identity, mailbox_changes, people_directory, portal_mailbox, requester_profile
from app.search import normalise, search_condition
from app.splitting import (
    MAX_DETAILS,
    MAX_SUBJECT,
    PREFILLED_PARTS,
    max_sub_tickets,
    prefilled_parts,
    SplitError,
    all_sub_tickets_finished,
    check_manual_status,
    has_parts_sql,
    has_sub_tickets,
    split_original_ids,
    split_ticket,
    sub_ticket_count,
    sub_tickets_summary,
)
from app.linking import PARENT_TYPES, LinkError, link_ticket, linked_summary, unlink_ticket
from app.storage import Storage, get_storage
from app.messages import (
    BadStatusChoice,
    EmptyEmail,
    UnknownRecipient,
    add_note,
    add_visible_note,
    agent_timeline,
    delete_note,
    is_note,
    reply_hint,
    set_note_visible,
    undo_delete_note,
    NoteError,
    email_requester,
    chosen_status,
    default_status_after_email,
    excerpt,
    is_triaged,
    latest_message_id,
    posts_since,
    preview_email,
    status_choices,
)
from app.models import FINISHED_STATUSES, Attachment, CannedResponse, Category, Message, MessageDirection, RequestType, Team, Ticket, TicketSource, TicketStatus, TicketType, User, UserRole
from app.attachments import RenameRefused, files_by_message, picture_copies, rename_attachment, shown_name, ticket_files
from app.pagination import paginate
from app.status_display import (
    AWAITING_ACKNOWLEDGED, LEGACY_STATUS_ACTIVE, VIEW_ACTIVE_LABEL, VIEW_PARAM, VIEW_PREVIOUS, VIEW_PREVIOUS_LABEL, status_options,
)
from app.team_activity import (
    DRAWER_CARDS,
    KIND_LABELS,
    Day,
    Kind,
    count_steps_today,
    load_timeline,
    person_choices,
)
from app.sla import (
    impact_names,
    impact_options,
    urgency_names,
    urgency_options,
    Level,
    at_risk_percent,
    dated_rule,
    default_review_date,
    describe_priority,
    breach_order,
    finished_order,
    queue_order,
    header_sla,
    queue_sla,
    review_today,
    sla_rows,
    MAJOR_INCIDENT_LOCKED,
    PriorityLocked,
    set_impact_urgency,
    sla_view,
)
from app.reopening import (
    MAX_REASON_LENGTH,
    RECLOSE_REASONS,
    ReopenError,
    check_can_reclose,
    check_can_reopen,
    reclose_ticket,
    related_tickets,
    reopen_ticket,
)
from app.closing import CloseError, check_can_close, close_ticket, preview_closing
from app.resolution import ResolveError, check_can_resolve, preview_resolution, resolve_ticket, set_training_flag
from app.ticket_service import AwaitingApproval, ClosingNeedsNotes, EVENT_ASSIGNED, EVENT_ATTACHMENT_RENAMED, NotTriaged, ResolutionRequired, ScheduledNeedsDate, find_ticket, get_by_number, record_event, set_status
from app.time_zones import MomentError, parse_local_moment, zone_for_email, zone_for_user
from app.triage import TriageError, change_category, change_type, clean_reason, reassign_ticket, triage_ticket
from app.reactions import acknowledged_condition, acknowledged_views, dismiss_negative, open_negative_ids
from app.thread import build_thread
from app.ticket_emails import SendAnywayError, send_anyway
from app.visibility import (
    ASSIGNEE_ROLES,
    Access,
    NoTicketAccess,
    assignable_agents,
    may_add_note,
    may_change_requester,
    may_manage_note,
    may_set_training,
    may_self_assign,
    may_set_due,
    may_edit_answers,
    may_set_required_by,
    may_triage,
    team_members,
    access_context,
    require_access,
    ticket_access,
    visible_ticket_condition,
)

log = logging.getLogger("app.tickets")
router = APIRouter(prefix="/tickets", tags=["tickets"])
# Shareable links live outside /tickets: /t/1042 (the number; a prefix such as INC-1042 is accepted).
reference_router = APIRouter(tags=["tickets"])

AGENT_ROLES = (UserRole.SUPER_ADMIN, UserRole.AGENT)



SORT_BREACH = "breach"  # ?sort=breach; blank is the queue order
# The queue's sortable columns (#389), each on a column of `ticket` (or the SLA clock, or one subquery) with no joins: the label the Sort
# select and the intro line use, and the direction a first click gives. Blank sort is the queue order, never in here.
SORTS = {
    "number": ("Ticket number", "desc"),  # newest first
    "priority": ("Priority", "asc"),  # P1 first; no priority (untriaged, and every service request) last whichever way
    "updated": ("Last updated", "desc"),  # most recently updated first
    SORT_BREACH: ("Time to breach", "asc"),  # soonest first
    "reported": ("Reported", "desc"),  # newest first; reported_at, which backdating can set earlier than created_at
    "requester": ("Requester", "asc"),  # A to Z by address
    "assignee": ("Assignee", "asc"),  # A to Z by display name; unassigned last whichever way
}
RESULTS_TARGET = "queue-results"  # the id of the wrapper the live filters swap
FILTERS_ID = "queue-filters"  # the id of the filter form: htmx names it in HX-Trigger when a select changed


def _sort_order(sort: str, direction: str, lead_days: int):
    """ORDER BY terms for a header sort. Every one ends on Ticket.id in the same direction, so paging is stable."""
    descending = direction == "desc"
    if sort == SORT_BREACH:
        return breach_order(lead_days, descending)
    pick = (lambda column: column.desc()) if descending else (lambda column: column.asc())
    if sort == "number":
        return [pick(Ticket.number), pick(Ticket.id)]
    if sort == "priority":
        return [pick(Ticket.priority).nulls_last(), Ticket.updated_at.desc(), pick(Ticket.id)]
    if sort == "reported":
        return [pick(Ticket.reported_at), pick(Ticket.id)]
    if sort == "requester":
        return [pick(func.lower(func.trim(Ticket.requester_email))), pick(Ticket.id)]
    if sort == "assignee":
        # A correlated scalar subquery, not a join: it adds no row and no column to the visible set, whatever the filters.
        # Unassigned (and a deleted agent) give NULL, which sorts last both ways; no display name falls back to the email.
        name = (
            select(func.lower(func.coalesce(func.nullif(func.trim(User.display_name), ""), User.email)))
            .where(User.id == Ticket.assigned_agent_id)
            .scalar_subquery()
        )
        return [pick(name).nulls_last(), pick(Ticket.id)]
    return [pick(Ticket.updated_at), pick(Ticket.id)]  # "updated"


SORT_WORDS = {  # the intro line's wording of each sort and direction
    ("number", "desc"): "ticket number, newest first", ("number", "asc"): "ticket number, oldest first",
    ("priority", "asc"): "priority, P1 first, tickets with no priority last", ("priority", "desc"): "priority, lowest first, tickets with no priority last",
    ("updated", "desc"): "last updated, most recent first", ("updated", "asc"): "last updated, oldest first",
    ("reported", "desc"): "reported, newest first", ("reported", "asc"): "reported, oldest first",
    ("requester", "asc"): "requester, A to Z", ("requester", "desc"): "requester, Z to A",
    ("assignee", "asc"): "assignee, A to Z, unassigned tickets last", ("assignee", "desc"): "assignee, Z to A, unassigned tickets last",
    (SORT_BREACH, "asc"): "time to breach, soonest first, untriaged tickets included",
    (SORT_BREACH, "desc"): "time to breach, latest first, untriaged tickets included",
}


def _sort_intro(sort: str, direction: str) -> str:
    if not sort:
        return "Sorted by time to breach. Untriaged tickets stay at the top."
    return f"Sorted by {SORT_WORDS[(sort, direction)]}."


def _list_link(q: str, source: str = "", status: str = "", sort: str = "", direction: str = "", view: str = ""):
    """Builds a link to the ticket list that keeps the current search, status filter, sort and side (`view`, blank for
    Active); a filter passed in replaces the same filter (false, empty and None leave it out)."""

    def link(**params) -> str:
        wanted = {"q": q, "source": source, "status": status, "sort": sort, "dir": direction, VIEW_PARAM: view, **params}
        if not wanted["sort"]:
            wanted["dir"] = ""  # a direction belongs to a column
        return "/tickets" + ("?" + urlencode({k: ("true" if v is True else v) for k, v in wanted.items() if v}) if any(wanted.values()) else "")

    return link


def _person_id(value: Optional[str]) -> Optional[int]:
    value = (value or "").strip()
    return int(value) if value.isascii() and value.isdigit() and int(value) < 2**31 else None


def _count(session: Session, query) -> int:
    return session.exec(select(func.count()).select_from(query.subquery())).one()


def _queue_figures(session: Session, user: User, visible, now: datetime, threshold: int, dated=None, previous: bool = False) -> dict:
    """The queue's header and tab counts. Every figure counts only tickets this person can see, with no search or
    filter applied. The header figures always count unfinished tickets; each tab's count is the size of the list its
    link opens on the chosen side, and `active` is the Active side's size, for the switch."""
    visible_tickets = select(Ticket.id)
    if visible is not None:
        visible_tickets = visible_tickets.where(visible)
    open_tickets = visible_tickets.where(Ticket.status.notin_(FINISHED_STATUSES))
    everything = visible_tickets.where(Ticket.status.in_(FINISHED_STATUSES)) if previous else open_tickets
    # Breached and at risk are the SLA view's own words for a ticket (app/sla.py), counted over open tickets that have a clock.
    clocked = select(Ticket).where(
        Ticket.status.notin_(FINISHED_STATUSES), Ticket.sla_paused_at.is_(None), Ticket.is_backdated.is_(False),
        or_(Ticket.first_response_due_at.is_not(None), Ticket.resolution_due_at.is_not(None)),
    )
    if visible is not None:
        clocked = clocked.where(visible)
    clocked = clocked.where(~has_parts_sql())  # measured on their sub-tickets (#405)
    states = [sla_view(t, now, threshold, dated).state for t in session.exec(clocked).all()]
    untriaged = _count(session, open_tickets.where(Ticket.triaged_at.is_(None)))
    return {
        "breached": states.count("breached"),
        "at_risk": states.count("at_risk"),
        "untriaged": untriaged,
        "tab_mine": _count(session, everything.where(Ticket.assigned_agent_id == user.id)),
        "tab_untriaged": untriaged,
        "tab_all": _count(session, everything),
        "active": _count(session, open_tickets) if previous else None,  # on Active the All tab is this number
    }


@router.get("", response_class=HTMLResponse)
def list_tickets(
    request: Request,
    mine: bool = False,
    untriaged: bool = False,
    team_id: Optional[str] = None,
    q: str = "",
    source: Optional[str] = None,
    status: Optional[str] = None,
    sort: Optional[str] = None,
    dir: Optional[str] = None,
    sorted_by: Optional[str] = None,
    assignee: Optional[str] = None,
    requester: Optional[str] = None,
    view: Optional[str] = None,
    page: int = 1,
    user: User = Depends(require_roles(*AGENT_ROLES)),
    session: Session = Depends(get_session),
):
    # The filter form sends a blank value for "any", which is no filter, not an error.
    status = (status or "").strip()
    # The side (#483): Active is the absence of `view`; the old `?status=active` ("Not finished") also means Active.
    view = (view or "").strip().lower()
    if view not in ("", "active", VIEW_PREVIOUS):
        raise HTTPException(status_code=422, detail="Unknown view")
    if status == LEGACY_STATUS_ACTIVE:
        status = ""
    try:
        team_id = optional_int(team_id)
        source = TicketSource(source) if source and source.strip() else None
        status_choice = None if not status else (status if status == AWAITING_ACKNOWLEDGED else TicketStatus(status))
    except ValueError:
        raise HTTPException(status_code=422, detail="Unknown team, channel or status")
    # An explicit status belongs to one side and moves the page there, so an old `?status=resolved` link or a stale
    # `view` never lands on an empty list: Resolved and Closed are Previous, every other status is Active.
    previous = (status_choice in FINISHED_STATUSES) if status_choice is not None else view == VIEW_PREVIOUS
    view = VIEW_PREVIOUS if previous else ""
    untriaged = untriaged and not previous  # untriaged tickets are never finished; the tab is not offered on Previous
    # An unknown sort or dir is a 422 (list_views.checked_sort); a blank dir is the column's default.
    sort, direction = checked_sort(sort, dir, SORTS)
    if sorted_by is not None and sorted_by.strip() != sort:
        direction = SORTS[sort][1] if sort else ""  # the Sort select moved to another column: its direction starts afresh
    lead_days = count_setting(session, REQUIRED_BY_LEAD_DAYS)
    # Default: untriaged first, then by time to breach, then priority (see sla.queue_order); a header sort (SORTS) puts
    # one column first with no pinning ("breach" is sla.breach_order).
    # Previous, and a search (which covers both sides), list finished tickets last, most recently finished first.
    q = normalise(q)
    searching = bool(q)
    default_order = (finished_order() if previous or searching else []) + queue_order(lead_days)
    query = select(Ticket).order_by(*(_sort_order(sort, direction, lead_days) if sort else default_order))

    # Search only narrows what the agent can already see, so visibility is applied first.
    levels = access_context(session, user)
    visible = visible_ticket_condition(user, levels)
    if visible is not None:
        query = query.where(visible)
    matching = search_condition(session, q)
    if matching is not None:
        query = query.where(matching)
    if team_id is not None:
        query = query.where(Ticket.team_id == team_id)
    if source is not None:
        query = query.where(Ticket.source == source)
    if not searching:  # a search finds tickets of every status, whichever side is chosen; an explicit Status still applies
        query = query.where(Ticket.status.in_(FINISHED_STATUSES) if previous else Ticket.status.notin_(FINISHED_STATUSES))
    if status_choice == AWAITING_ACKNOWLEDGED:
        query = query.where(*acknowledged_condition())  # after visibility, like every other filter
    elif status_choice is not None:
        query = query.where(Ticket.status == status_choice)

    if mine:
        query = query.where(Ticket.assigned_agent_id == user.id)
    # Admin > Users links here (#322): one person's assigned tickets, or those raised under any of their addresses.
    # It only narrows what was already made visible above, and a value that names nobody is ignored.
    person_filters = []
    assignee_id, requester_id = _person_id(assignee), _person_id(requester)
    if assignee_id is not None and (assignee_user := session.get(User, assignee_id)) is not None:
        query = query.where(Ticket.assigned_agent_id == assignee_id)
        person_filters.append((f"assigned to {assignee_user.display_name}", "assignee", assignee_id))
    if requester_id is not None and (requester_user := session.get(User, requester_id)) is not None:
        query = query.where(func.lower(func.trim(Ticket.requester_email)).in_(requester_emails(requester_user, session)))
        person_filters.append((f"raised by {requester_user.display_name}", "requester", requester_id))
    if untriaged:  # the sidebar's Untriaged item (app/navigation.py counts the same set); the tab is not offered on Previous
        query = query.where(Ticket.triaged_at.is_(None), Ticket.status.notin_(FINISHED_STATUSES))

    tickets_page = paginate(session, query, page, request.query_params)
    teams_by_id = {team.id: team for team in session.exec(select(Team)).all()}
    agents_by_id = {agent.id: agent for agent in session.exec(select(User).where(User.role.in_(AGENT_ROLES))).all()}
    teams = sorted(
        (t for t in teams_by_id.values() if user.role == UserRole.SUPER_ADMIN or t.id in levels), key=lambda t: t.name.lower()
    )
    now = datetime.now(timezone.utc)
    threshold = at_risk_percent(session)
    dated = dated_rule(session)
    with_parts = split_original_ids(session, [t.id for t in tickets_page.items])
    views = {t.id: sla_view(t, now, threshold, dated, t.id in with_parts) for t in tickets_page.items}
    results_only = wants_results_only(request, RESULTS_TARGET)
    # The header figures and tab counts ignore the filters, so a results-only swap leaves them alone (and skips the queries).
    figures = None if results_only else _queue_figures(session, user, visible, now, threshold, dated, previous)
    category_ids = {t.category_id for t in tickets_page.items if t.category_id}
    categories_by_id = (
        {c.id: path_of(session, c) for c in session.exec(select(Category).where(Category.id.in_(category_ids))).all()}
        if category_ids else {}
    )

    merged_ids = {t.merged_into_id for t in tickets_page.items if t.merged_into_id}
    merged_refs = (
        {t.id: t.reference for t in session.exec(select(Ticket).where(Ticket.id.in_(merged_ids))).all()} if merged_ids else {}
    )
    return templates.TemplateResponse(
        request,
        "_queue_results.html" if results_only else "tickets_list.html",
        {
            "results_only": results_only,
            "from_filters": request.headers.get("HX-Trigger") == FILTERS_ID,
            "filters_id": FILTERS_ID,
            "sorts": SORTS,
            "sort_intro": _sort_intro(sort, direction),
            "direction": direction,
            "header_link": sort_link("/tickets", request.query_params),
            "results_id": RESULTS_TARGET,
            "merged_refs": merged_refs,
            "page": tickets_page,
            "negative_ids": open_negative_ids(session, [t.id for t in tickets_page.items]),
            "acknowledged": acknowledged_views(session, tickets_page.items, now),
            "sla": {t.id: queue_sla(t, views[t.id], now) for t in tickets_page.items},
            "figures": figures,
            "categories_by_id": categories_by_id,
            "teams_by_id": teams_by_id,
            "agents_by_id": agents_by_id,
            "teams": teams,
            "user": user,
            "mine": mine,
            "untriaged": untriaged,
            "team_id": team_id,
            "q": q,
            "source": source.value if source else "",
            "sources": [s.value for s in TicketSource],
            "status": status,
            "status_options": status_options(previous),
            "view": view,
            "previous": previous,
            "view_labels": (VIEW_ACTIVE_LABEL, VIEW_PREVIOUS_LABEL),
            "includes_finished": searching and (status_choice is None or status_choice in FINISHED_STATUSES),
            "sort": sort,
            "person_filters": person_filters,
            "list_link": _list_link(q, source.value if source else "", status, sort, direction, view),
        },
    )


ACTIVITY_TABS = (("team", "Whole team"), ("mine", "My activity"))
ACTIVITY_RESULTS = "activity-results"  # the wrapper the Team activity filters swap (_activity_results.html)


def _activity_tab(tab: Optional[str]) -> str:
    if tab in (None, "", "team"):
        return "team"
    if tab == "mine":
        return "mine"
    raise HTTPException(status_code=422, detail="Unknown tab")


ACTIVITY_CHIPS = (("", "All"), (Kind.EVENTS.value, "Changes"), (Kind.CONVERSATION.value, "Emails"), (Kind.NOTES.value, "Notes"))


def _activity_filters(team_id: Optional[str], kind: Optional[str]):
    # The filter form sends a blank value for "all", which is no filter, not an error.
    try:
        return optional_int(team_id), (Kind(kind) if kind and kind.strip() else None)
    except ValueError:
        raise HTTPException(status_code=422, detail="Unknown team or kind")


def _activity_before(before: Optional[str]) -> Optional[datetime]:
    """The "Show earlier" cursor: an ISO moment this feed wrote itself, so anything else is a bad request."""
    if not before:
        return None
    try:
        moment = datetime.fromisoformat(before)
    except ValueError:
        raise HTTPException(status_code=422, detail="Unknown moment")
    return moment if moment.tzinfo else moment.replace(tzinfo=timezone.utc)


@router.get("/activity", response_class=HTMLResponse)
def team_activity(
    request: Request,
    team_id: Optional[str] = None,
    kind: Optional[str] = None,
    person: Optional[str] = None,
    before: Optional[str] = None,
    tab: Optional[str] = None,
    user: User = Depends(require_roles(*AGENT_ROLES)),
    session: Session = Depends(get_session),
):
    """What happened on the tickets this agent can open, as cards (a session is one card; see app/team_activity.py),
    newest first under day headings. Access is the ticket list's, so a ticket moved to another team leaves the feed of
    everyone outside that team. "Show earlier" loads the next stretch of time (`before`), never splitting a card."""
    team_choice, kind_choice = _activity_filters(team_id, kind)
    tab_choice = _activity_tab(tab)
    me = user.email.lower()
    # "My activity" is the viewer's own steps; the Person filter is for the whole team.
    person_choice = me if tab_choice == "mine" else ((person or "").strip().lower() or None)
    levels = access_context(session, user)
    visible = visible_ticket_condition(user, levels)
    zone = zone_for_user(session, user)
    timeline = load_timeline(
        session, visible, zone, team_id=team_choice, kind=kind_choice, person=person_choice,
        before=_activity_before(before), viewer=me,
    )
    all_teams = session.exec(select(Team).order_by(Team.name)).all()
    teams = all_teams if user.role == UserRole.SUPER_ADMIN else [t for t in all_teams if t.id in levels]
    filters = {
        "team_id": team_choice or "", "kind": kind_choice.value if kind_choice else "",
        "person": "" if tab_choice == "mine" else (person_choice or ""), "tab": "mine" if tab_choice == "mine" else "",
    }
    tab_links = {  # the tabs keep the team and kind filters; the Person filter belongs to the whole team
        value: "/tickets/activity" + (
            "?" + urlencode(q) if (q := {k: v for k, v in {**filters, "person": "", "tab": "mine" if value == "mine" else ""}.items() if v}) else ""
        )
        for value, _label in ACTIVITY_TABS
    }
    latest = "/tickets/activity" + ("?" + urlencode({k: v for k, v in filters.items() if v}) if any(filters.values()) else "")
    earlier = "?" + urlencode({**{k: v for k, v in filters.items() if v}, "before": timeline.earlier.isoformat()}) if timeline.earlier else None
    results_only = wants_results_only(request, ACTIVITY_RESULTS)
    return templates.TemplateResponse(
        request,
        "_activity_results.html" if results_only else "tickets_activity.html",
        {
            "results_id": ACTIVITY_RESULTS,
            "oob": results_only,  # the tabs' links carry the filters: a results-only answer sends them again
            "filtered": bool(team_choice or kind_choice or (tab_choice != "mine" and person_choice)),
            "clear_link": "/tickets/activity" + ("?tab=mine" if tab_choice == "mine" else ""),  # the tab is not a filter
            "timeline": timeline,
            "teams": teams,
            "people": person_choices(session, chosen=None if tab_choice == "mine" else person_choice),
            "team_id": team_choice,
            "kind": filters["kind"],
            "person": "" if tab_choice == "mine" else (person_choice or ""),
            "tab": tab_choice,
            "tabs": ACTIVITY_TABS,
            "tab_links": tab_links,
            "mine_count": count_steps_today(session, visible, me, zone),
            "kinds": [(k.value, label) for k, label in KIND_LABELS.items()],
            "earlier": earlier,
            "latest": latest if before else None,
            "user": user,
        },
    )


@router.get("/activity/latest", response_class=HTMLResponse)
def team_activity_latest(
    request: Request,
    kind: Optional[str] = None,
    tab: Optional[str] = None,
    user: User = Depends(require_roles(*AGENT_ROLES)),
    session: Session = Depends(get_session),
):
    """The side drawer's body (htmx, loaded each time it opens): the tabs, the filter chips and about 15 of the latest
    cards, same access and grouping as the page. No frame, never cached, no refreshing on its own."""
    if not is_htmx(request):
        return RedirectResponse("/tickets/activity", status_code=303)  # only the drawer's body, never a page of its own
    _, kind_choice = _activity_filters(None, kind)
    tab_choice = _activity_tab(tab)
    me = user.email.lower()
    levels = access_context(session, user)
    visible = visible_ticket_condition(user, levels)
    zone = zone_for_user(session, user)
    timeline = load_timeline(
        session, visible, zone, kind=kind_choice, person=me if tab_choice == "mine" else None, viewer=me,
        steps=DRAWER_CARDS * 3, min_cards=DRAWER_CARDS,
    )
    days, shown = [], 0  # the first DRAWER_CARDS cards, still under their day headings
    for day in timeline.days:
        if shown >= DRAWER_CARDS:
            break
        days.append(Day(day.label, day.cards[: DRAWER_CARDS - shown]))
        shown += len(days[-1].cards)
    return templates.TemplateResponse(
        request, "tickets_activity_latest.html",
        {
            "days": days, "chips": ACTIVITY_CHIPS, "kind": kind_choice.value if kind_choice else "", "tab": tab_choice,
            "tabs": ACTIVITY_TABS, "mine_count": count_steps_today(session, visible, me, zone),
        },
        headers={"Cache-Control": "no-store"},
    )


def _get_ticket(session: Session, number: int, user: User, needed: Access = Access.WORK) -> Ticket:
    ticket = get_by_number(session, number)
    if ticket is None:
        raise HTTPException(status_code=404, detail="Ticket not found")
    require_access(user, ticket, access_context(session, user), needed)
    return ticket


def card_errors(card: str):
    """A refused action shows its message inside its own card (#254), not at the top of the page. The route runs as before;
    when it refuses with a 400, 403 or 422 the page is drawn again with that card open, the message in the card and what was
    typed kept. It is the same for htmx (the page swaps into main) and a plain form post (the status stays the refusal's).
    If this ticket no longer offers the card (it was triaged meanwhile), the refusal goes out unchanged. What is refused, and
    why, is decided where it always was; this only decides where the message shows."""

    def wrap(route):
        @functools.wraps(route)
        def run(*args, **kwargs):
            try:
                return route(*args, **kwargs)
            except HTTPException as error:
                if error.status_code not in (400, 403, 422):
                    raise
                request, session, user = kwargs.get("request"), kwargs.get("session"), kwargs.get("user")
                if request is None or session is None or user is None:
                    raise
                session.rollback()
                ticket = get_by_number(session, kwargs["number"])
                if ticket is None:
                    raise
                # Only what was typed: text, numbers, lists of text (the split parts) or of numbers (ticked boxes) and the triage
                # form's answers by question. Never an upload, a flag or a dependency.
                values = {
                    k: v for k, v in kwargs.items()
                    if k not in ("number", "request") and (
                        isinstance(v, str) or (isinstance(v, int) and not isinstance(v, bool))
                        or (isinstance(v, list) and all(isinstance(i, str) or (isinstance(i, int) and not isinstance(i, bool)) for i in v))
                        or (isinstance(v, dict) and all(isinstance(a, int) and isinstance(b, str) for a, b in v.items()))
                    )
                }
                # A browser cannot refill a file input, so the card says the files must be chosen again. Files held at a preview
                # (`draft`) are kept, if they still are held.
                if any(getattr(i, "filename", None) for v in kwargs.values() if isinstance(v, list) for i in v):  # starlette's UploadFile, not fastapi's subclass
                    values["had_files"] = True
                if values.get("draft"):
                    held = reply_files.held(session, ticket, user, values["draft"])
                    if held:
                        values["held_files"] = [row.filename for row in held]
                    else:
                        values.pop("draft")
                response = _render_ticket_detail(
                    request, ticket, user, session, action=card, card_error="" if getattr(error, "mailbox_check", None) else str(error.detail), card_values=values, card_must_open=error,
                    card_confirm=bool(getattr(error, "needs_confirmation", False)),
                )
                if not is_htmx(request):
                    response.status_code = getattr(error, "render_status", error.status_code)
                return response

        return run

    return wrap


def _text(value) -> str:
    """What a form field sent, as text: an enum the route parsed (TicketType, Level) goes back to its value."""
    return str(value.value if isinstance(value, Enum) else (value if value is not None else ""))


def _triage_kept(session: Session, ticket: Ticket, values: dict) -> dict:
    """What a refused Triage save puts back into the redrawn card (#268): every select choice and typed box. A select choice is
    carried only if it is still on offer (the select macros and the checks below match it against what the card lists), so a
    choice that is no longer valid is not silently kept. The category's team members fill Assign to, as the page does when the
    category is picked; the chosen kind of request decides the Required by box, the questions and the sub-requests, as
    /tickets/triage-dates does."""
    category_id = _optional_int(values.get("category_id"))
    category = session.get(Category, category_id) if category_id is not None else None
    if category is not None and not is_selectable(session, category):
        category = None
    members = team_members(session, team_id_for(session, category)) if category is not None else []
    agent_id = _optional_int(values.get("agent_id"))
    chosen = _optional_int(values.get("request_type_id"))
    request_type = next((rt for rt in active_request_types(session) if rt.id == chosen), None)
    type_id = request_type.id if request_type is not None else ticket.request_type_id
    answers = values.get("answers") or {}
    rows = []
    for question, current in form_rows(session, type_id, ticket if type_id == ticket.request_type_id else None):
        given = answers.get(question.id)
        if given is not None:
            if question.kind == "choice" and given not in question.options:
                given = None
            elif question.kind == "yes_no" and given not in ("yes", "no"):
                given = None
        rows.append((question, current if given is None else given))
    offers = request_type.offers_required_by if request_type is not None else offers_required_by(session, ticket)
    return {
        "ticket_type": _text(values.get("ticket_type")),
        "impact": _text(values.get("impact")),
        "urgency": _text(values.get("urgency")),
        "category_id": category.id if category is not None else None,
        "members": members,
        "agent_id": agent_id if any(m.id == agent_id for m in members) else None,
        "request_type_id": request_type.id if request_type is not None else None,
        "offers_required_by": offers,
        "required_by": values.get("required_by") or "",
        "due_on": values.get("due_on") or "",
        "due_reason": values.get("due_reason") or "",
        "question_rows": rows,
        "subrequests": preview_subrequests(
            session, ticket, type_id, {k: v for k, v in answers.items() if v},
            values.get("subrequest_listed") or [], values.get("subrequest_template") or [],
        ),
        "new_category_name": values.get("new_category_name") or "",
        "new_category_parent_id": _optional_int(values.get("new_category_parent_id")),
        "new_category_team_id": _optional_int(values.get("new_category_team_id")),
    }


def _optional_int(value) -> Optional[int]:
    """A select's submitted text as a number, or None when blank or not a number (a kept form must never itself refuse)."""
    try:
        return int(value) if value not in (None, "") else None
    except (TypeError, ValueError):
        return None


def _agent_options(request: Request, members: list[User], blank_label: str) -> HTMLResponse:
    return templates.TemplateResponse(request, "_agent_options.html", {"members": members, "blank_label": blank_label})


@router.get("/agents-for-team", response_class=HTMLResponse)
def agent_options_for_team(
    request: Request,
    team_id: Optional[int] = None,
    user: User = Depends(require_roles(*AGENT_ROLES)),
    session: Session = Depends(get_session),
):
    """The agent choices for a team, as <option>s, for the team picker's htmx call."""
    # Re-assigning with no one chosen leaves the ticket unassigned in that team.
    return _agent_options(request, team_members(session, team_id), "Leave unassigned")


@router.get("/agents-for-category", response_class=HTMLResponse)
def agent_options_for_category(
    request: Request,
    category_id: Optional[int] = None,
    user: User = Depends(require_roles(*AGENT_ROLES)),
    session: Session = Depends(get_session),
):
    """The agent choices for the team a category belongs to, for the triage panel."""
    category = session.get(Category, category_id) if category_id is not None else None
    team_id = team_id_for(session, category) if category is not None else None
    # Triage with no one chosen leaves the assignment as it is.
    return _agent_options(request, team_members(session, team_id), "Leave as is")


@router.get("/triage-subrequests", response_class=HTMLResponse)
def triage_subrequests(
    request: Request,
    number: int,
    request_type_id: Optional[str] = None,
    ticket_type: str = "",
    user: User = Depends(require_roles(*AGENT_ROLES)),
    session: Session = Depends(get_session),
):
    """The sub-requests list of the triage form (#118): the templates of the chosen kind of request (or the ticket's own
    when "Leave as is"), each with its subject and ticked when the rules produce it for the answers typed so far, or as
    the agent left it. Redrawn whenever the form changes, so a changed answer changes the list."""
    ticket = _get_ticket(session, number, user, Access.READ)
    chosen = optional_int(request_type_id)
    type_id = chosen if chosen is not None else ticket.request_type_id
    pairs = request.query_params.multi_items()
    ticked = [int(v) for k, v in pairs if k == "subrequest_template" and v.isdecimal()]
    listed = [int(v) for k, v in pairs if k == "subrequest_listed" and v.isdecimal()]
    sr = _form_is_service_request(ticket, ticket_type)  # only a service request has a kind of request, so sub-requests
    rows = preview_subrequests(session, ticket, type_id, answers_from_pairs(pairs), listed, ticked) if ticket.triaged_at is None and sr else []
    return templates.TemplateResponse(request, "_triage_subrequests.html", {"rows": rows, "ticket": ticket, "max_sub_tickets": max_sub_tickets(session), "sr": sr})


@router.get("/triage-dates", response_class=HTMLResponse)
def triage_dates(
    request: Request,
    request_type_id: Optional[str] = None,
    required_by: str = "",
    due_on: str = "",
    due_reason: str = "",
    has_due: bool = False,
    ticket_type: str = "",
    category_id: str = "",
    number: Optional[int] = None,
    user: User = Depends(require_roles(*AGENT_ROLES)),
    session: Session = Depends(get_session),
):
    """The Required by and Due boxes of the triage form for the chosen kind of request, for its htmx call:
    Required by only when the kind offers it, Due always. What was typed is kept."""
    chosen = optional_int(request_type_id)
    request_type = session.get(RequestType, chosen) if chosen is not None else None
    prefill = _type_defaults(session, request_type, category_id) if request_type is not None else None
    # The kind's form questions go with it; "Leave as is" shows the ticket's own kind with the answers it has.
    ticket = _get_ticket(session, number, user, Access.READ) if number is not None else None
    type_id = request_type.id if request_type is not None else (ticket.request_type_id if ticket is not None else None)
    question_rows = form_rows(session, type_id, ticket if ticket is not None and type_id == ticket.request_type_id else None)
    return _triage_dates(
        request, request_type is not None and request_type.offers_required_by, required_by, due_on, due_reason, has_due,
        prefill, question_rows, sr=_form_is_service_request(ticket, ticket_type),
    )


def _form_is_service_request(ticket: Optional[Ticket], chosen_type: str) -> bool:
    """Whether the triage form's Type is Service request (the select's value as sent with the htmx call; without one, the
    ticket's own type): only then are the kind of request, its questions and the Required by and Due boxes shown."""
    if chosen_type:
        return chosen_type == TicketType.SERVICE_REQUEST.value
    return ticket is not None and ticket.type == TicketType.SERVICE_REQUEST


def _type_defaults(session: Session, request_type: RequestType, category_id: str = "") -> Optional[dict]:
    """What choosing this kind of request fills in on the triage form (#133): the category the type has a default for, but
    only into a box the agent has not already filled in (the form is sent with the call).
    A category that has since been switched off is not offered. None when there is nothing to fill in."""
    category = session.get(Category, request_type.default_category_id) if request_type.default_category_id else None
    if category is not None and (category_id.strip() or not is_selectable(session, category)):
        category = None
    if category is None:
        return None
    team_id = team_id_for(session, category) if category is not None else None
    return {
        "category_id": category.id if category is not None else None,
        "category_options": selectable(session), "members": team_members(session, team_id),
    }


def _triage_dates(
    request: Request, offers: bool, required_by: str, due_on: str, due_reason: str, has_due: bool,
    prefill: Optional[dict] = None, question_rows: Optional[list] = None, sr: bool = True,
):
    return templates.TemplateResponse(
        request,
        "_triage_dates.html",
        {
            "offers": offers, "required_by": required_by, "due_on": due_on, "due_reason": due_reason,
            "has_due": has_due, "prefill": prefill, "question_rows": question_rows, "sr": sr,
        },
    )


def _levels(ticket_type: TicketType, impact: Optional[str], urgency: Optional[str]) -> tuple[Optional[Level], Optional[Level]]:
    """The impact and urgency a form sent, as levels, for a type that has them (an incident or a problem: both are needed, 422
    without). A major incident is P1 and a service request has no priority (#423), so for those whatever was sent is ignored."""
    if not takes_priority(ticket_type) or ticket_type == TicketType.MAJOR_INCIDENT:
        return None, None
    try:
        return Level((impact or "").strip()), Level((urgency or "").strip())
    except ValueError:
        raise HTTPException(status_code=422, detail="Choose the impact and urgency")


@router.post("/{number}/triage", response_class=HTMLResponse)
@card_errors("triage")
def triage(
    number: int,
    request: Request,
    ticket_type: TicketType = Form(...),
    impact: Optional[str] = Form(None),
    urgency: Optional[str] = Form(None),
    category_id: Optional[str] = Form(None),
    agent_id: Optional[str] = Form(None),
    new_category_name: Optional[str] = Form(None, max_length=200),
    new_category_parent_id: Optional[str] = Form(None),
    new_category_team_id: Optional[str] = Form(None),
    request_type_id: Optional[str] = Form(None),
    required_by: Optional[str] = Form(None, max_length=20),
    due_on: Optional[str] = Form(None, max_length=20),
    due_reason: Optional[str] = Form(None, max_length=600),
    answers: dict[int, str] = Depends(form_answers),
    subrequest_template: list[int] = Form(default=[]),
    subrequest_listed: list[int] = Form(default=[]),
    user: User = Depends(require_roles(*AGENT_ROLES)),
    session: Session = Depends(get_session),
):
    """Classifies a New ticket: type and category (which picks the team), and
    optionally assigns it. Assignment is not required; the team can pick it up. A major incident is always P1 (#420) and a
    service request has no priority (#423): their impact and urgency are not asked for, and are ignored when sent; any other
    type needs both."""
    ticket = _get_ticket(session, number, user, Access.READ)
    # Lock the row and re-read it, so two people triaging at once cannot both pass
    # the check below: the second waits, then sees it is already triaged.
    session.refresh(ticket, with_for_update=True)
    if ticket.triaged_at is not None:
        raise HTTPException(status_code=400, detail="This ticket has already been triaged")
    if not may_triage(user, ticket, access_context(session, user)):
        raise NoTicketAccess()
    level_impact, level_urgency = _levels(ticket_type, impact, urgency)

    try:
        if new_category_name and new_category_name.strip():
            if user.role != UserRole.SUPER_ADMIN:
                raise HTTPException(status_code=403, detail="Only a super admin can create a category")
            category = create_category(
                session, new_category_name, optional_int(new_category_parent_id), optional_int(new_category_team_id)
            )
            log_action(session, user.email, "category", category.id, "created", path_of(session, category))
        else:
            chosen = optional_int(category_id)
            category = session.get(Category, chosen) if chosen is not None else None
            if category is None:
                raise HTTPException(status_code=400, detail="Choose a category")

        chosen_agent = optional_int(agent_id)
        assignee = session.get(User, chosen_agent) if chosen_agent is not None else None
        if chosen_agent is not None and (assignee is None or assignee.role not in ASSIGNEE_ROLES):
            raise HTTPException(status_code=400, detail="Choose an agent from the list")

        chosen_type = optional_int(request_type_id)
        request_type = session.get(RequestType, chosen_type) if chosen_type is not None else None
        if chosen_type is not None and request_type is None:
            raise HTTPException(status_code=400, detail="Choose a kind of request from the list")
        triage_ticket(
            session, ticket, user, ticket_type=ticket_type, category=category,
            impact=level_impact, urgency=level_urgency, assignee=assignee, request_type=request_type, answers=answers,
        )
        # The dates after triage, as it may have changed the kind of request; the boxes are optional.
        apply_form_dates(session, ticket, user.email, required_by, due_on, due_reason)
        # The sub-requests the agent confirmed (or, with no list shown, everything the rules produce), after the dates
        # as their Due follows Required by. Made now, or once approved.
        make_subrequests(session, ticket, user, subrequest_template, subrequest_listed)
    except (CategoryError, TriageError, RequiredByError, TemplateError) as error:
        session.rollback()
        raise HTTPException(status_code=400, detail=str(error))

    log_action(session, user.email, "ticket", ticket.id, "triaged", path_of(session, category))
    session.commit()
    session.refresh(ticket)

    return _render_ticket_detail(request, ticket, user, session)


@router.post("/{number}/priority", response_class=HTMLResponse)
def change_priority(
    number: int,
    request: Request,
    impact: Level = Form(...),
    urgency: Level = Form(...),
    reason: Optional[str] = Form(None, max_length=600),
    user: User = Depends(require_roles(*AGENT_ROLES)),
    session: Session = Depends(get_session),
):
    """Re-sets impact and urgency on a triaged ticket the agent works. The priority
    follows, and the SLA deadlines are worked out again from the new targets. A reason is required (#254): the priority
    decides the SLA clock, so changing it is explained; it is kept on the ticket event and in the audit entry."""
    ticket = _get_ticket(session, number, user)
    if ticket.triaged_at is None:
        raise HTTPException(status_code=400, detail="Triage the ticket first; triage sets its priority")
    if ticket.type == TicketType.MAJOR_INCIDENT:
        raise HTTPException(status_code=400, detail=MAJOR_INCIDENT_LOCKED)
    if not takes_priority(ticket.type):
        raise HTTPException(status_code=400, detail="A service request has no priority")
    if ticket.status in FINISHED_STATUSES:
        # A finished ticket's SLA result must not be rewritable after the fact.
        raise HTTPException(status_code=400, detail="A resolved or closed ticket's priority can no longer be changed")
    try:
        reason = clean_reason(reason, "priority")
    except TriageError as error:
        raise HTTPException(status_code=400, detail=str(error))
    try:
        changed = set_impact_urgency(session, ticket, impact, urgency, user.email, reason)
    except PriorityLocked as error:
        raise HTTPException(status_code=400, detail=str(error))
    if changed:
        ticket.updated_at = datetime.now(timezone.utc)
        log_action(session, user.email, "ticket", ticket.id, "priority_changed", f"{describe_priority(ticket)}: {reason}")
        session.commit()
        session.refresh(ticket)
    return _render_ticket_detail(request, ticket, user, session)


@router.post("/{number}/category", response_class=HTMLResponse)
def edit_category(
    number: int,
    request: Request,
    category_id: Optional[str] = Form(None),
    reason: Optional[str] = Form(None, max_length=600),
    user: User = Depends(require_roles(*AGENT_ROLES)),
    session: Session = Depends(get_session),
):
    """Changes the category of a triaged ticket the agent works, from the Triage box (#254). A reason is required. It does not
    move the ticket: the team and the assignee stay (Re-assign and Escalate move a ticket). A ticket event and an audit entry
    record the old and new category and the reason."""
    ticket = _get_ticket(session, number, user)
    chosen = optional_int(category_id)
    category = session.get(Category, chosen) if chosen is not None else None
    if category is None:
        raise HTTPException(status_code=400, detail="Choose a category")
    previous = session.get(Category, ticket.category_id) if ticket.category_id else None
    before = path_of(session, previous) if previous else "none"
    try:
        changed = change_category(session, ticket, category, user, reason)
    except TriageError as error:
        session.rollback()
        raise HTTPException(status_code=400, detail=str(error))
    if changed:
        why = clean_reason(reason, "category")
        log_action(session, user.email, "ticket", ticket.id, "category_changed", f"{before} -> {path_of(session, category)}: {why}")
        session.commit()
        session.refresh(ticket)
    return _render_ticket_detail(request, ticket, user, session)


@router.post("/{number}/type", response_class=HTMLResponse)
def edit_type(
    number: int,
    request: Request,
    ticket_type: TicketType = Form(...),
    impact: Optional[str] = Form(None),
    urgency: Optional[str] = Form(None),
    user: User = Depends(require_roles(*AGENT_ROLES)),
    session: Session = Depends(get_session),
):
    """Changes the type of a triaged, unfinished ticket the agent works, from the Triage box (#254). The number never changes
    (only the reference prefix follows the type). A ticket event (`change_type`) and an audit entry record it. Retyping a
    service request to an incident or a problem asks for the impact and urgency in the same form (#423); retyping to a
    service request clears them."""
    ticket = _get_ticket(session, number, user)
    if ticket.triaged_at is None:
        raise HTTPException(status_code=400, detail="Triage the ticket first; triage sets its type")
    if ticket.status in FINISHED_STATUSES:
        raise HTTPException(status_code=400, detail="A resolved or closed ticket's type can no longer be changed")
    if ticket.status == TicketStatus.AWAITING_APPROVAL:
        raise HTTPException(status_code=400, detail="The type cannot be changed while the request waits for approval")
    previous = ticket.type
    needs_levels = not takes_priority(previous) and takes_priority(ticket_type)
    level_impact, level_urgency = _levels(ticket_type, impact, urgency) if needs_levels else (None, None)
    try:
        change_type(session, ticket, ticket_type, user.email, level_impact, level_urgency)
    except TriageError as error:
        session.rollback()
        raise HTTPException(status_code=400, detail=str(error))
    if ticket.type != previous:
        ticket.updated_at = datetime.now(timezone.utc)
        log_action(session, user.email, "ticket", ticket.id, "type_changed", f"{previous.value} -> {ticket.type.value}")
        session.commit()
        session.refresh(ticket)
    return _render_ticket_detail(request, ticket, user, session)


@router.post("/{number}/attachments/{attachment_id}/rename", response_class=HTMLResponse)
def rename_file(
    number: int,
    attachment_id: int,
    request: Request,
    name: str = Form("", max_length=400),
    user: User = Depends(require_roles(*AGENT_ROLES)),
    session: Session = Depends(get_session),
):
    """Renames a file as the ticket page shows it (#254). For agents who work the ticket. Only the shown name changes: the
    name the file arrived with stays on its row, and the file itself is untouched. A ticket event and an audit entry record
    the old and new names. Nothing is ever deleted."""
    ticket = _get_ticket(session, number, user)
    attachment = session.get(Attachment, attachment_id)
    if attachment is None or attachment.ticket_id != ticket.id:
        raise HTTPException(status_code=404, detail="Attachment not found")
    # An emailed picture is shown once however many copies came (#345), so a rename applies to every copy this person can see.
    old = shown_name(attachment)  # the event records the name the agent saw, whichever copies needed changing
    changed = False
    try:
        for copy in picture_copies(session, user, access_context(session, user), ticket, attachment):
            if rename_attachment(copy, name):
                session.add(copy)
                changed = True
    except RenameRefused as error:
        session.rollback()
        raise HTTPException(status_code=400, detail=str(error))
    if changed:
        new = shown_name(attachment)
        ticket.updated_at = datetime.now(timezone.utc)
        session.add(ticket)
        record_event(session, ticket, EVENT_ATTACHMENT_RENAMED, user.email, old, new, detail=f"arrived as {attachment.filename}")
        log_action(session, user.email, "attachment", attachment.id, "renamed", f"{old} -> {new}")
        session.commit()
        session.refresh(ticket)
    return _render_ticket_detail(request, ticket, user, session)


def _note_of(session: Session, ticket: Ticket, note_id: int) -> Message:
    note = session.get(Message, note_id)
    if note is None or note.ticket_id != ticket.id or not is_note(note):
        raise HTTPException(status_code=404, detail="Note not found")
    return note


def _note_action(number: int, note_id: int, request: Request, user: User, session: Session, act) -> HTMLResponse:
    """The three actions of a note's ... menu (#255) share this: load the ticket (any agent who can open it), find the note, check
    `may_manage_note` (its author or a super admin), run `act`, commit and draw the page again."""
    ticket = _get_ticket(session, number, user, Access.READ)
    note = _note_of(session, ticket, note_id)
    if not may_manage_note(user, note, ticket, access_context(session, user)):
        raise HTTPException(status_code=403, detail="Only the note's author or a super admin can do that")
    try:
        act(ticket, note)
    except NoteError as error:
        raise HTTPException(status_code=400, detail=str(error))
    session.commit()
    session.refresh(ticket)
    return _render_ticket_detail(request, ticket, user, session)


@router.post("/{number}/notes/{note_id}/visibility", response_class=HTMLResponse)
def change_note_visibility(
    number: int,
    note_id: int,
    request: Request,
    visible: str = Form("", max_length=1),
    user: User = Depends(require_roles(*AGENT_ROLES)),
    session: Session = Depends(get_session),
):
    """Shows a note to the requester in the portal (visible=1) or hides it again (anything else): the note's author or a super
    admin. Nothing is emailed or sent to Teams and nobody's bell rings; the ticket event and audit entry are the record."""
    return _note_action(number, note_id, request, user, session, lambda t, n: set_note_visible(session, t, n, user, visible == "1"))


@router.post("/{number}/notes/{note_id}/delete", response_class=HTMLResponse)
def remove_note(
    number: int,
    note_id: int,
    request: Request,
    user: User = Depends(require_roles(*AGENT_ROLES)),
    session: Session = Depends(get_session),
):
    """Deletes a note with Undo: hidden at once everywhere, removed by the `note-purge` job after the keep window."""
    return _note_action(number, note_id, request, user, session, lambda t, n: delete_note(session, t, n, user))


@router.post("/{number}/notes/{note_id}/undo", response_class=HTMLResponse)
def restore_note(
    number: int,
    note_id: int,
    request: Request,
    user: User = Depends(require_roles(*AGENT_ROLES)),
    session: Session = Depends(get_session),
):
    """Brings a deleted note back while its row still exists (the purge job has not removed it)."""
    return _note_action(number, note_id, request, user, session, lambda t, n: undo_delete_note(session, t, n, user))


@router.post("/{number}/emails/{email_id}/send-anyway", response_class=HTMLResponse)
def send_email_anyway(
    number: int,
    email_id: int,
    request: Request,
    user: User = Depends(require_roles(*AGENT_ROLES)),
    session: Session = Depends(get_session),
):
    """Sends one email the per-ticket limit on automatic emails held back (#349), for an agent who may work the ticket. That one row
    only; it goes out through the normal outbox. Recorded as an audit entry and a ticket event. A second click does nothing."""
    ticket = _get_ticket(session, number, user, Access.WORK)
    try:
        send_anyway(session, ticket, email_id, user)
    except SendAnywayError as error:
        raise HTTPException(status_code=404, detail=str(error))
    session.commit()
    session.refresh(ticket)
    return _render_ticket_detail(request, ticket, user, session)


@router.get("/{number}/mentions")
def mention_candidates(
    number: int,
    q: str = "",
    user: User = Depends(require_roles(*AGENT_ROLES)),
    session: Session = Depends(get_session),
):
    """The @ list of the Add note composer (#254): the agents the note could mention, who are exactly the ones who can open
    this ticket (`mentionable_agents`), narrowed by what has been typed after the @. For someone who may add a note here."""
    ticket = _get_ticket(session, number, user, Access.READ)
    if not may_add_note(user, ticket, access_context(session, user)):
        raise NoTicketAccess()
    people = mentionable_agents(session, ticket, user, q[:60])
    return JSONResponse(
        {"agents": [{"name": person.display_name or person.email, "email": person.email, "insert": insert} for person, insert in people]},
        headers={"Cache-Control": "no-store"},
    )


@router.post("/{number}/review", response_class=HTMLResponse)
@card_errors("review")
def record_problem_review(
    number: int,
    request: Request,
    note: str = Form("", max_length=MAX_MESSAGE_LENGTH),
    next_review_on: str = Form("", max_length=20),
    user: User = Depends(require_roles(*AGENT_ROLES)),
    session: Session = Depends(get_session),
):
    """Record a review of a problem (#424): an internal note, the next review date and the deadline worked out again
    (app/problem_reviews.py). Only an agent who works the ticket."""
    ticket = _get_ticket(session, number, user, Access.WORK)
    session.refresh(ticket, with_for_update=True)  # two reviews at once must not both build on the same old date
    try:
        before, chosen = record_review(session, ticket, user, note, next_review_on)
    except ReviewError as error:
        session.rollback()
        raise HTTPException(status_code=400, detail=str(error))
    log_action(session, user.email, "ticket", ticket.id, "problem_reviewed", f"next review {before.isoformat() if before else 'none'} -> {chosen.isoformat()}")
    session.commit()
    session.refresh(ticket)
    return _render_ticket_detail(request, ticket, user, session)


@router.post("/{number}/backdate", response_class=HTMLResponse)
@card_errors("backdate")
def backdate(
    number: int,
    request: Request,
    reported_at: Optional[str] = Form(None, max_length=40),
    resolved_at: Optional[str] = Form(None, max_length=40),
    user: User = Depends(require_roles(*AGENT_ROLES)),
    session: Session = Depends(get_session),
):
    """Enter when the problem was reported and/or fixed, for a ticket logged after the
    fact. Up to 30 days back, never in the future. Blank leaves a date as it is."""
    ticket = _get_ticket(session, number, user)
    zone = zone_for_user(session, user)  # the form is shown and read in the agent's own time zone
    try:
        changes = backdate_ticket(
            session, ticket, user.email,
            reported_at=parse_local_moment(reported_at, zone), resolved_at=parse_local_moment(resolved_at, zone),
        )
    except MomentError as error:
        session.rollback()
        raise HTTPException(status_code=400, detail=str(error))
    if changes:
        # What changed, from and to, so the audit log shows what was altered and not just the result.
        detail = "; ".join(
            f"{what} {before:%Y-%m-%d %H:%M} -> {after:%Y-%m-%d %H:%M} UTC" if before else f"{what} -> {after:%Y-%m-%d %H:%M} UTC"
            for what, before, after in changes
        )
        log_action(session, user.email, "ticket", ticket.id, "backdated", detail)
        session.commit()
        session.refresh(ticket)
    return _render_ticket_detail(request, ticket, user, session)


@router.post("/{number}/answers", response_class=HTMLResponse)
def change_answers(
    number: int,
    request: Request,
    answers: dict[int, str] = Depends(form_answers),
    user: User = Depends(require_roles(*AGENT_ROLES)),
    session: Session = Depends(get_session),
):
    """An agent who works the ticket changes the answers to its request type's form questions. Each change is a
    ticket event and an audit entry; nothing else follows from it (it only marks the answers as changed, for the
    automatic sub-requests of #118 part 2)."""
    ticket = _get_ticket(session, number, user, Access.READ)
    session.refresh(ticket, with_for_update=True)  # two saves at once must not both insert the same answer
    if not may_edit_answers(user, ticket, access_context(session, user)):
        raise HTTPException(status_code=403, detail="You cannot change the answers on this ticket")
    try:
        changed = save_answers(session, ticket, answers, user.email)
    except QuestionError as error:
        session.rollback()
        raise HTTPException(status_code=400, detail=str(error))
    if changed:
        log_action(session, user.email, "ticket", ticket.id, "answers_changed", "; ".join(changed))
        session.commit()
        session.refresh(ticket)
    return _render_ticket_detail(request, ticket, user, session)


@router.post("/{number}/required-by", response_class=HTMLResponse)
def change_required_by(
    number: int,
    request: Request,
    required_by: Optional[str] = Form(None, max_length=20),
    user: User = Depends(require_roles(*AGENT_ROLES)),
    session: Session = Depends(get_session),
):
    """An agent sets, changes or clears a service request's Required by date. A past date is
    only accepted on a ticket that has been backdated."""
    ticket = _get_ticket(session, number, user, Access.READ)
    if not may_set_required_by(user, ticket, access_context(session, user)):
        raise HTTPException(status_code=403, detail="You cannot change the Required by date of this ticket")
    try:
        changed = set_required_by(
            session, ticket, parse_required_by(required_by), user.email, backdating=ticket.is_backdated
        )
    except RequiredByError as error:
        session.rollback()
        raise HTTPException(status_code=400, detail=str(error))
    if changed:
        session.commit()
        session.refresh(ticket)
    return _render_ticket_detail(request, ticket, user, session)


@router.post("/{number}/training", response_class=HTMLResponse)
def change_training(
    number: int,
    request: Request,
    training_would_help: Optional[str] = Form(None, max_length=5),
    user: User = Depends(require_roles(*AGENT_ROLES)),
    session: Session = Depends(get_session),
):
    """An agent who works a Resolved or Closed ticket changes its internal "Training would help" tick (#491)."""
    ticket = _get_ticket(session, number, user, Access.READ)
    if not may_set_training(user, ticket, access_context(session, user)):
        raise HTTPException(status_code=403, detail="You cannot change the training tick of this ticket")
    session.refresh(ticket, with_for_update=True)  # like resolve: two edits, or a reopen, at once are taken one after the other
    if not may_set_training(user, ticket, access_context(session, user)):
        raise HTTPException(status_code=403, detail="You cannot change the training tick of this ticket")
    if set_training_flag(session, ticket, user, bool(training_would_help)):
        session.commit()
        session.refresh(ticket)
    return _render_ticket_detail(request, ticket, user, session)


@router.post("/{number}/due", response_class=HTMLResponse)
def change_due(
    number: int,
    request: Request,
    due_on: Optional[str] = Form(None, max_length=20),
    due_reason: Optional[str] = Form(None, max_length=600),
    user: User = Depends(require_roles(*AGENT_ROLES)),
    session: Session = Depends(get_session),
):
    """An agent who works the ticket sets or moves its Due date. Moving one needs a reason (a ticket event and an
    audit entry record it); a blank date puts it back to the default from Required by."""
    ticket = _get_ticket(session, number, user, Access.READ)
    if not may_set_due(user, ticket, access_context(session, user)):
        raise HTTPException(status_code=403, detail="You cannot change the Due date of this ticket")
    try:
        changed = set_due(session, ticket, parse_due(due_on), due_reason, user.email)
    except RequiredByError as error:
        session.rollback()
        raise HTTPException(status_code=400, detail=str(error))
    if changed:
        session.commit()
        session.refresh(ticket)
    return _render_ticket_detail(request, ticket, user, session)


@router.get("/{number}/people", response_class=HTMLResponse, dependencies=[Depends(rate_limited(PEOPLE_SEARCH))])
def find_people_for_requester(
    number: int,
    request: Request,
    q: str = Query("", max_length=100),
    user: User = Depends(require_roles(*AGENT_ROLES)),
    session: Session = Depends(get_session),
):
    """The End user picker (#279): the people picker's answer (app/people_directory.py, the same partial as the mailbox form),
    for an agent who may change this ticket's end user, so the directory is not open to anyone with a ticket link. Unlike the
    mailbox picker it keeps the searching agent and ignores `mailbox_target_blocklist`. When what was typed is an email address
    that no result has, one more choice offers it ("Use {address}"), so someone with no account can still be chosen."""
    ticket = _get_ticket(session, number, user, Access.READ)
    if not may_change_requester(user, ticket, access_context(session, user)):
        raise HTTPException(status_code=403, detail="You cannot change the end user of this ticket")
    error = ""
    try:
        found = people_directory.search(session, user, q, exclude_self=False, use_blocklist=False)
    except people_directory.DirectoryError as problem:
        found, error = [], str(problem)
    typed = typed_address(q)
    return templates.TemplateResponse(
        request, "_people_results.html",
        {
            "people": found, "error": error, "too_short": len(q.strip()) < people_directory.MIN_QUERY_LENGTH,
            "use_address": typed if typed and all((p.mail or "").lower() != typed for p in found) else "",
        },
    )


@router.post("/{number}/requester", response_class=HTMLResponse)
def change_end_user(
    number: int,
    request: Request,
    new_requester: str = Form("", max_length=320),
    new_requester_oid: str = Form("", max_length=100),
    keep_old: Optional[str] = Form(None),
    email_new: Optional[str] = Form(None),
    user: User = Depends(require_roles(*AGENT_ROLES)),
    session: Session = Depends(get_session),
):
    """An agent who works the ticket changes its end user (app/requester_change.py does it; the rule is
    visibility.may_change_requester). The new end user is a directory choice (`new_requester_oid`, fetched again by the server)
    or a typed address (`new_requester`). The old end user is kept as a follower unless unticked; the new one is emailed only
    when ticked."""
    ticket = _get_ticket(session, number, user, Access.READ)
    session.refresh(ticket, with_for_update=True)  # two changes at once must not both start from the same requester
    try:
        outcome = change_requester(
            session, ticket, user, new_requester, object_id=new_requester_oid, keep_old_as_follower=keep_old == "on",
            email_new=email_new == "on",
        )
    except NotAllowed as error:
        session.rollback()
        raise HTTPException(status_code=403, detail=str(error))
    except RequesterChangeError as error:
        # htmx does not swap a 4xx, so the refusal is drawn in the End user box (a plain post keeps the 400).
        session.rollback()
        session.refresh(ticket)
        page = _render_ticket_detail(request, ticket, user, session, notice=f"Not changed: {error}")
        if not is_htmx(request):
            page.status_code = 400
        return page
    session.commit()
    session.refresh(ticket)
    return _render_ticket_detail(request, ticket, user, session, notice="; ".join(outcome.notes) or None)


@router.get("/{number}/enduser", response_class=HTMLResponse)
def enduser_details(
    number: int,
    request: Request,
    # Passive: the page asks by itself as it loads (and again after an action), like the presence check-in.
    user: User = Depends(get_current_user_passively),
    session: Session = Depends(get_session),
):
    """The End user box's Entra details and Call user (#250), loaded by htmx after the ticket page. Looked up live and never
    stored (app/requester_profile.py). The same access check as the ticket page; Call user only for someone who works it."""
    if user.role not in AGENT_ROLES:
        raise HTTPException(status_code=403, detail="Not permitted")
    ticket = _get_ticket(session, number, user, Access.READ)
    can_work = ticket_access(user, ticket, access_context(session, user)) >= Access.WORK
    profile, failed = None, False
    try:
        profile = requester_profile.lookup(session, ticket.requester_email)  # ends the transaction before asking Graph
    except people_directory.DirectoryError:
        failed = True
    return templates.TemplateResponse(
        request, "_enduser_details.html", {"number": number, "profile": profile, "failed": failed, "can_work": can_work},
        headers={"Cache-Control": "no-store"},
    )


@router.post("/{number}/call/{kind}")
def record_call(
    number: int,
    kind: Literal["teams", "phone"],
    user: User = Depends(require_roles(*AGENT_ROLES)),
    session: Session = Depends(get_session),
):
    """The agent clicked Call user or the phone number (static/call-log.js sends this beside the link, which opens whatever
    happens here). Records that a call was started, never that it connected, and no number. Only for someone who works the ticket."""
    ticket = _get_ticket(session, number, user, Access.WORK)
    requester_profile.record_call(session, ticket, user, kind)
    session.commit()
    return Response(status_code=204)


@router.post("/{number}/reassign", response_class=HTMLResponse)
@card_errors("reassign")
def reassign(
    number: int,
    request: Request,
    team_id: int = Form(...),
    agent_id: Optional[str] = Form(None),
    user: User = Depends(require_roles(*AGENT_ROLES)),
    session: Session = Depends(get_session),
):
    """Choose a team, then an agent in it or leave the ticket unassigned there.
    No reason is needed; this is not an escalation."""
    ticket = _get_ticket(session, number, user)
    team = session.get(Team, team_id)
    if team is None:
        raise HTTPException(status_code=400, detail="Choose a team")
    chosen_agent = optional_int(agent_id)
    assignee = session.get(User, chosen_agent) if chosen_agent is not None else None
    if chosen_agent is not None and (assignee is None or assignee.role not in ASSIGNEE_ROLES):
        raise HTTPException(status_code=400, detail="Choose an agent from the list")

    try:
        changed = reassign_ticket(session, ticket, user, team=team, assignee=assignee)
    except TriageError as error:
        session.rollback()
        raise HTTPException(status_code=400, detail=str(error))

    if changed:
        detail = f"{team.name}: {assignee.email if assignee else 'unassigned'}"
        log_action(session, user.email, "ticket", ticket.id, "reassigned", detail)
    session.commit()
    session.refresh(ticket)

    return _render_ticket_detail(request, ticket, user, session)


@router.get("/{number}", response_class=HTMLResponse)
def view_ticket(
    number: int,
    request: Request,
    action: Optional[str] = None,
    edit: Optional[str] = None,
    merged: Optional[str] = Query(None, max_length=200),
    mailed: int = Query(0, ge=0, le=100),
    followed: int = Query(0, ge=0, le=1000),
    user: User = Depends(require_roles(*AGENT_ROLES)),
    session: Session = Depends(get_session),
):
    """The ticket page. `?action=<card>` opens that action's card at the top of the main column and `?edit=<field>` puts one
    box row into its edit form: how the chips and pencils work without scripts (with htmx they fetch this same page and swap
    the card or the box: only that fragment comes back, see `_render_ticket_fragment`). A name that is not an action this ticket
    offers this person opens nothing."""
    ticket = _get_ticket(session, number, user, Access.READ)
    fragment = wants_fragment(request, FRAGMENT_TARGETS)  # a chip, a pencil or a Cancel swapping only what it opens (#411)
    if fragment:
        return _render_ticket_fragment(request, ticket, user, session, fragment, action, edit)
    return _render_ticket_detail(
        request, ticket, user, session, action=action, edit=edit,
        merge_result={"merged": merged, "mailed": mailed, "followed": followed} if merged else None,
    )


@reference_router.get("/t/{number}", response_class=HTMLResponse)
def view_ticket_by_number(
    number: str,
    request: Request,
    user: User = Depends(require_roles(*AGENT_ROLES)),
    session: Session = Depends(get_session),
):
    """Shareable link, e.g. /t/1042. A prefix is accepted and ignored (/t/INC-1042), so
    old links and email subjects still work after a ticket's type changed."""
    ticket = find_ticket(session, number)
    if ticket is None:
        raise HTTPException(status_code=404, detail="No ticket with that number")
    # One canonical address: /tickets/1042 (which also checks access).
    return RedirectResponse(f"/tickets/{ticket.number}", status_code=303)


@router.get("/{number}/canned", response_class=HTMLResponse)
def fill_from_canned(
    number: int,
    request: Request,
    canned_id: Optional[str] = None,
    body: str = "",
    user: User = Depends(require_roles(*AGENT_ROLES)),
    session: Session = Depends(get_session),
):
    """The email box with a canned response added to what the agent has typed so far.
    Only fills the box; the agent edits and sends it through the normal email action."""
    ticket = _get_ticket(session, number, user)
    if not is_triaged(ticket):
        raise HTTPException(status_code=400, detail="Triage the ticket before emailing the requester")
    body = body[:MAX_MESSAGE_LENGTH]
    chosen = optional_int(canned_id)
    if chosen is not None:
        canned = session.get(CannedResponse, chosen)
        if canned is None or not canned.is_active:
            raise HTTPException(status_code=404, detail="That canned response is not available")
        text = fill_canned(canned, ticket, user)
        body = f"{body.rstrip()}\n\n{text}".strip()
        if len(body) > MAX_MESSAGE_LENGTH:
            raise HTTPException(status_code=400, detail="That would make the email too long; shorten what you have written first")
    return templates.TemplateResponse(request, "_email_body.html", {"body": body})


def _ask_for_scheduled_date(
    session: Session, ticket: Ticket, user: User, due_on: Optional[str], due_reason: Optional[str]
) -> None:
    """Every way of choosing Scheduled asks for its date (the Due date) first (app/required_by.py)."""
    try:
        prepare_scheduled(session, ticket, due_on, due_reason, user.email)
    except RequiredByError as error:
        session.rollback()
        raise HTTPException(status_code=400, detail=str(error))


def _check_scheduled_date_given(ticket: Ticket, status_after: Optional[TicketStatus], due_on: Optional[str]) -> None:
    """The preview's own check, so it refuses what the send would: Scheduled with no date anywhere."""
    if status_after == TicketStatus.SCHEDULED and not (due_on or "").strip() and scheduled_date(ticket) is None:
        raise HTTPException(
            status_code=400,
            detail="Scheduled needs a date: enter the Due date" if takes_due_date(ticket.type) else "Scheduled needs a date: enter the Scheduled for date",
        )


def _set_status_from_message(
    session: Session, ticket: Ticket, user: User, new_status: Optional[TicketStatus],
    due_on: Optional[str] = None, due_reason: Optional[str] = None,
) -> None:
    """Applies the status the agent picked on the Reply to user or Add note form (None: no change).
    set_status still has the last word (an untriaged or waiting-for-approval ticket is refused)."""
    if new_status is None:
        return
    if new_status == TicketStatus.SCHEDULED:
        _ask_for_scheduled_date(session, ticket, user, due_on, due_reason)
    previous_status = ticket.status
    try:
        changed = set_status(session, ticket, new_status, user.email)
    except ScheduledNeedsDate:
        raise HTTPException(
            status_code=400,
            detail="Scheduled needs a date: enter the Due date" if takes_due_date(ticket.type) else "Scheduled needs a date: enter the Scheduled for date",
        )
    except (NotTriaged, AwaitingApproval, ResolutionRequired):
        raise HTTPException(status_code=400, detail="That status cannot be set here")
    if changed:
        log_action(
            session, user.email, "ticket", ticket.id, "status_changed",
            f"{previous_status.value} -> {new_status.value}",
        )


def _later_posts(session: Session, ticket: Ticket, user: User, seen: Optional[str], confirm: Optional[str]) -> list:
    """The emails to the requester and internal notes other agents posted after the sender's page was loaded (the hidden `seen`
    field), unless the sender has already said to send anyway. A request with no `seen` gets no check: there is nothing to
    compare with. The email and note composers carry it; the resolve and close
    forms (which also email the requester) do not, so they are not checked. Advisory, not a lock: a message that lands between this check and
    the send is not caught."""
    if confirm:
        return []
    last_seen = optional_int(seen)
    if last_seen is None:
        return []
    return posts_since(session, ticket, user, last_seen)


def _send_warning(
    ticket: Ticket, mode: str, later: list, body: str, fields: list[tuple[str, Optional[str]]], files: list[str],
) -> dict:
    """What the page draws when a send was held back: the agent's text (kept in the composer), who posted what since, and the
    form that resubmits the same send with `confirm` (Send anyway). `fields` are the hidden values that form carries."""
    return {
        "mode": mode,
        "body": body,
        "later": [
            {
                "who": m.sender, "at": m.created_at, "excerpt": excerpt(m.body),
                "email": m.direction == MessageDirection.OUTBOUND and not m.visible_note, "visible": m.visible_note,
            }
            for m in later
        ],
        "action": f"/tickets/{ticket.number}/{'email' if mode == 'email' else 'note'}",
        "fields": [(name, value) for name, value in fields if value not in (None, "")] + [("confirm", "1")],
        "files": files,
        "draft": next((value for name, value in fields if name == "draft" and value), None),
    }


def _busy_warning(
    session: Session, ticket: Ticket, user: User, verb: str, confirm: Optional[str], notes: str,
    fields: list[tuple[str, Optional[str]]],
) -> Optional[dict]:
    """The hold on a Resolve or Close while another agent is doing something on the ticket (not just viewing it), read from live
    presence when the form is posted (#246). None when `confirm` says to go ahead, or nobody else is busy. `fields` are the hidden
    values the "anyway" form resubmits unchanged. Advisory, like the send warning. Bulk resolve is not checked."""
    if confirm:
        return None
    busy = ticket_presence.busy_others(session, ticket, user)
    if not busy:
        return None
    return {
        "verb": verb,
        "who": [f"{item.user.display_name} {item.sentence}" for item in busy],
        "notes": notes,
        "action": f"/tickets/{ticket.number}/{verb.lower()}",
        "fields": [(name, value) for name, value in fields if value not in (None, "")] + [("confirm", "1")],
    }


@router.post("/{number}/presence", response_class=HTMLResponse)
def presence_check_in(
    number: int,
    request: Request,
    activity: str = Form("viewing", max_length=20),
    doing: str = Form("", max_length=400),
    shown: str = Form("", max_length=64),
    # Passive: the page checks in by itself every few seconds, so it is not the person being active; an open tab nobody is
    # looking at must not keep a sign-in alive (same reason as the bell's count, app/auth.py).
    user: User = Depends(get_current_user_passively),
    session: Session = Depends(get_session),
):
    """The ticket page's check-in: records what this agent is doing here and answers with the strip of who else is on the ticket,
    or with nothing (204) when it would read the same as what the page already shows (`shown`), so the live region is left
    alone. Agents only, and only for a ticket they can open."""
    if user.role not in ticket_presence.AGENT_ROLES:
        raise HTTPException(status_code=403, detail="Not permitted")
    ticket = _get_ticket(session, number, user, Access.READ)
    ticket_presence.check_in(session, ticket, user, activity, doing)
    session.commit()
    others = ticket_presence.others_here(session, ticket, user)
    now_shown = ticket_presence.digest(others)
    if now_shown == shown:
        return Response(status_code=204, headers={"Cache-Control": "no-store"})
    return templates.TemplateResponse(
        request, "_presence_strip.html", {"others": others, "shown": now_shown}, headers={"Cache-Control": "no-store"}
    )


@router.post("/{number}/presence/leave")
def presence_leave(
    number: int,
    user: User = Depends(get_current_user_passively),  # a beacon sent as the page closes
    session: Session = Depends(get_session),
):
    """The page was closed or left (navigator.sendBeacon on pagehide): this agent's row goes now instead of after the
    gone-after time. It only ever removes the caller's own row, so it needs no access check."""
    if user.role in ticket_presence.AGENT_ROLES:
        ticket = get_by_number(session, number)
        if ticket is not None:
            ticket_presence.leave(session, ticket, user)
            session.commit()
    return Response(status_code=204)


@router.post("/{number}/email/preview", response_class=HTMLResponse)
def preview_email_user(
    number: int,
    request: Request,
    body: str = Form(..., max_length=MAX_MESSAGE_LENGTH),
    cc_form: Optional[str] = Form(None),
    cc: list[str] = Form(default=[]),
    next_status: Optional[str] = Form(None),
    due_on: Optional[str] = Form(None, max_length=20),
    due_reason: Optional[str] = Form(None, max_length=600),
    seen: Optional[str] = Form(None, max_length=20),
    files: list[UploadFile] = File(default=[]),
    file_names: list[str] = Form(default=[]),
    user: User = Depends(require_roles(*AGENT_ROLES)),
    session: Session = Depends(get_session),
    storage: Storage = Depends(get_storage),
):
    """The "are you sure?" step before a message goes to the requester: who it goes to (and whether by email or in Teams), who
    is copied, the subject and the text, the files, and what it does to the ticket. Sends and records nothing about the
    ticket; the files are checked (the rules of every stored file, and one email's size) and held with the draft until the
    preview is confirmed, kept editing or expires (app/reply_files.py). The checks are the send's own, so what is
    previewed is what would go."""
    ticket = _get_ticket(session, number, user)
    try:
        preview = preview_email(session, ticket, body, cc_emails=cc if cc_form else None, next_status=next_status, author=user)
    except NotTriaged:
        raise HTTPException(status_code=400, detail="Triage the ticket before emailing the requester")
    except EmptyEmail:
        raise HTTPException(status_code=400, detail="Write the email first")
    except UnknownRecipient as error:
        raise HTTPException(status_code=400, detail=f"Not a follower of this ticket: {error}")
    except BadStatusChoice as error:
        raise HTTPException(status_code=400, detail=str(error))
    _check_scheduled_date_given(ticket, preview.status_after, due_on)
    try:
        new_files = reply_files.read_uploads(session, files, file_names, email=True)
    except reply_files.FilesRefused as error:
        raise HTTPException(status_code=400, detail=str(error))
    draft = reply_files.hold(session, storage, ticket, user, new_files)
    session.commit()  # the draft's files outlive this request; nothing else is recorded
    preview.files = [(item.filename, len(item.data)) for item in new_files]
    return templates.TemplateResponse(
        request,
        "_email_preview.html",
        {
            "ticket": ticket,
            "preview": preview,
            "draft": draft,
            "cc_form": bool(cc_form),
            "ticked": cc,
            "next_status": next_status,
            "due_on": due_on,
            "due_reason": due_reason,
            "seen": seen,
        },
    )


@router.post("/{number}/email/discard", response_class=HTMLResponse)
def discard_email_draft(
    number: int,
    draft: str = Form(..., max_length=100),
    user: User = Depends(require_roles(*AGENT_ROLES)),
    session: Session = Depends(get_session),
):
    """Keep editing: the files held for the preview that was just closed are dropped now, not left to expire. Also the send
    warning's Cancel. Only ever the caller's own draft, so reading access is enough (a note-only agent can cancel too)."""
    ticket = _get_ticket(session, number, user, Access.READ)
    reply_files.discard(session, ticket, user, draft)
    session.commit()
    return HTMLResponse("")


@router.post("/{number}/email", response_class=HTMLResponse)
@card_errors("email")
def email_user(
    number: int,
    request: Request,
    body: str = Form("", max_length=MAX_MESSAGE_LENGTH),
    cc_form: Optional[str] = Form(None),
    cc: list[str] = Form(default=[]),
    next_status: Optional[str] = Form(None),
    due_on: Optional[str] = Form(None, max_length=20),
    due_reason: Optional[str] = Form(None, max_length=600),
    draft: Optional[str] = Form(None, max_length=100),
    seen: Optional[str] = Form(None, max_length=20),
    confirm: Optional[str] = Form(None, max_length=5),
    user: User = Depends(require_roles(*AGENT_ROLES)),
    session: Session = Depends(get_session),
    storage: Storage = Depends(get_storage),
):
    """Send the requester a message, copying the followers the agent left ticked. "draft" names the files held
    at the preview (app/reply_files.py): they are attached to the message and the held copies removed.
    Not available until the ticket is triaged. "cc_form" is sent by the page's form
    so that ticking nobody means copying nobody; a request without it copies every
    follower. "next_status" is the status the agent picked in the form (Awaiting user unless they
    chose otherwise); a request without it gets the same default.

    "seen" is the newest message id the agent's page showed. If another agent has emailed the requester or added a note since,
    nothing is sent: the page comes back with the text kept and a warning (Send anyway resubmits with "confirm")."""
    ticket = _get_ticket(session, number, user)

    later = _later_posts(session, ticket, user, seen, confirm) if is_triaged(ticket) else []
    if later:
        names = [row.filename for row in reply_files.held(session, ticket, user, draft)]
        fields = [("body", body), ("cc_form", cc_form), *[("cc", address) for address in cc], ("next_status", next_status),
                  ("due_on", due_on), ("due_reason", due_reason), ("draft", draft)]
        return _render_ticket_detail(request, ticket, user, session, compose=_send_warning(ticket, "email", later, body, fields, names))

    held_rows = reply_files.held(session, ticket, user, draft, lock=True)
    if draft and not held_rows:
        raise HTTPException(status_code=400, detail="The files for this message are no longer held. Preview the message again.")
    try:
        new_files = reply_files.take(storage, held_rows)
        reply_files.check_email_size(session, [len(item.data) for item in new_files])
    except reply_files.FilesRefused as error:
        raise HTTPException(status_code=400, detail=str(error))
    try:
        email_requester(
            session, ticket, user, body, cc_emails=cc if cc_form else None, bell=False, files=new_files, storage=storage,
        )
    except NotTriaged:
        raise HTTPException(status_code=400, detail="Triage the ticket before emailing the requester")
    except EmptyEmail:
        raise HTTPException(status_code=400, detail="Write the email first")
    except UnknownRecipient as error:
        raise HTTPException(status_code=400, detail=f"Not a follower of this ticket: {error}")

    # Checked after the message, like the preview, so both give the same error for the same input;
    # a refusal here leaves nothing behind, since the request is not committed.
    try:
        new_status = chosen_status(session, ticket, next_status, default_status_after_email(ticket))
    except BadStatusChoice as error:
        raise HTTPException(status_code=400, detail=str(error))

    status_before = ticket.status
    _set_status_from_message(session, ticket, user, new_status, due_on, due_reason)
    # The requester's bell (#130): when this moved the ticket to Awaiting user, "waiting for your reply" says an agent
    # wrote, so whoever has that on gets only it.
    moved_to_awaiting = status_before != TicketStatus.AWAITING_USER and ticket.status == TicketStatus.AWAITING_USER
    notify_agent_emailed(session, ticket, user.email, instead_of=AWAITING_YOU if moved_to_awaiting else None)
    log_action(session, user.email, "ticket", ticket.id, "emailed_requester", body[:200])
    reply_files.release(session, held_rows)  # the files are attached now, so the stored copies stay
    session.commit()
    session.refresh(ticket)

    # The email itself was queued by email_requester (app/outbox.py) in the transaction above; the
    # worker's mail-out job sends it (app/mail.py).

    return _render_ticket_detail(request, ticket, user, session)


@router.post("/{number}/note", response_class=HTMLResponse)
@card_errors("note")
def add_ticket_note(
    number: int,
    request: Request,
    body: str = Form("", max_length=MAX_MESSAGE_LENGTH),
    next_status: Optional[str] = Form(None),
    due_on: Optional[str] = Form(None, max_length=20),
    due_reason: Optional[str] = Form(None, max_length=600),
    draft: Optional[str] = Form(None, max_length=100),
    seen: Optional[str] = Form(None, max_length=20),
    confirm: Optional[str] = Form(None, max_length=5),
    visible_to_requester: Optional[str] = Form(None, max_length=5),
    files: list[UploadFile] = File(default=[]),
    file_names: list[str] = Form(default=[]),
    user: User = Depends(require_roles(*AGENT_ROLES)),
    session: Session = Depends(get_session),
    storage: Storage = Depends(get_storage),
):
    """An internal note, visible to agents only; its files are too (never in the portal or an email). Allowed at any stage, including
    on an untriaged ticket the agent has not claimed, and never triages it. With "visible_to_requester" (the eye toggle, #254) it is
    instead a note the requester sees in the portal (`add_visible_note`): never emailed, never sent to Teams, no bell, held back
    until the ticket is triaged, and for an agent who works the ticket only. The agent may also pick
    the ticket's next status; left alone, a note never changes it. Like the email, it is held back with a warning when another
    agent emailed the requester or added a note after the agent's page was loaded ("seen"); the files chosen are held with
    the draft (app/reply_files.py) so Send anyway still attaches them."""
    ticket = _get_ticket(session, number, user, Access.READ)
    levels = access_context(session, user)
    if not may_add_note(user, ticket, levels):
        raise NoTicketAccess()
    if not body.strip():
        raise HTTPException(status_code=400, detail="Write the note first")  # a refusal the card shows, not a bare 422
    visible = bool(visible_to_requester)
    if visible and ticket_access(user, ticket, levels) < Access.WORK:
        raise HTTPException(status_code=403, detail="Only an agent who works this ticket can make a note visible to the requester")
    try:
        new_status = chosen_status(session, ticket, next_status, ticket.status)
    except BadStatusChoice as error:
        raise HTTPException(status_code=400, detail=str(error))
    if new_status is not None:
        require_access(user, ticket, levels, Access.WORK)  # changing status needs more than reading

    try:
        new_files = reply_files.read_uploads(session, files, file_names)
    except reply_files.FilesRefused as error:
        raise HTTPException(status_code=400, detail=str(error))
    held_rows = reply_files.held(session, ticket, user, draft, lock=True)
    if draft and not held_rows:
        raise HTTPException(status_code=400, detail="The files for this note are no longer held. Add the note again.")
    later = _later_posts(session, ticket, user, seen, confirm)
    if later:
        # Only files are held (hold() also drops this agent's other unconfirmed draft, an email preview's files).
        if held_rows and not new_files:
            token = draft
        elif held_rows or new_files:  # files chosen on a second round join the ones already held, under one new token
            try:
                again = reply_files.take(storage, held_rows)
            except reply_files.FilesRefused as error:
                raise HTTPException(status_code=400, detail=str(error))
            token = reply_files.hold(session, storage, ticket, user, again + new_files)
        else:
            token = None
        session.commit()  # the held files outlive this request; nothing else is recorded
        names = [row.filename for row in held_rows] + [item.filename for item in new_files]
        fields = [("body", body), ("next_status", next_status), ("due_on", due_on), ("due_reason", due_reason), ("draft", token),
                  ("visible_to_requester", "1" if visible else None)]
        warning = _send_warning(ticket, "note", later, body, fields, names)
        warning["visible"] = visible
        return _render_ticket_detail(request, ticket, user, session, compose=warning)
    try:
        new_files = reply_files.take(storage, held_rows) + new_files
    except reply_files.FilesRefused as error:
        raise HTTPException(status_code=400, detail=str(error))
    if new_status == TicketStatus.SCHEDULED:
        _ask_for_scheduled_date(session, ticket, user, due_on, due_reason)  # before the note, so a refusal leaves nothing
    if visible:
        note = add_visible_note(session, ticket, user, body, files=new_files, storage=storage)
        log_action(session, user.email, "ticket", ticket.id, "visible_note_added", body[:200])
    else:
        note = add_note(session, ticket, user, body, files=new_files, storage=storage)
        log_action(session, user.email, "ticket", ticket.id, "note_added", body[:200])
    _set_status_from_message(session, ticket, user, new_status, due_on, due_reason)
    notify_mentions(session, ticket, note, user)
    reply_files.release(session, held_rows)  # the files are attached now, so the stored copies stay
    session.commit()
    session.refresh(ticket)

    return _render_ticket_detail(request, ticket, user, session)

@router.post("/{number}/status", response_class=HTMLResponse)
def change_status(
    number: int,
    request: Request,
    status: TicketStatus = Form(...),
    due_on: Optional[str] = Form(None, max_length=20),
    due_reason: Optional[str] = Form(None, max_length=600),
    user: User = Depends(require_roles(*AGENT_ROLES)),
    session: Session = Depends(get_session),
):
    ticket = _get_ticket(session, number, user)
    if status == TicketStatus.NEW:
        raise HTTPException(status_code=400, detail="A ticket only starts in New; it leaves New by being triaged")
    if (
        status == TicketStatus.SCHEDULED and ticket.triaged_at is not None
        # Choosing Scheduled again on an incident, major incident or problem that is already Scheduled moves its
        # Scheduled-for date (a service request's Due date moves in its own Due box).
        and (ticket.status != TicketStatus.SCHEDULED or not takes_due_date(ticket.type))
        and not has_sub_tickets(session, ticket)  # an original follows its parts: check_manual_status says so below
    ):
        # Scheduled is a plan for a day: ask for it first (a reopen to Scheduled included).
        _ask_for_scheduled_date(session, ticket, user, due_on, due_reason)

    if ticket.status == TicketStatus.RESOLVED and status not in FINISHED_STATUSES and not has_sub_tickets(session, ticket):
        # Taking a resolved ticket back to an open status is a reopen: counted, recorded with a reason
        # and the assignee is told (app/reopening.py).
        try:
            reopen_ticket(session, ticket, user.email, "Status set by hand", status=status, tell_assignee=True)
        except ReopenError as error:
            session.rollback()
            raise HTTPException(status_code=400, detail=str(error))
        session.commit()
        session.refresh(ticket)
        return _render_ticket_detail(request, ticket, user, session)
    try:
        check_manual_status(session, ticket, status)
    except SplitError as error:
        raise HTTPException(status_code=400, detail=str(error))
    previous_status = ticket.status
    if (
        status == TicketStatus.CLOSED
        and previous_status not in (TicketStatus.RESOLVED, TicketStatus.AWAITING_APPROVAL, TicketStatus.CLOSED)
        and ticket.triaged_at is not None
    ):
        # Closing directly needs closing notes and emails the requester, with a preview first (#131).
        raise HTTPException(status_code=400, detail="Use the Close action: it needs closing notes and emails the requester")
    try:
        changed = set_status(session, ticket, status, user.email)
    except NotTriaged:
        raise HTTPException(status_code=400, detail="Triage the ticket before changing its status")
    except ClosingNeedsNotes:
        raise HTTPException(status_code=400, detail="Closing a ticket needs resolution notes")
    except AwaitingApproval:
        raise HTTPException(status_code=400, detail="This request is waiting for its approvers; its status changes when they decide")
    except ResolutionRequired:
        raise HTTPException(status_code=400, detail="Use the Resolve action to resolve a ticket: it needs resolution notes")
    except ScheduledNeedsDate:
        raise HTTPException(status_code=400, detail="Scheduled needs a date: enter the Due date")
    if changed:
        log_action(session, user.email, "ticket", ticket.id, "status_changed", f"{previous_status.value} -> {status.value}")
    session.commit()
    session.refresh(ticket)

    return _render_ticket_detail(request, ticket, user, session)


def _tell_msp(ticked: Optional[str], offered: Optional[str]) -> Optional[bool]:
    """The tick box about telling the MSP: True ticked, False shown and unticked (the form says it was shown), None never shown."""
    return True if ticked else (False if offered else None)


def _msp_offer(session: Session, ticket: Ticket, user: User, outcome: str) -> dict:
    """What a resolve, close or take-back preview offers about the MSP (app/msp_actions.py): the "no longer needed" email, and the
    linked tickets that are With MSP through this one. Each is ticked by default in the preview."""
    return {
        "msp_release": compose_release(session, ticket, outcome, user),
        "msp_linked": linked_with_msp_through(session, ticket, user),
        "msp_outcome": outcome,
    }


@router.post("/{number}/resolve/preview", response_class=HTMLResponse)
def preview_resolve(
    number: int,
    request: Request,
    resolution_notes: str = Form("", max_length=MAX_MESSAGE_LENGTH + 1000),
    cc_form: Optional[str] = Form(None),
    cc: list[str] = Form(default=[]),
    training_would_help: Optional[str] = Form(None, max_length=5),
    user: User = Depends(require_roles(*AGENT_ROLES)),
    session: Session = Depends(get_session),
):
    """The "are you sure?" step before resolving: the notes, the resolution email (who gets it, who
    is copied, the subject and the text) and what resolving does. Records and sends nothing."""
    ticket = _get_ticket(session, number, user)
    try:
        preview = preview_resolution(session, ticket, resolution_notes, cc_emails=cc if cc_form else None, author=user)
    except ResolveError as error:
        raise HTTPException(status_code=400, detail=str(error))
    except UnknownRecipient as error:
        raise HTTPException(status_code=400, detail=f"Not a follower of this ticket: {error}")
    return templates.TemplateResponse(
        request,
        "_resolve_preview.html",
        {
            "ticket": ticket,
            "preview": preview,
            "notes": resolution_notes.strip(),
            "cc_form": bool(cc_form),
            "ticked": cc,
            "training_would_help": bool(training_would_help),
            **_msp_offer(session, ticket, user, OUTCOME_RESOLVED),
        },
    )


@router.post("/{number}/resolve", response_class=HTMLResponse)
@card_errors("resolve")
def resolve(
    number: int,
    request: Request,
    resolution_notes: str = Form("", max_length=MAX_MESSAGE_LENGTH + 1000),
    cc_form: Optional[str] = Form(None),
    cc: list[str] = Form(default=[]),
    tell_msp: Optional[str] = Form(None),
    msp_offered: Optional[str] = Form(None),
    take_back_linked: Optional[str] = Form(None),
    training_would_help: Optional[str] = Form(None, max_length=5),
    confirm: Optional[str] = Form(None, max_length=5),
    user: User = Depends(require_roles(*AGENT_ROLES)),
    session: Session = Depends(get_session),
):
    """Resolve the ticket with notes (required). Emails the requester, copying the followers the
    agent left ticked, through app/resolution.py. The two MSP tick boxes of the preview (tell the MSP it is no
    longer needed; take back the linked tickets that went With MSP with this one) are app/msp_actions.py's."""
    ticket = _get_ticket(session, number, user)
    hold = _busy_warning(
        session, ticket, user, "Resolve", confirm, resolution_notes.strip(),
        [("resolution_notes", resolution_notes), ("cc_form", cc_form), *[("cc", address) for address in cc], ("tell_msp", tell_msp),
         ("msp_offered", msp_offered), ("take_back_linked", take_back_linked), ("training_would_help", training_would_help)],
    )
    if hold:
        return _render_ticket_detail(request, ticket, user, session, hold=hold)
    try:
        resolve_ticket(
            session, ticket, user, resolution_notes, cc_emails=cc if cc_form else None,
            tell_msp=_tell_msp(tell_msp, msp_offered), take_back_linked=bool(take_back_linked),
            training_would_help=bool(training_would_help),
        )
    except ResolveError as error:
        session.rollback()
        raise HTTPException(status_code=400, detail=str(error))
    except UnknownRecipient as error:
        session.rollback()
        raise HTTPException(status_code=400, detail=f"Not a follower of this ticket: {error}")
    session.commit()
    session.refresh(ticket)
    return _render_ticket_detail(request, ticket, user, session)


@router.post("/{number}/close/preview", response_class=HTMLResponse)
def preview_close(
    number: int,
    request: Request,
    closing_notes: str = Form("", max_length=MAX_MESSAGE_LENGTH + 1000),
    cc_form: Optional[str] = Form(None),
    cc: list[str] = Form(default=[]),
    user: User = Depends(require_roles(*AGENT_ROLES)),
    session: Session = Depends(get_session),
):
    """The "are you sure?" step before closing a ticket that was not resolved: the notes and the closed email
    (who gets it, who is copied, the subject and the text). Records and sends nothing."""
    ticket = _get_ticket(session, number, user)
    try:
        preview = preview_closing(session, ticket, closing_notes, cc_emails=cc if cc_form else None, author=user)
    except CloseError as error:
        raise HTTPException(status_code=400, detail=str(error))
    except UnknownRecipient as error:
        raise HTTPException(status_code=400, detail=f"Not a follower of this ticket: {error}")
    return templates.TemplateResponse(
        request,
        "_close_preview.html",
        {
            "ticket": ticket, "preview": preview, "notes": closing_notes.strip(), "cc_form": bool(cc_form), "ticked": cc,
            **_msp_offer(session, ticket, user, OUTCOME_CLOSED),
        },
    )


@router.post("/{number}/close", response_class=HTMLResponse)
@card_errors("close")
def close(
    number: int,
    request: Request,
    closing_notes: str = Form("", max_length=MAX_MESSAGE_LENGTH + 1000),
    cc_form: Optional[str] = Form(None),
    cc: list[str] = Form(default=[]),
    tell_msp: Optional[str] = Form(None),
    msp_offered: Optional[str] = Form(None),
    take_back_linked: Optional[str] = Form(None),
    confirm: Optional[str] = Form(None, max_length=5),
    user: User = Depends(require_roles(*AGENT_ROLES)),
    session: Session = Depends(get_session),
):
    """Close a ticket that was not resolved, with notes (required). Emails the requester, copying the
    followers the agent left ticked, through app/closing.py. The MSP tick boxes are as for resolving."""
    ticket = _get_ticket(session, number, user)
    hold = _busy_warning(
        session, ticket, user, "Close", confirm, closing_notes.strip(),
        [("closing_notes", closing_notes), ("cc_form", cc_form), *[("cc", address) for address in cc], ("tell_msp", tell_msp),
         ("msp_offered", msp_offered), ("take_back_linked", take_back_linked)],
    )
    if hold:
        return _render_ticket_detail(request, ticket, user, session, hold=hold)
    try:
        close_ticket(
            session, ticket, user, closing_notes, cc_emails=cc if cc_form else None,
            tell_msp=_tell_msp(tell_msp, msp_offered), take_back_linked=bool(take_back_linked),
        )
    except CloseError as error:
        session.rollback()
        raise HTTPException(status_code=400, detail=str(error))
    except UnknownRecipient as error:
        session.rollback()
        raise HTTPException(status_code=400, detail=f"Not a follower of this ticket: {error}")
    session.commit()
    session.refresh(ticket)
    return _render_ticket_detail(request, ticket, user, session)


@router.post("/{number}/reopen", response_class=HTMLResponse)
@card_errors("reopen")
def reopen(
    number: int,
    request: Request,
    reason: str = Form("", max_length=MAX_REASON_LENGTH + 500),
    user: User = Depends(require_roles(*AGENT_ROLES)),
    session: Session = Depends(get_session),
):
    """Reopen a resolved ticket, with the reason. It goes back to In progress (Open if nobody is assigned)
    and the assigned agent is told, through app/reopening.py."""
    ticket = _get_ticket(session, number, user)
    try:
        reopen_ticket(session, ticket, user.email, reason)
    except ReopenError as error:
        session.rollback()
        raise HTTPException(status_code=400, detail=str(error))
    session.commit()
    session.refresh(ticket)
    return _render_ticket_detail(request, ticket, user, session)


@router.post("/{number}/reclose", response_class=HTMLResponse)
@card_errors("reclose")
def reclose(
    number: int,
    request: Request,
    reason: str = Form("", max_length=100),
    user: User = Depends(require_roles(*AGENT_ROLES)),
    session: Session = Depends(get_session),
):
    """Close a reopened ticket again with one of the fixed reasons (said thanks, duplicate, raised
    separately, reopened in error)."""
    ticket = _get_ticket(session, number, user)
    try:
        reclose_ticket(session, ticket, user.email, reason)
    except ReopenError as error:
        session.rollback()
        raise HTTPException(status_code=400, detail=str(error))
    session.commit()
    session.refresh(ticket)
    return _render_ticket_detail(request, ticket, user, session)


@router.post("/{number}/approval/waive", response_class=HTMLResponse)
def waive_approval(
    number: int,
    request: Request,
    user: User = Depends(require_roles(UserRole.SUPER_ADMIN)),
    session: Session = Depends(get_session),
):
    """A super admin lets a request through without waiting for its remaining approvers (one has
    left, say). Agents cannot: approval is a control, so skipping it is a super admin's call."""
    ticket = _get_ticket(session, number, user)
    try:
        waive(session, ticket, user)
    except ApprovalError as error:
        raise HTTPException(status_code=400, detail=str(error))
    log_action(session, user.email, "ticket", ticket.id, "approval_waived", ticket.tag)
    session.commit()
    session.refresh(ticket)
    return _render_ticket_detail(request, ticket, user, session)


@router.post("/{number}/assign", response_class=HTMLResponse)
@card_errors("assign")
def assign_ticket(
    number: int,
    request: Request,
    agent_id: Optional[int] = Form(None),
    user: User = Depends(require_roles(*AGENT_ROLES)),
    session: Session = Depends(get_session),
):
    ticket = _get_ticket(session, number, user, Access.READ)

    if user.role == UserRole.AGENT or (user.role == UserRole.SUPER_ADMIN and agent_id is None):
        # Assign to me: an agent always; a super admin when they name nobody (#288), through the same rule.
        levels = access_context(session, user)
        if not may_self_assign(user, ticket, levels):
            if ticket_access(user, ticket, levels) >= Access.WORK and ticket.assigned_agent_id is not None:
                raise HTTPException(status_code=400, detail="This ticket is assigned to someone else. Use Re-assign.")
            if user.role == UserRole.SUPER_ADMIN:
                raise HTTPException(status_code=400, detail="You are not a member of the ticket's team")
            raise NoTicketAccess()
        target_agent = user
    else:
        if agent_id is None:
            raise HTTPException(status_code=400, detail="agent_id is required")
        target_agent = session.get(User, agent_id)
        if target_agent is None or target_agent.id not in {agent.id for agent in assignable_agents(session, ticket)}:
            raise HTTPException(status_code=400, detail="Agent must be a member of the ticket's team")

    if ticket.assigned_agent_id == target_agent.id:
        return _render_ticket_detail(request, ticket, user, session)

    previous_agent = session.get(User, ticket.assigned_agent_id) if ticket.assigned_agent_id else None
    ticket.assigned_agent_id = target_agent.id
    ticket.updated_at = datetime.now(timezone.utc)
    session.add(ticket)
    record_event(
        session, ticket, EVENT_ASSIGNED, user.email,
        from_value=previous_agent.email if previous_agent else None,
        to_value=target_agent.email,
    )
    log_action(session, user.email, "ticket", ticket.id, "assigned", target_agent.email)
    notify_assigned(session, ticket, target_agent, user.email)
    session.commit()
    session.refresh(ticket)

    return _render_ticket_detail(request, ticket, user, session)


@router.post("/{number}/escalate", response_class=HTMLResponse)
@card_errors("escalate")
def escalate_ticket(
    number: int,
    request: Request,
    reason: str = Form(..., max_length=MAX_MESSAGE_LENGTH),
    user: User = Depends(require_roles(*AGENT_ROLES)),
    session: Session = Depends(get_session),
):
    """Sends a triaged ticket to the escalation target of its category. The agent does
    not pick the team (re-assign is for that). Needs a reason."""
    ticket = _get_ticket(session, number, user)
    try:
        escalate(session, ticket, user, reason)
    except EscalationError as error:
        raise HTTPException(status_code=400, detail=str(error))
    session.commit()
    session.refresh(ticket)

    return _render_ticket_detail(request, ticket, user, session)


@router.post("/{number}/send-to-msp/preview", response_class=HTMLResponse)
def preview_send_to_msp(
    number: int,
    request: Request,
    reason: str = Form("", max_length=MAX_MESSAGE_LENGTH),
    scope: str = Form("thread", max_length=20),
    user: User = Depends(require_roles(*AGENT_ROLES)),
    session: Session = Depends(get_session),
):
    """The "are you sure?" step before sending a ticket to the MSP: the email exactly as it will go, who is copied,
    what the requester is told, and what sending does. Records and sends nothing."""
    ticket = _get_ticket(session, number, user)
    if not reason.strip():
        raise HTTPException(status_code=400, detail="Say why it is being sent to the MSP")
    try:
        preview = compose_msp(session, ticket, scope=scope, reason=reason, actor=user)
    except MspError as error:
        raise HTTPException(status_code=400, detail=str(error))
    linked = linked_to_mark(session, ticket, user)
    return templates.TemplateResponse(
        request, "_msp_preview.html", {"ticket": ticket, "preview": preview, "reason": reason.strip(), "linked": linked}
    )


@router.post("/{number}/send-to-msp", response_class=HTMLResponse)
@card_errors("msp")
def send_ticket_to_msp(
    number: int,
    request: Request,
    reason: str = Form("", max_length=MAX_MESSAGE_LENGTH),
    scope: str = Form("thread", max_length=20),
    digest: Optional[str] = Form(None, max_length=64),
    mark_linked: Optional[str] = Form(None),
    tell_linked_requesters: Optional[str] = Form(None),
    linked_digest: Optional[str] = Form(None, max_length=64),
    user: User = Depends(require_roles(*AGENT_ROLES)),
    session: Session = Depends(get_session),
):
    """Sends the ticket to the MSP (the same action as escalating to an MSP-target category), with a reason.
    The ticket stays in its team, With MSP. For a Major Incident or Problem the preview's two boxes mark the linked tickets
    With MSP and tell their requesters (app/msp_actions.py); `linked_digest` fingerprints the list the preview showed."""
    ticket = _get_ticket(session, number, user)
    try:
        send_with_linked(
            session, ticket, user, reason, scope, expect_digest=digest, mark_linked_too=bool(mark_linked),
            tell_requesters=bool(tell_linked_requesters), expect_linked_digest=linked_digest,
        )
    except MspError as error:
        session.rollback()
        raise HTTPException(status_code=400, detail=str(error))
    session.commit()
    session.refresh(ticket)
    return _render_ticket_detail(request, ticket, user, session)


@router.post("/{number}/take-back-from-msp/preview", response_class=HTMLResponse)
def preview_take_back(
    number: int,
    request: Request,
    user: User = Depends(require_roles(*AGENT_ROLES)),
    session: Session = Depends(get_session),
):
    """The step before taking a ticket back from the MSP: where it goes, the "no longer needed" email to the MSP
    (ticked by default) and the linked tickets that went With MSP with it. Records and sends nothing."""
    ticket = _get_ticket(session, number, user)
    try:
        check_can_take_back(session, ticket)
    except MspError as error:
        raise HTTPException(status_code=400, detail=str(error))
    return templates.TemplateResponse(
        request, "_msp_take_back_preview.html",
        {
            "ticket": ticket, "goes_to": "In progress" if ticket.assigned_agent_id is not None else "Open",
            **_msp_offer(session, ticket, user, OUTCOME_TAKEN_BACK),
        },
    )


@router.post("/{number}/take-back-from-msp", response_class=HTMLResponse)
@card_errors("takeback")
def take_back_from_msp_route(
    number: int,
    request: Request,
    tell_msp: Optional[str] = Form(None),
    msp_offered: Optional[str] = Form(None),
    take_back_linked: Optional[str] = Form(None),
    user: User = Depends(require_roles(*AGENT_ROLES)),
    session: Session = Depends(get_session),
):
    """Takes a With MSP ticket back: In progress if it is assigned, else Open. As ticked, tells the MSP it is no longer
    needed and takes back the linked tickets that went With MSP with it."""
    ticket = _get_ticket(session, number, user)
    try:
        take_back_from_msp(
            session, ticket, user, tell_msp=_tell_msp(tell_msp, msp_offered), take_back_linked_too=bool(take_back_linked)
        )
    except MspError as error:
        session.rollback()
        raise HTTPException(status_code=400, detail=str(error))
    session.commit()
    session.refresh(ticket)
    return _render_ticket_detail(request, ticket, user, session)


@router.post("/{number}/reactions/dismiss", response_class=HTMLResponse)
def dismiss_negative_reaction(
    number: int,
    request: Request,
    user: User = Depends(require_roles(*AGENT_ROLES)),
    session: Session = Depends(get_session),
):
    """An agent who can work the ticket dismisses its red Negative reaction chip (#298). It shows again on a new negative reaction."""
    ticket = _get_ticket(session, number, user)
    dismiss_negative(session, ticket, user)
    session.commit()
    session.refresh(ticket)
    return _render_ticket_detail(request, ticket, user, session)


@router.post("/{number}/msp-hold", response_class=HTMLResponse)
def msp_hold(
    number: int,
    request: Request,
    user: User = Depends(require_roles(*AGENT_ROLES)),
    session: Session = Depends(get_session),
):
    """The assigned agent keeps the ticket out of the automatic MSP handoff until it is released."""
    ticket = _get_ticket(session, number, user)
    try:
        hold_ticket(session, ticket, user)
    except MspError as error:
        raise HTTPException(status_code=400, detail=str(error))
    session.commit()
    session.refresh(ticket)
    return _render_ticket_detail(request, ticket, user, session)


@router.post("/{number}/msp-hold/release", response_class=HTMLResponse)
def msp_hold_release(
    number: int,
    request: Request,
    user: User = Depends(require_roles(*AGENT_ROLES)),
    session: Session = Depends(get_session),
):
    ticket = _get_ticket(session, number, user)
    try:
        release_hold(session, ticket, user)
    except MspError as error:
        raise HTTPException(status_code=400, detail=str(error))
    session.commit()
    session.refresh(ticket)
    return _render_ticket_detail(request, ticket, user, session)


def _pending_msp_message(session: Session, ticket: Ticket, message_id: int) -> Message:
    message = session.get(Message, message_id)
    if message is None or message.ticket_id != ticket.id:
        raise HTTPException(status_code=404, detail="Message not found")
    return message


@router.post("/{number}/msp-forward/{message_id}/preview", response_class=HTMLResponse)
def preview_msp_forward(
    number: int,
    message_id: int,
    request: Request,
    user: User = Depends(require_roles(*AGENT_ROLES)),
    session: Session = Depends(get_session),
):
    """The step before passing an MSP message on to a user it left off: the email exactly as it will go."""
    ticket = _get_ticket(session, number, user)
    message = _pending_msp_message(session, ticket, message_id)
    try:
        preview = compose_forward(session, ticket, message)
    except MspError as error:
        raise HTTPException(status_code=400, detail=str(error))
    return templates.TemplateResponse(
        request, "_msp_forward_preview.html", {"ticket": ticket, "message": message, "preview": preview}
    )


@router.post("/{number}/msp-forward/{message_id}", response_class=HTMLResponse)
def msp_forward(
    number: int,
    message_id: int,
    request: Request,
    digest: Optional[str] = Form(None, max_length=64),
    user: User = Depends(require_roles(*AGENT_ROLES)),
    session: Session = Depends(get_session),
):
    ticket = _get_ticket(session, number, user)
    message = _pending_msp_message(session, ticket, message_id)
    try:
        forward_message(session, ticket, message, user, expect_digest=digest)
    except MspError as error:
        session.rollback()
        raise HTTPException(status_code=400, detail=str(error))
    session.commit()
    session.refresh(ticket)
    return _render_ticket_detail(request, ticket, user, session)


@router.post("/{number}/msp-forward/{message_id}/dismiss", response_class=HTMLResponse)
def msp_forward_dismiss(
    number: int,
    message_id: int,
    request: Request,
    user: User = Depends(require_roles(*AGENT_ROLES)),
    session: Session = Depends(get_session),
):
    ticket = _get_ticket(session, number, user)
    message = _pending_msp_message(session, ticket, message_id)
    try:
        dismiss_forward(session, ticket, message, user)
    except MspError as error:
        session.rollback()
        raise HTTPException(status_code=400, detail=str(error))
    session.commit()
    session.refresh(ticket)
    return _render_ticket_detail(request, ticket, user, session)


@router.post("/{number}/link", response_class=HTMLResponse)
@card_errors("link")
def link(
    number: int,
    request: Request,
    parent_number: str = Form(..., max_length=40),
    user: User = Depends(require_roles(*AGENT_ROLES)),
    session: Session = Depends(get_session),
):
    """Links this ticket under a Major Incident or Problem, given by number (1042, or INC-1042). The agent
    works this ticket and must be able to see the parent."""
    ticket = _get_ticket(session, number, user)
    parent = find_ticket(session, parent_number)
    # The same answer whether it does not exist or is not visible to this agent, so
    # references cannot be probed for tickets they may not see.
    if parent is None or ticket_access(user, parent, access_context(session, user)) < Access.READ:
        raise HTTPException(status_code=400, detail="No ticket with that number")
    try:
        link_ticket(session, ticket, parent, user.email)
    except LinkError as error:
        session.rollback()
        raise HTTPException(status_code=400, detail=str(error))
    ticket.updated_at = datetime.now(timezone.utc)
    log_action(session, user.email, "ticket", ticket.id, "linked", parent.tag)
    session.commit()
    session.refresh(ticket)
    return _render_ticket_detail(request, ticket, user, session)


def _settle_mailbox_changes(session: Session, number: int, user: User, change_ids: list[str], action):
    """Runs one of the agent's actions on the ticked failed mailbox changes (app/mailbox_changes.py, #542) in one transaction and
    commits, or refuses with the action's own message and changes nothing. `action(session, changes, user)` returns True when the
    worker should look now (Try again): the job is asked once, not once per change."""
    ticket = _get_ticket(session, number, user)
    failed = {str(c.id): c for c in mailbox_changes.failed_changes_for_ticket(session, ticket)}
    if not failed:
        raise HTTPException(status_code=400, detail="This ticket has no mailbox change waiting for an agent")
    ticked = [failed[i] for i in dict.fromkeys(x.strip() for x in change_ids) if i in failed]
    if not ticked or len(ticked) != len({x.strip() for x in change_ids}):
        raise HTTPException(status_code=400, detail="Tick at least one of the changes that are waiting for an agent")
    try:
        wake = action(session, ticked, user)
    except mailbox_changes.MailboxChangeError as error:
        session.rollback()
        raise HTTPException(status_code=400, detail=str(error))
    if wake:
        from app.scheduled_jobs import SCHEDULED_JOBS, run_now  # the worker's next tick starts the job, not this route

        run_now(session, next(job for job in SCHEDULED_JOBS if job.name == "mailbox-changes"), user.email)
    ticket.updated_at = datetime.now(timezone.utc)
    session.add(ticket)
    session.commit()
    session.refresh(ticket)
    return ticket


@router.post("/{number}/mailbox/try-again", response_class=HTMLResponse)
@card_errors("mbx_retry")
def mailbox_try_again(
    number: int,
    request: Request,
    user: User = Depends(require_roles(*AGENT_ROLES)),
    session: Session = Depends(get_session),
    change_id: list[str] = Form(default=[]),
    mbx_form: str = Form(default=""),  # only so a refused post redraws the card with the ticks the agent left (card_errors)
):
    """One more attempt at each ticked mailbox change that failed for good: the worker makes (or removes) them on its next run."""
    ticket = _settle_mailbox_changes(session, number, user, change_id, lambda s, changes, agent: mailbox_changes.try_again_many(s, changes, agent) or True)
    return _render_ticket_detail(request, ticket, user, session)


@router.post("/{number}/mailbox/done-by-hand", response_class=HTMLResponse)
@card_errors("mbx_done")
def mailbox_done_by_hand(
    number: int,
    request: Request,
    user: User = Depends(require_roles(*AGENT_ROLES)),
    session: Session = Depends(get_session),
    change_id: list[str] = Form(default=[]),
    mbx_form: str = Form(default=""),  # only so a refused post redraws the card with the ticks the agent left (card_errors)
):
    """The agent made (or removed) the ticked changes in the Exchange admin centre: record them. A hand-made start still gets its
    automatic removal at the end time."""
    ticket = _settle_mailbox_changes(session, number, user, change_id, lambda s, changes, agent: mailbox_changes.done_by_hand_many(s, changes, agent))
    return _render_ticket_detail(request, ticket, user, session)


@router.post("/{number}/mailbox/cancel", response_class=HTMLResponse)
@card_errors("mbx_cancel")
def mailbox_cancel(
    number: int,
    request: Request,
    user: User = Depends(require_roles(*AGENT_ROLES)),
    session: Session = Depends(get_session),
    change_id: list[str] = Form(default=[]),
    mbx_form: str = Form(default=""),  # only so a refused post redraws the card with the ticks the agent left (card_errors)
):
    """Drops the ticked mailbox changes that could not be started: the request is resolved as cancelled and the requester told."""
    ticket = _settle_mailbox_changes(session, number, user, change_id, lambda s, changes, agent: mailbox_changes.cancel_many(s, changes, agent))
    return _render_ticket_detail(request, ticket, user, session)


def _end_mailbox_change(session: Session, number: int, user: User, reason: str, action) -> Ticket:
    """An agent who works the ticket stops a change that is on, or cancels one that has not started (#517): a reason is required, the
    effect is the requester's own (app/mailbox_changes.py, decided again under the row lock), and a refusal shows in the card."""
    ticket = _get_ticket(session, number, user)
    reason = reason.strip()
    if not reason:
        raise HTTPException(status_code=400, detail="Say why: the reason goes on the ticket and in the audit log")
    if len(reason) > MAX_APPROVAL_COMMENT:
        raise HTTPException(status_code=400, detail=f"The reason is too long (at most {MAX_APPROVAL_COMMENT} characters)")
    try:
        if not mailbox_changes.changes_for_ticket(session, ticket):
            raise HTTPException(status_code=400, detail="This ticket has no mailbox change")
        action(session, ticket, user.email, reason)
    except mailbox_changes.MailboxChangeError as error:
        session.rollback()
        raise HTTPException(status_code=400, detail=str(error))
    ticket.updated_at = datetime.now(timezone.utc)
    session.add(ticket)
    session.commit()
    session.refresh(ticket)
    return ticket


@router.post("/{number}/mailbox/stop", response_class=HTMLResponse)
@card_errors("mbx_stop")
def mailbox_stop_now(
    number: int,
    request: Request,
    reason: str = Form("", max_length=MAX_APPROVAL_COMMENT + 500),
    user: User = Depends(require_roles(*AGENT_ROLES)),
    session: Session = Depends(get_session),
):
    """Stop now, for a change that is on: its end becomes now and the worker's next run removes it and tells both people (the same as
    the requester's Stop on the portal; every change on the request, #397)."""
    ticket = _end_mailbox_change(
        session, number, user, reason, lambda s, t, email, why: mailbox_changes.stop_request_now(s, t, email, reason=why)
    )
    return _render_ticket_detail(request, ticket, user, session)


@router.post("/{number}/mailbox/drop", response_class=HTMLResponse)
@card_errors("mbx_drop")
def mailbox_cancel_scheduled(
    number: int,
    request: Request,
    reason: str = Form("", max_length=MAX_APPROVAL_COMMENT + 500),
    user: User = Depends(require_roles(*AGENT_ROLES)),
    session: Session = Depends(get_session),
):
    """Cancel, for a change that has not started: the same as the requester's Cancel on the portal (refused once the start has come,
    and while the request waits for approval). The requester is emailed that it was cancelled."""
    ticket = _end_mailbox_change(
        session, number, user, reason, lambda s, t, email, why: mailbox_changes.cancel_request_by_requester(s, t, email, reason=why)
    )
    return _render_ticket_detail(request, ticket, user, session)


def _mailbox_card(session: Session, user: User, ticket: Ticket, values: Optional[dict], check: Optional[dict] = None, chosen_family: str = "") -> dict:
    """What the Set up mailbox change card draws (#364, #397): the rows (what was typed when a refusal or the check page brings it back,
    else one row with the requester as the mailbox owner when they resolve to a person), the agent's zone and the choices. The table,
    picker and script are the portal's (`_mailbox_rows.html`, static/mailbox-form.js). `check` is the check page's content: the requests
    the rows would make, with the warnings."""
    form = agent_mailbox.AgentMailboxForm()
    no_mailbox = agent_mailbox.NO_MAILBOX
    try:
        requester = agent_mailbox.requester_person(session, user, ticket)
    except people_directory.DirectoryUnavailable:  # the directory could not be asked: not the same as "no mailbox"
        requester, no_mailbox = None, agent_mailbox.DIRECTORY_DOWN
    if values:  # a refusal or the check page: keep what was typed, row by row
        rows = agent_mailbox.read_rows(values)
        first, form.more = rows[0], rows[1:]
        for field in ("kind", "target_object_id", "target_name", "start_mode", "start_date", "start_time", "end_date", "end_time"):
            setattr(form, field, getattr(first, field))
        form.note = values.get("note", "")
    # One kind on the card: the ticket's kind of request decides; else what the agent chose (`?kind=`), or what the rows already say.
    family = agent_mailbox.ticket_family(session, ticket)
    if family is None and values:
        family = "forwarding" if form.kind == agent_mailbox.FORWARDING else "access"
    if family is None and chosen_family in ("forwarding", "access"):
        family = chosen_family
    if family == "access" and form.kind == agent_mailbox.FORWARDING:
        form.kind = agent_mailbox.FULL_ACCESS
    blank = agent_mailbox.AgentRow(kind=agent_mailbox.FULL_ACCESS if family == "access" else agent_mailbox.FORWARDING)
    # Whose mailbox (#517): the requester, or the person the agent picked, fetched again to draw their name, title and department. One that
    # no longer resolves is forgotten (the form asks again); `prepare` refuses it with its words when the form is sent.
    owner = requester
    if values and (values.get("owner_object_id") or "").strip():
        form.owner_object_id = str(values["owner_object_id"]).strip()[:100]
        try:
            owner = people_directory.resolve(session, user, form.owner_object_id, exclude_self=False)
        except people_directory.DirectoryError:
            form.owner_object_id = ""
    return {
        "form": form, "rows": form.rows(), "blank": blank, "family": family, "requester": requester, "owner": owner, "kinds": agent_mailbox.ACCESS_CHOICES, "zone": zone_for_user(session, user),
        "quarter_times": portal_mailbox.QUARTER_TIMES, "max_days": count_setting(session, MAILBOX_CHANGE_MAX_DAYS),
        "max_rows": portal_mailbox.MAX_ROWS, "no_mailbox": no_mailbox, "max_note": MAX_APPROVAL_COMMENT, "token": agent_mailbox.fingerprint(form), "check": check,
    }


@router.post("/{number}/mailbox/set-up", response_class=HTMLResponse)
@card_errors("mailbox")
def mailbox_set_up(
    number: int,
    request: Request,
    kind: list[str] = Form([]),
    owner_object_id: str = Form("", max_length=100),
    owner_email: str = Form("", max_length=254),
    target_object_id: list[str] = Form([]),
    target_name: list[str] = Form([]),
    start_mode: list[str] = Form([]),
    start_date: list[str] = Form([]),
    start_time: list[str] = Form([]),
    end_date: list[str] = Form([]),
    end_time: list[str] = Form([]),
    note: str = Form("", max_length=MAX_APPROVAL_COMMENT + 500),
    confirmed: Optional[str] = Form(None, max_length=10),
    confirm_token: str = Form("", max_length=100),
    user: User = Depends(require_roles(*AGENT_ROLES)),
    session: Session = Depends(get_session),
):
    """Sets up scheduled mailbox changes on a request that arrived by email or Teams (app/agent_mailbox.py, #364, #397): the card is a
    table of rows; the agent's required note is the approval, so no approval round starts. The checks are the portal's. The first send
    only CHECKS (every row; the page lists the requests the rows make and the warnings); the changes are written only when the check's
    Confirm is sent with its token. Several requests split the ticket. Only an agent who works the ticket."""
    ticket = _get_ticket(session, number, user)
    form = agent_mailbox.form_from_lists({
        "kind": kind, "owner_object_id": owner_object_id, "owner_email": owner_email, "target_object_id": target_object_id,
        "target_name": target_name, "start_mode": start_mode, "start_date": start_date, "start_time": start_time,
        "end_date": end_date, "end_time": end_time,
    }, note=note, confirmed=confirmed == "1", confirm_token=confirm_token)
    try:
        if not (form.confirmed and form.confirm_token == agent_mailbox.fingerprint(form)):
            prepared = agent_mailbox.prepare(session, user, ticket, form)
            refusal = HTTPException(status_code=400, detail="Check the requests below, then confirm.")
            refusal.render_status = 200  # the check is an answer, not a refusal
            refusal.mailbox_check = {**agent_mailbox.check_view(prepared, identity.addresses_of(session, ticket.requester_email)), "token": agent_mailbox.fingerprint(form)}
            raise refusal
        agent_mailbox.submit(session, user, ticket, form)
    except portal_mailbox.MailboxFormError as error:
        refusal = HTTPException(status_code=400, detail=str(error))
        raise refusal
    ticket.updated_at = datetime.now(timezone.utc)
    session.add(ticket)
    session.commit()
    session.refresh(ticket)
    return _render_ticket_detail(request, ticket, user, session)


@router.post("/{number}/unlink", response_class=HTMLResponse)
def unlink(
    number: int,
    request: Request,
    user: User = Depends(require_roles(*AGENT_ROLES)),
    session: Session = Depends(get_session),
):
    ticket = _get_ticket(session, number, user)
    parent = unlink_ticket(session, ticket, user.email)
    if parent is not None:
        ticket.updated_at = datetime.now(timezone.utc)
        log_action(session, user.email, "ticket", ticket.id, "unlinked", parent.tag)
        session.commit()
        session.refresh(ticket)
    return _render_ticket_detail(request, ticket, user, session)


@router.post("/{number}/split", response_class=HTMLResponse)
@card_errors("split")
def split(
    number: int,
    request: Request,
    subject: list[str] = Form(default=[]),
    details: list[str] = Form(default=[]),
    user: User = Depends(require_roles(*AGENT_ROLES)),
    session: Session = Depends(get_session),
):
    """Splits this ticket into sub-tickets, one per part with a subject (the card starts with the original's text in each, so
    nothing is made until the agent confirms what is in the boxes). Each part of a triaged ticket is triaged like the original
    and can then be amended or assigned on its own page; each part of an untriaged one is untriaged, for the queue. The
    requester is emailed once about it (app/messages.record_split_notice)."""
    ticket = _get_ticket(session, number, user)
    details = details + [""] * (len(subject) - len(details))
    parts = [(s, d) for s, d in zip(subject, details) if s.strip() or d.strip()]
    if len(parts) > max_sub_tickets(session) or any(len(s) > MAX_SUBJECT or len(d) > MAX_DETAILS for s, d in parts):
        raise HTTPException(status_code=400, detail="Too many parts, or a subject or details that is too long")
    try:
        made = split_ticket(session, ticket, user, parts)
    except SplitError as error:
        session.rollback()
        raise HTTPException(status_code=400, detail=str(error))
    log_action(session, user.email, "ticket", ticket.id, "split", ", ".join(sub.tag for sub in made))
    session.commit()
    session.refresh(ticket)
    return _render_ticket_detail(request, ticket, user, session)


@router.post("/{number}/followers", response_class=HTMLResponse)
def add_ticket_follower(
    number: int,
    request: Request,
    email: str = Form("", max_length=254),
    follower_object_id: str = Form("", max_length=100),
    user: User = Depends(require_roles(*AGENT_ROLES)),
    session: Session = Depends(get_session),
):
    """Copy someone on this ticket's emails. They see it under Following in the
    portal if they have an account. The person chosen in the directory picker comes as an object id, fetched again here (#498);
    with none, the typed address is used as before."""
    ticket = _get_ticket(session, number, user)
    try:
        follower = add_follower(session, ticket, address_for_pick(session, user, follower_object_id, email), user.email)
    except PickRefused as refused:
        raise HTTPException(status_code=400, detail=str(refused))
    except InvalidEmail:
        raise HTTPException(status_code=400, detail="That is not a valid email address")
    except NeverFollowListed as listed:
        raise HTTPException(status_code=400, detail=listed.message())
    except TooManyFollowers:
        raise HTTPException(status_code=400, detail=f"A ticket can have at most {MAX_EXTERNAL_FOLLOWERS} followers")

    if follower is not None:
        log_action(session, user.email, "ticket", ticket.id, "follower_added", follower.email)
    session.commit()
    session.refresh(ticket)

    return _render_ticket_detail(request, ticket, user, session)


@router.post("/{number}/followers/{follower_id}/remove", response_class=HTMLResponse)
def remove_ticket_follower(
    number: int,
    follower_id: int,
    request: Request,
    user: User = Depends(require_roles(*AGENT_ROLES)),
    session: Session = Depends(get_session),
):
    ticket = _get_ticket(session, number, user)
    removed_email = remove_follower(session, ticket, follower_id, user.email)
    if removed_email is None:
        raise HTTPException(status_code=404, detail="Follower not found")

    log_action(session, user.email, "ticket", ticket.id, "follower_removed", removed_email)
    session.commit()
    session.refresh(ticket)

    return _render_ticket_detail(request, ticket, user, session)


def _may(check, refusal, *args) -> bool:
    """Whether a service's own check passes (it raises `refusal` when not), so the page and the action agree."""
    try:
        check(*args)
    except refusal:
        return False
    return True


def _may_resolve(session: Session, ticket: Ticket) -> bool:
    """Whether to offer the Resolve form."""
    return _may(check_can_resolve, ResolveError, session, ticket)


def _may_close(session: Session, ticket: Ticket) -> bool:
    """Whether to offer the Close form (a ticket that is not resolved)."""
    return _may(check_can_close, CloseError, session, ticket)


# The boxes of the right-hand column whose rows have a pencil, and the keys `?edit=` takes ("file-<id>" renames a file).
EDIT_FIELDS = ("type", "category", "priority", "status", "due", "required_by", "training")

# Where a ticket came from, short, for the header's "Reported by ..." (source_label has the long form).
REPORTED_BY = {
    TicketSource.EMAIL: "email", TicketSource.PORTAL: "portal", TicketSource.TEAMS: "Teams", TicketSource.AGENT: "an agent",
}


# What an htmx request can ask the ticket page for on its own (its HX-Target): the action card (the chips and Cancel) and the
# boxes that have a pencil, each with the template that draws it. Anything else gets the whole page.
CARD_SLOT = "tp-card"
BOX_TEMPLATES = {
    "box-triage": "_tp_boxes/triage.html", "box-sla": "_tp_boxes/service_level.html", "box-files": "_tp_boxes/attachments.html",
}
FRAGMENT_TARGETS = frozenset({CARD_SLOT, *BOX_TEMPLATES})


def _need(ctx: dict, key: str, make):
    """The page's context is built in parts that several of them share (the Triage box and the Triage card both read
    `request_info`): whichever part runs first fills the key and the other reuses it, so nothing is asked of the database twice."""
    if key not in ctx:
        ctx[key] = make()
    return ctx[key]


def _access_or_moved(session: Session, ticket: Ticket, user: User):
    """(levels, team, access, the "has been moved" answer or None). What the agent just did can move the ticket (triage,
    re-assign or escalate to another team), and access follows the team, so it is no longer theirs to open."""
    team = session.get(Team, ticket.team_id) if ticket.team_id else None
    levels = access_context(session, user)
    access = ticket_access(user, ticket, levels)
    if access >= Access.READ:
        return levels, team, access, None
    where = f" to {escape(team.name)}" if team else ""
    return levels, team, access, HTMLResponse(
        f'<p class="note">{escape(ticket.reference)} has been moved{where}. '
        'You no longer have access to it. <a href="/tickets">Back to the list</a></p>'
    )


def _linked_total(session: Session, ticket: Ticket) -> int:
    """How many tickets are linked under this one (only a major incident or problem has any)."""
    if ticket.type not in PARENT_TYPES:
        return 0
    return session.exec(select(func.count()).select_from(Ticket).where(Ticket.linked_parent_id == ticket.id)).one()


def _fill_facts(
    ctx: dict, session: Session, ticket: Ticket, user: User, levels, access: Access, team: Optional[Team], *,
    action: Optional[str], compose: Optional[dict], card_must_open: Optional[HTTPException],
) -> None:
    """What the header offers (app/ticket_actions.py) and which card is open: who may do what to this ticket, the chips and the
    open card. The whole page, the action card on its own and each box on its own all start here, so they can never disagree.
    The rules themselves stay in app/visibility.py, app/permissions.py and each service's own check."""
    assigned_agent = session.get(User, ticket.assigned_agent_id) if ticket.assigned_agent_id else None
    can_work = access >= Access.WORK
    can_self_assign = may_self_assign(user, ticket, levels)
    can_triage = may_triage(user, ticket, levels)
    can_reassign = can_work and not can_triage and ticket.triaged_at is not None
    triaged = ticket.triaged_at is not None
    triaged_actions = triaged and ticket.status != TicketStatus.AWAITING_APPROVAL
    unfinished = ticket.status not in FINISHED_STATUSES
    linked_total = _need(ctx, "linked_total", lambda: _linked_total(session, ticket))
    can_resolve = can_work and _may_resolve(session, ticket)
    can_close = can_work and _may_close(session, ticket)
    can_reopen = can_work and _may(check_can_reopen, ReopenError, ticket)
    can_reclose = can_work and _may(check_can_reclose, ReopenError, session, ticket)
    can_link = can_work and triaged and linked_total == 0 and ticket.linked_parent_id is None
    can_split = can_work and ticket.split_from_id is None and unfinished  # before triage too (#259): the parts are untriaged
    can_take_back = can_work and ticket.status == TicketStatus.WITH_MSP and not has_sub_tickets(session, ticket)
    can_backdate = may_backdate(ticket)
    can_merge = can_work and unfinished and ticket.merged_into_id is None
    mailbox_failed = mailbox_changes.failed_changes_for_ticket(session, ticket)
    mailbox_failed_rows = [  # one line each in the failed-change panel (#542)
        {"change": c, "phase": mailbox_changes.failed_phase(c), "kind": mailbox_changes.KIND_WORDS.get(c.kind, c.kind),
         "person": mailbox_changes.person_name(session, c)}
        for c in mailbox_failed
    ]
    mailbox_phase = ("start" if any(r["phase"] == "start" for r in mailbox_failed_rows) else "removal") if mailbox_failed_rows else None
    # What an agent can end or drop on this ticket (#517): the confirm question names each change.
    mbx_stop = [mailbox_changes.describe_change(session, c) for c in mailbox_changes.stoppable(session, ticket)] if can_work else []
    mbx_drop = [mailbox_changes.describe_change(session, c) for c in mailbox_changes.cancellable(session, ticket)] if can_work else []
    chips = action_chips(
        can_work=can_work, can_note=may_add_note(user, ticket, levels), triaged=triaged, triaged_actions=triaged_actions,
        can_triage=can_triage, is_super_admin=user.role == UserRole.SUPER_ADMIN, can_self_assign=can_self_assign,
        assigned=assigned_agent is not None, can_reassign=can_reassign, with_msp=ticket.status == TicketStatus.WITH_MSP,
        can_take_back=can_take_back, can_link=can_link, can_split=can_split, can_resolve=can_resolve, can_reopen=can_reopen,
        can_reclose=can_reclose, can_close=can_close, can_backdate=can_backdate, can_merge=can_merge, mailbox_phase=mailbox_phase,
        can_mailbox=can_work and agent_mailbox.card_offered(session, ticket), can_review=can_work and review_offered(ticket),
        mailbox_can_stop=bool(mbx_stop), mailbox_can_drop=bool(mbx_drop),
    )
    if compose:
        card = compose["mode"]  # a held-back send reopens its own composer with the text kept
    else:
        card = action if action in chips.keys() else None
    if card_must_open is not None and card is None:
        raise card_must_open  # the card is no longer on offer, so there is nowhere in it to show the message
    ctx.update(
        ticket=ticket, user=user, team=team, assigned_agent=assigned_agent, can_work=can_work, can_self_assign=can_self_assign,
        can_claim=not can_work and can_self_assign, can_triage=can_triage, can_reassign=can_reassign, triaged_actions=triaged_actions,
        can_resolve=can_resolve, can_close=can_close, can_reopen=can_reopen, can_reclose=can_reclose, can_link=can_link,
        can_split=can_split, can_backdate=can_backdate, can_take_back_from_msp=can_take_back, chips=chips, card=card,
        mailbox_failed=mailbox_failed_rows, mailbox_phase=mailbox_phase, can_edit_answers=may_edit_answers(user, ticket, levels),
        mbx_stop=mbx_stop, mbx_drop=mbx_drop, _triaged=triaged, _unfinished=unfinished,
    )


def _fill_edit_state(ctx: dict, session: Session, ticket: Ticket, user: User, levels, edit: Optional[str], *, files: bool) -> None:
    """Which box rows are editable (`editable`, and what the Service level box offers) and which one is open as a form
    (`editing`, from `?edit=`: only when this ticket offers it to this person). `files` loads the ticket's files, which only the
    Attachments box and a file rename need."""
    can_work = ctx["can_work"]
    can_edit_triage = can_work and ctx["_triaged"] and ctx["_unfinished"]
    can_edit_status = can_work and ctx["triaged_actions"]
    can_set_required_by = (
        takes_due_date(ticket.type)
        and (_need(ctx, "offers_required_by_plain", lambda: offers_required_by(session, ticket)) or ticket.required_by is not None)
        and may_set_required_by(user, ticket, levels)
    )
    can_set_due = may_set_due(user, ticket, levels)
    editable = {
        "type": can_edit_triage and ticket.status != TicketStatus.AWAITING_APPROVAL, "category": can_edit_triage, "priority": can_edit_triage and takes_priority(ticket.type) and ticket.type != TicketType.MAJOR_INCIDENT, "status": can_edit_status,
        "due": can_set_due, "required_by": can_set_required_by, "training": may_set_training(user, ticket, levels), "requester": may_change_requester(user, ticket, levels),
    }
    shown_files = ticket_files(session, user, levels, ticket) if files else []
    editing = None
    if edit in EDIT_FIELDS and editable[edit]:
        editing = edit
    elif files and edit and edit.startswith("file-") and can_work and edit[5:].isdecimal() and int(edit[5:]) in {f.attachment.id for f in shown_files}:
        editing = edit
    ctx.update(
        can_set_required_by=can_set_required_by, can_set_due=can_set_due, can_set_priority=can_edit_triage, editable=editable,
        editing=editing, files=shown_files,
    )


def _fill_category_options(ctx: dict, session: Session) -> None:
    """The categories the Triage card and the category edit offer (nothing is loaded in any other state of the page)."""
    if "category_options" in ctx:
        return
    options = selectable(session) if (ctx["card"] == "triage" or ctx.get("editing") == "category") else []
    ctx.update(category_options=options, main_categories=[c for c, _ in options if c.parent_id is None and not c.is_other])


def _fill_triage_box(ctx: dict, session: Session, ticket: Ticket) -> None:
    """What the Triage box reads (and the Triage card shares)."""
    if "category_path" in ctx:
        return
    category = session.get(Category, ticket.category_id) if ticket.category_id else None
    _fill_category_options(ctx, session)
    _need(ctx, "request_info", lambda: request_type_of(session, ticket))
    ctx.update(
        ticket_types=list(TicketType), impact_options=impact_options(), urgency_options=urgency_options(),
        impact_names=impact_names(), urgency_names=urgency_names(),
        category_path=path_of(session, category) if category else None,
    )


def _fill_sla(ctx: dict, session: Session, ticket: Ticket, now: datetime) -> None:
    """The clocks the header chip and the Service level box draw."""
    at_risk = at_risk_percent(session)
    dated = dated_rule(session)
    has_parts = ticket.split_from_id is None and has_sub_tickets(session, ticket)  # a sub-ticket is never split
    sla_now = sla_view(ticket, now, at_risk, dated, has_parts)
    ctx.update(
        sla=sla_now, sla_chip=header_sla(ticket, sla_now, now), sla_rows=sla_rows(ticket, now, at_risk, dated, has_parts),
        acknowledged=acknowledged_views(session, [ticket], now).get(ticket.id),
    )


def _fill_sla_box(ctx: dict, session: Session, ticket: Ticket, user: User) -> None:
    """What the Service level box reads that the header does not."""
    can_work = ctx["can_work"]
    ctx.update(
        statuses=[
            s for s in TicketStatus
            if s not in (TicketStatus.NEW, TicketStatus.AWAITING_APPROVAL)
            and (s != TicketStatus.RESOLVED or ticket.status == TicketStatus.RESOLVED)
        ],  # New is left only by triage, and Resolved is not a status to set: the Resolve action takes the notes
        requester_zone=zone_for_email(session, ticket.requester_email), can_hold=can_work and may_hold(ticket, user),
        can_release_hold=can_work and ticket.msp_hold, due_on=ticket.due_on,
        last_review=last_review(session, ticket) if ticket.type == TicketType.PROBLEM else None,
    )


def _fill_card(
    ctx: dict, request: Request, session: Session, ticket: Ticket, user: User, levels, *, compose: Optional[dict],
    card_error: Optional[str], card_values: Optional[dict], card_confirm: bool, card_must_open: Optional[HTTPException] = None,
) -> None:
    """Everything the open action card (_tp_card.html and _tp_cards/) reads, each part only for the card that reads it: the
    frame's heading, the refusal and the held-back send, then the cards' own lists and checks. Those keys (`teams`, `cc_candidates`,
    `canned`, `max_sub_tickets` and the rest) are card-only: a template outside the card must not read them
    (tests/test_ticket_page_fragments.py draws every card on its own and on the page and compares them)."""
    card, can_work = ctx["card"], ctx["can_work"]
    card_title, card_doing = CARDS.get(card, ("", ""))
    ctx.update(
        card_title=card_title, card_doing=card_doing, card_error=card_error, card_values=card_values or {}, card_confirm=card_confirm,
        compose=compose, reclose_reasons=RECLOSE_REASONS, max_reason_length=MAX_REASON_LENGTH,
        escalation_team=None, escalation_blocked=None, escalation_is_msp=False, msp_blocked=None, team_agents=[], teams=[],
        cc_candidates=[], can_email=False, canned=[], message_statuses=[], email_default_status=None, reassign_agents=[],
        mailbox_card=None, review_next=None, review_min=None, review_max=None, review_max_days=None, split_parts=[], split_shown=0, split_existing=0, split_room=0, request_types=[], triage_kept={},
        can_create_category=False, reply_hint="",
    )
    if card in ("escalate", "msp") and can_work:
        try:
            ctx["escalation_team"] = escalation_target(session, ticket)
            ctx["escalation_is_msp"] = ctx["escalation_team"] is None
        except EscalationError as error:
            ctx["escalation_blocked"] = str(error)
    if card == "msp" and can_work:
        # Send to MSP is offered on any ticket the MSP could take (not only one whose category escalates there).
        try:
            check_can_send(session, ticket)
        except MspError as error:
            ctx["msp_blocked"] = str(error)
    if card == "assign":
        ctx["team_agents"] = assignable_agents(session, ticket)
    if card in ("reassign", "triage"):
        ctx["teams"] = session.exec(select(Team)).all()
    if card == "reassign":
        ctx["reassign_agents"] = team_members(session, ticket.team_id) if ctx["can_reassign"] else []
    if card in ("email", "close", "resolve"):
        # Who the form offers to copy: everyone except the requester and any never-follow address.
        ctx["cc_candidates"] = copyable_followers(session, ticket)
    if card in ("email", "note"):
        # The next-status dropdown (empty: not shown) only for someone who can work the ticket, since a status change needs that.
        ctx["message_statuses"] = status_choices(session, ticket) if can_work else []
        # The newest message this page shows; the send compares it with the ticket (_later_posts).
        ctx["latest_post_id"] = latest_message_id(session, ticket)
    if card == "email":
        ctx["can_email"] = can_work and is_triaged(ticket)
        ctx["canned"] = active_canned(session) if ctx["can_email"] else []
        ctx["email_default_status"] = default_status_after_email(ticket)
        if ctx["can_email"]:
            person = _need(ctx, "requester_person", lambda: person_for_address(session, ticket.requester_email))
            ctx["reply_hint"] = reply_hint(session, ticket, person.display_name if person else None, ctx["cc_candidates"])
    if card == "note":
        _need(ctx, "requester_person", lambda: person_for_address(session, ticket.requester_email))
    if card == "merge" and "merge_refusal" not in ctx:  # the whole page has them already, from merge_context
        ctx.update(merge_card_context(session, ticket, user, levels, card_values))
    if card == "split":
        # The boxes the ticket can still take (the limit is for the whole family): the first PREFILLED_PARTS shown and the
        # rest hidden until the agent adds them. A refused split comes back with every part that was typed, shown.
        split_existing = sub_ticket_count(session, ticket)
        split_room = max(max_sub_tickets(session) - split_existing, 0)
        typed_subjects, typed_details = (card_values or {}).get("subject"), (card_values or {}).get("details") or []
        if typed_subjects is not None:
            split_parts = [(sub, typed_details[n] if n < len(typed_details) else "") for n, sub in enumerate(typed_subjects)]
            filled = [n + 1 for n, (sub, det) in enumerate(split_parts) if sub.strip() or det.strip()]
            split_shown = max(PREFILLED_PARTS, filled[-1] if filled else 0)
        else:
            split_parts = prefilled_parts(session, ticket, PREFILLED_PARTS)
            split_shown = PREFILLED_PARTS
        split_parts += [("", "")] * (max(split_room, split_shown) - len(split_parts))
        ctx.update(
            split_parts=split_parts, split_shown=split_shown, split_existing=split_existing, split_room=split_room,
            split_email_on=get_flag(session, SPLIT_EMAIL_ENABLED),
        )
    if card in ("split", "triage"):
        _need(ctx, "max_sub_tickets", lambda: max_sub_tickets(session))
    if card == "review":
        today, longest = review_today(session), count_setting(session, PROBLEM_REVIEW_MAX_DAYS)
        ctx.update(
            review_next=default_review_date(session), review_min=today + timedelta(days=1), review_max=today + timedelta(days=longest),
            review_max_days=longest,
        )
    if card == "mailbox":
        check = getattr(card_must_open, "mailbox_check", None)
        ctx["mailbox_card"] = _mailbox_card(
            session, user, ticket, card_values if (card_error or check) else None, check, request.query_params.get("kind", ""),
        )
    if card == "triage":
        kept = {}
        if card_error:
            try:
                kept = _triage_kept(session, ticket, card_values or {})
            except Exception:  # keeping the form is a courtesy: never turn the refusal into a server error
                log.exception("could not keep the triage form for ticket %s", ticket.number)
        _fill_triage_box(ctx, session, ticket)  # the select lists and the request type, shared with the Triage box
        ctx.update(
            triage_kept=kept, request_types=active_request_types(session), can_create_category=user.role == UserRole.SUPER_ADMIN,
            offers_required_by=kept["offers_required_by"] if kept else _need(ctx, "offers_required_by_plain", lambda: offers_required_by(session, ticket)),
            triage_questions=kept["question_rows"] if kept else form_rows(session, ticket.request_type_id, ticket),
            triage_subrequests=kept["subrequests"] if kept else preview_subrequests(session, ticket, ticket.request_type_id, {}, [], []),
        )


def _render_ticket_fragment(
    request: Request, ticket: Ticket, user: User, session: Session, fragment: str, action: Optional[str], edit: Optional[str],
) -> HTMLResponse:
    """The action card (with the chip row, out of band) or one box on its own, for the htmx request that opens or cancels it
    (`?action=` and `?edit=`). Built by the same parts as the whole page (`_fill_facts`, `_fill_edit_state`, `_fill_card` and
    the boxes' own), only the parts this one reads, so a card or a box can never offer what the page would not."""
    levels, team, access, moved = _access_or_moved(session, ticket, user)
    if moved is not None:
        return Response(status_code=204)  # htmx swaps nothing, as before; the next full page says where the ticket went
    ctx: dict = {}
    _fill_facts(ctx, session, ticket, user, levels, access, team, action=action, compose=None, card_must_open=None)
    if fragment == CARD_SLOT:
        _fill_card(ctx, request, session, ticket, user, levels, compose=None, card_error=None, card_values=None, card_confirm=False)
        ctx["chips_oob"] = True  # the chip row marks the open card, so it is swapped with it
    else:
        _fill_edit_state(ctx, session, ticket, user, levels, edit, files=fragment == "box-files")
        if fragment == "box-triage":
            _fill_triage_box(ctx, session, ticket)
        elif fragment == "box-sla":
            _fill_sla(ctx, session, ticket, datetime.now(timezone.utc))
            _fill_sla_box(ctx, session, ticket, user)
    ctx["fragment"] = fragment
    return templates.TemplateResponse(request, "_tp_fragment.html", ctx)


def _render_ticket_detail(
    request: Request, ticket: Ticket, user: User, session: Session, compose: Optional[dict] = None, hold: Optional[dict] = None,
    action: Optional[str] = None, edit: Optional[str] = None, card_error: Optional[str] = None,
    card_values: Optional[dict] = None, card_must_open: Optional[HTTPException] = None, notice: Optional[str] = None,
    card_confirm: bool = False, merge_result: Optional[dict] = None,
) -> HTMLResponse:
    """`compose` is set when a send was held back (`_send_warning`): the composer's card then opens with the text kept.
    `action` names the card to open at the top of the main column (app/ticket_actions.py) and `edit` the box row to show as
    a form; each is honoured only when this ticket offers it to this person. The context is built in parts (`_fill_*`) that
    the card and the boxes also use on their own (`_render_ticket_fragment`)."""
    levels, team, access, moved = _access_or_moved(session, ticket, user)
    if moved is not None:
        return moved
    # A link is only shown to someone who could open the other ticket anyway.
    parent = session.get(Ticket, ticket.linked_parent_id) if ticket.linked_parent_id else None
    parent_visible = parent is not None and ticket_access(user, parent, levels) >= Access.READ
    linked, linked_total, linked_visible = (
        linked_summary(session, ticket, visible_ticket_condition(user, levels))
        if ticket.type in PARENT_TYPES
        else ([], 0, 0)
    )
    ctx: dict = {"linked_total": linked_total}  # what Link is offered from (the card and the boxes count it on their own)
    _fill_facts(ctx, session, ticket, user, levels, access, team, action=action, compose=compose, card_must_open=card_must_open)
    ctx.update(merge_context(session, ticket, user, levels, ctx["card"], card_values, merge_result))
    _fill_edit_state(ctx, session, ticket, user, levels, edit, files=True)
    _fill_triage_box(ctx, session, ticket)
    now = datetime.now(timezone.utc)
    _fill_sla(ctx, session, ticket, now)
    _fill_sla_box(ctx, session, ticket, user)
    _fill_card(
        ctx, request, session, ticket, user, levels, compose=compose, card_error=card_error, card_values=card_values,
        card_confirm=card_confirm, card_must_open=card_must_open,
    )
    ctx.setdefault("offers_required_by", _need(ctx, "offers_required_by_plain", lambda: offers_required_by(session, ticket)))
    can_work = ctx["can_work"]

    ticket_approval = current_approval(session, ticket)
    ticket_votes = votes_of(session, ticket_approval)
    timeline = agent_timeline(session, ticket, viewer=(user, levels))
    message_files = files_by_message(session, user, levels, [i.message for i in timeline if i.message is not None])
    requester_person = _need(ctx, "requester_person", lambda: person_for_address(session, ticket.requester_email))
    thread = build_thread(
        session, ticket, timeline, user, levels, requester_person.display_name if requester_person else None, message_files,
    )

    # The same for split: only the original or sub-tickets this viewer could open anyway.
    original = session.get(Ticket, ticket.split_from_id) if ticket.split_from_id else None
    original_visible = original is not None and ticket_access(user, original, levels) >= Access.READ
    # A sub-ticket never has sub-tickets of its own, so skip the queries for it.
    subs, subs_total, subs_visible = (
        ([], 0, 0)
        if ticket.split_from_id is not None
        else sub_tickets_summary(session, ticket, visible_ticket_condition(user, levels))
    )

    presence_others = ticket_presence.others_here(session, ticket, user, now)
    can_edit_answers = ctx["can_edit_answers"]

    ctx.update({
        "original": original if original_visible else None,
        "has_hidden_original": original is not None and not original_visible,
        "sub_tickets": subs,
        "status_follows_parts": subs_total > 0,
        "all_parts_done": ticket.status not in FINISHED_STATUSES and all_sub_tickets_finished(session, ticket),
        "hidden_sub_count": subs_total - subs_visible,
        "more_sub_count": subs_visible - len(subs),
        "mailbox_declined": mailbox_changes.DECLINED_LINE if mailbox_changes.was_declined(session, ticket) else "",
        "mailbox_ended": mailbox_changes.ENDED_LINE if ticket.status not in FINISHED_STATUSES and mailbox_changes.has_ended(session, ticket) else "",
        "notice": notice,
        "requester_person": requester_person,
        "reported_by": REPORTED_BY.get(ticket.source, "someone"),
        "msp_pending": pending_forwards(session, ticket) if can_work else [],
        "timeline": timeline,
        "escalators": escalators_of(session, ticket),
        "followers": followers_of(session, ticket),
        "can_edit_followers": can_work,
        "can_note": may_add_note(user, ticket, levels),
        "feedback": feedback_for_ticket(session, user, ticket),
        "resolved_by": session.get(User, ticket.resolved_by_id) if ticket.resolved_by_id else None,
        # Tickets linked by a reply after closure, only those this viewer could open anyway.
        "related": [
            (other, which) for other, which in related_tickets(session, ticket)
            if ticket_access(user, other, levels) >= Access.READ
        ],
        "parent": parent if parent_visible else None,
        "has_hidden_parent": parent is not None and not parent_visible,
        "linked": linked,
        "hidden_linked_count": linked_total - linked_visible,
        "more_linked_count": linked_visible - len(linked),
        "message_files": message_files,
        "thread": thread,
        "negative_reaction": ticket.id in open_negative_ids(session, [ticket.id]),
        "moment_format": MOMENT_FORMAT,
        "source_label": source_label(session, ticket),
        "answers": answer_rows(session, ticket),
        "pending_subrequests": pending_subjects(ticket),
        "answers_changed_after_subrequests": answers_changed_note(session, ticket),
        "edit_questions": form_rows(session, ticket.request_type_id, ticket) if can_edit_answers else [],
        "answers_changed_at": ticket.answers_changed_at,
        "approvals": ticket_votes,
        "approval_waiting": is_waiting_for_approvers(session, ticket),
        "approval_waiting_group": (approval_group_of(session, ticket) if is_waiting_for_approvers(session, ticket) else None),
        "approval_rule": describe_rule(ticket_approval) if ticket_approval and ticket_approval.status != SUPERSEDED else None,
        "approval_status": ticket_approval.status if ticket_approval else None,
        "approval_note": portal_mailbox.approval_note(session, ticket),
        "can_waive": user.role == UserRole.SUPER_ADMIN and ticket.status == TicketStatus.AWAITING_APPROVAL,
        # Who else is on this ticket (app/ticket_presence.py): drawn with the page, then refreshed by its check-in.
        "presence_others": presence_others,
        "presence_shown": ticket_presence.digest(presence_others),
        "presence_interval": ticket_presence.check_in_seconds(session),
        "hold": hold,
    })
    ctx.setdefault("latest_post_id", latest_message_id(session, ticket))
    return templates.TemplateResponse(request, "ticket_detail.html", ctx)
