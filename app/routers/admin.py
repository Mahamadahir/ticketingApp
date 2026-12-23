import re
from datetime import datetime, timedelta, timezone
from typing import Optional
from collections import Counter
from urllib.parse import urlencode

from fastapi import APIRouter, Depends, File, Form, HTTPException, Query, Request, UploadFile
from fastapi.responses import HTMLResponse, RedirectResponse
from app.list_views import checked_sort, list_context, wants_results_only
from app.templating import templates
from app.theme import back_to
from sqlalchemy import or_
from sqlalchemy.exc import IntegrityError
from sqlmodel import Session, func, select

from app.activity import (
    ACCESS_DENIED,
    ACCOUNT_LOCKED,
    LOGIN_FAILED,
    LOGIN_SUCCESS,
    LOGOUT,
    PROBLEM_EVENTS,
    REQUEST,
    SSO_FAILED,
)
from app.bank_holidays import REGIONS as BANK_HOLIDAY_REGIONS
from app import emergency, linked_identities as links, outage
from app.audit import log_action
from app.admin_home import area_cards, needs_attention
from app.admin_people import ROLE_TONE, list_rows, person_page_context, person_url, refusal_page
from app.auth import get_current_user, hash_password, require_permission, require_roles
from app.user_filters import USER_STATUS_LABELS, filter_users
from app.permissions import ASSIGNABLE_ROLES, MANAGE_REQUEST_TEMPLATES, PERMISSIONS
from app.visibility import ASSIGNEE_ROLES
from app.categories import (
    CATEGORY_REVIEW_CONDITIONS,
    CategoryError,
    create_category,
    ensure_other,
    is_selectable,
    parse_escalation,
    path_of,
    selectable,
)
from app.approval_groups import (
    MAX_NAME_LENGTH as MAX_GROUP_NAME_LENGTH,
    MAX_NOTICE_LENGTH,
    ApprovalGroupError,
    add_member as add_group_member,
    add_member_from_directory as add_group_member_from_directory,
    all_groups,
    create_group,
    members_of,
    remove_member as remove_group_member,
    rename_group,
    set_notice,
    set_pauses_sla,
    types_using,
)
from app.request_questions import (
    KINDS as QUESTION_KINDS,
    QuestionError,
    add_question,
    delete_question,
    all_questions_by_type,
    answered_question_ids,
    move_question,
    update_question,
)
from app.subrequests import (
    TemplateError as SubTemplateError,
    all_templates_by_type,
    delete_template as delete_sub_template,
    describe_template,
    format_conditions,
    move_template,
    save_template as save_sub_template,
)
from app.icon_upload import MAX_BYTES as MAX_ICON_BYTES, MAX_NAME_LENGTH as MAX_ICON_NAME_LENGTH, ERRORS as ICON_ERRORS, IconError, add_icon, all_icons, delete_icon
from app.models import RequestIcon
from app.request_icons import custom_icon_id, custom_icon_name
from app.request_types import (
    ICONS,
    MAILBOX_ACTION_LABELS,
    MAX_DESCRIPTION_LENGTH as MAX_REQUEST_DESCRIPTION_LENGTH,
    MAX_NAME_LENGTH as MAX_REQUEST_NAME_LENGTH,
    RequestTypeError,
    TypeDefaults,
    all_request_types,
    self_triage_defaults,
    create_request_type,
    update_request_type,
)
from app.canned import (
    MAX_TITLE_LENGTH,
    PLACEHOLDERS,
    CannedError,
    all_canned,
    create_canned,
    update_canned,
)
from app.config import settings
from app.email_templates import (
    AUDIENCE_OF,
    AUDIENCES,
    MAX_BODY_LENGTH as MAX_EMAIL_BODY_LENGTH,
    MAX_SUBJECT_LENGTH as MAX_EMAIL_SUBJECT_LENGTH,
    REGISTRY as EMAIL_TEMPLATES,
    TemplateError,
    current_text,
    customised_keys,
    definition as email_template_def,
    is_customised,
    render_preview,
    reset_template,
    save_template,
)
from app.database import get_session
from app.feedback import SORTS as feedback_sorts, feedback_page, resolvers_with_feedback
from app.forms import MAX_MESSAGE_LENGTH, optional_int
from app.followers import InvalidEmail, normalise_email
from app import treat_as_empty
from app.thanks_rules import (
    MATCH_TYPES as THANKS_MATCH_TYPES,
    MAX_PATTERN_LENGTH as THANKS_MAX_PATTERN,
    MAX_RULE_LENGTH as THANKS_MAX_LENGTH,
    ThanksRuleError,
    add_rule as add_thanks_rule,
    all_rules as all_thanks_rules,
    candidate_to_rule,
    describe as describe_thanks_rule,
    dismiss_candidate,
    pending_candidates,
    set_rule_enabled as set_thanks_rule_enabled,
    update_rule as update_thanks_rule,
)
from app.never_follow import MAX_REASON_LENGTH, NeverFollowError, add_listed, all_listed, remove_listed
from app.models import (
    FINISHED_STATUSES,
    ActivityLog,
    ApprovalGroup,
    AuditLog,
    CannedResponse,
    Category,
    GraphNotification,
    GraphSubscription,
    InboundMail,
    LinkedIdentity,
    MailSyncState,
    OutboundEmail,
    RequestType,
    RequestSubTemplate,
    RequestTypeQuestion,
    ScheduledJob,
    ScheduledJobRun,
    Setting,
    MembershipLevel,
    Team,
    TeamMembership,
    Ticket,
    User,
    UserPermission,
    UserRole,
)
from app.pagination import paginate
from app.reactions import parse_mapping
from app.job_runs import OUTCOME_LABELS, describe, latest_problem_jobs, latest_run_sentences, requested_label, run_label_and_tone
from app.job_errors import outage_refusal_key, outage_sentence, run_now_key, run_now_sentence, summarise_error
from app.scheduled_jobs import SCHEDULED_JOBS, WARNINGS, job_health, run_now, run_now_refusal, status_line, timing, within_a_tick
from app.settings_store import (
    MAX_TEAMS_REPLY_FALLBACK_MINUTES,
    TEAMS_REPLY_EMAIL_FALLBACK_MINUTES,
    BANK_HOLIDAY_REGION,
    APPROVAL_DEFAULT_PASS_PERCENT,
    DUE_DAYS_BEFORE_REQUIRED_BY,
    REQUIRED_BY_LEAD_DAYS,
    SR_FIRST_RESPONSE_MINUTES,
    SR_FULFILMENT_DAYS,
    JOB_LATE_MINUTES,
    MIN_NOTIFICATION_DELETE_DAYS,
    MSP_BUSINESS_END,
    MSP_BUSINESS_START,
    NOTIFICATION_DELETE_AFTER_DAYS,
    NOTIFICATION_KEEP_DISMISSED_DAYS,
    GROUP_KEYS,
    GROUP_LEDES,
    GROUPS,
    REGISTRY,
    get_int_setting,
    get_setting,
    group_definitions,
    search_definitions,
    set_setting,
)
from app.msp import compile_subject_pattern
from app.approvals import drop_votes_of, start_waiting_rounds
from app.sessions import live_session_counts, revoke_user_sessions
from app.inbound import IGNORED_FLOOD
from app.subscriptions import CATCH_UP_PROBLEM, SUBSCRIPTION_PROBLEM, health_problems, mail_folder, sent_folder, subscription_resource
from app.teams import MAX_ATTEMPTS
from app.navigation import allowed_admin_pages
from app.time_zones import parse_clock, parse_dates, valid_zone, zone_for_user
from app.ticket_service import EVENT_CATEGORY_REVIEWED, get_by_number, record_event

router = APIRouter(prefix="/admin", tags=["admin"])

require_super_admin = require_roles(UserRole.SUPER_ADMIN)
require_request_templates = require_permission(MANAGE_REQUEST_TEMPLATES)


# ---- Admin home (9H) ------------------------------------------------------------------------------------------

@router.get("", response_class=HTMLResponse)
def admin_home(request: Request, user: User = Depends(get_current_user), session: Session = Depends(get_session)):
    """What needs a look first, then a card per admin group: open to anyone who may open at least one admin page,
    and showing only what those pages show."""
    allowed = allowed_admin_pages(session, user)
    if not allowed:
        raise HTTPException(status_code=403, detail="Not permitted")
    now = datetime.now(timezone.utc)
    zone = zone_for_user(session, user)
    return templates.TemplateResponse(
        request,
        "admin_home.html",
        {
            "user": user,
            "attention": needs_attention(session, allowed, now, zone),
            "cards": area_cards(session, allowed, now, zone),
        },
    )


def _person_redirect(user_id: int, section: str = "", done: str = "") -> RedirectResponse:
    """After a change to one person the browser goes back to their page, on the card the change came from."""
    return RedirectResponse(person_url(user_id, section, done), status_code=303)


LINKS_TAB = "/admin/users?tab=links"


def _pending_link_count(session: Session) -> int:
    return session.exec(select(func.count()).select_from(LinkedIdentity).where(LinkedIdentity.status == links.PENDING)).one()


USERS_RESULTS = "users-results"  # the id of the wrapper the live filters swap
USERS_SORTS = {"person": ("Person", "asc")}  # the sortable columns: key -> (label, the direction a first click gives); by email


@router.get("/users", response_class=HTMLResponse)
def list_users(
    request: Request,
    page: int = 1,
    inactive: Optional[str] = None,
    link_error: str = "",
    account: str = "",
    aliases: int = 0,
    q: str = "",
    role: str = "",
    team: str = "",
    status: str = "",
    selected_id: str = Query("", alias="user"),
    new: str = "",
    tab: str = "",
    sort: Optional[str] = None,
    dir: Optional[str] = None,
    user: User = Depends(require_super_admin),
    session: Session = Depends(get_session),
):
    """The people table (#322); a person opens on their own page. `?user=<id>` is the old link to a person: it
    redirects. `?new=1` is the new-account view and `?tab=links` the link requests. A value that means nothing
    is "nobody", not an error page."""
    if selected_id.isascii() and selected_id.isdigit() and int(selected_id) < 2**31:
        return RedirectResponse(person_url(int(selected_id)), status_code=303)
    teams = session.exec(select(Team).order_by(Team.name)).all()
    if new.strip() not in ("", "0"):
        return templates.TemplateResponse(
            request, "admin_user_new.html", {"user": user, "teams": teams, "levels": list(MembershipLevel), "roles": list(UserRole)}
        )
    if tab == "links":
        pending_links = links.rows_for(session, links.PENDING)
        return templates.TemplateResponse(
            request,
            "admin_users_links.html",
            {
                "user": user,
                "pending_links": pending_links,
                "pending_count": len(pending_links),
                "active_links": links.rows_for(session, links.ACTIVE, aliases=bool(aliases), limit=200),
                "show_aliases": bool(aliases),
                "link_error": links.link_error_sentence(session, link_error, account),
            },
        )

    sort, direction = checked_sort(sort, dir, USERS_SORTS, "person")
    query = select(User).order_by(*((User.email.desc(), User.id.desc()) if direction == "desc" else (User.email.asc(), User.id.asc())))
    # Inactive agents who still hold open tickets: the tickets need a new assignee (#158).
    only_stranded = inactive == "open_tickets"
    if only_stranded:
        query = query.where(
            User.is_active.is_(False),
            select(Ticket.id)
            .where(Ticket.assigned_agent_id == User.id, Ticket.status.not_in(FINISHED_STATUSES))
            .exists(),
        )
    query = filter_users(query, q, role, team, status)
    users_page = paginate(session, query, page, request.query_params)
    return templates.TemplateResponse(
        request,
        "_users_results.html" if wants_results_only(request, USERS_RESULTS) else "admin_users.html",
        {
            **list_context(request, "/admin/users", USERS_RESULTS, USERS_SORTS, sort, direction),
            "only_stranded": only_stranded,
            "page": users_page,
            "rows": list_rows(session, users_page.items),
            "teams": teams,
            "roles": list(UserRole),
            "role_tone": ROLE_TONE,
            "statuses": USER_STATUS_LABELS,
            "filters": {"q": q.strip(), "role": role, "team": team.strip(), "status": status},
            "pending_count": _pending_link_count(session),
            "user": user,
        },
    )


@router.get("/users/{user_id}", response_class=HTMLResponse)
def person_page(
    request: Request,
    user_id: int,
    done: str = "",
    user: User = Depends(require_super_admin),
    session: Session = Depends(get_session),
):
    """One person on their own page (#322): At a glance, then a card per job (app/admin_people.py)."""
    person = session.get(User, user_id) if 0 < user_id < 2**31 else None
    if person is None:
        raise HTTPException(status_code=404, detail="User not found")
    return templates.TemplateResponse(request, "admin_user_person.html", person_page_context(session, user, person, done=done))


def _links_tab(return_to: str = "") -> str:
    """The Link requests tab as the person left it (`aliases=1` shows old addresses): the page's own hidden return_to (#504)."""
    if not return_to.startswith("/admin/users?"):
        return LINKS_TAB
    target = back_to(return_to, LINKS_TAB)
    return target if "tab=links" in target else LINKS_TAB  # only ever the Link requests tab


def _users_with_link_error(refusal: links.LinkError, return_to: str = "") -> RedirectResponse:
    """Back to the Link requests tab with the refusal as its key (links.LINK_ERRORS), never its words."""
    named = {"account": refusal.account_id} if refusal.account_id else {}
    return RedirectResponse(back_to(_links_tab(return_to), LINKS_TAB, link_error=refusal.key, **named), status_code=303)


@router.get("/links/preview", response_class=HTMLResponse)
def preview_link(
    request: Request,
    main_email: str,
    other_email: str,
    admin: User = Depends(require_super_admin),
    session: Session = Depends(get_session),
):
    """Both accounts side by side (roles, teams, open tickets) before a super admin confirms a link. The main account
    is the one named first; the page says what is carried over and what is not."""
    main = session.exec(select(User).where(func.lower(User.email) == main_email.strip().lower())).first()
    secondary = session.exec(select(User).where(func.lower(User.email) == other_email.strip().lower())).first()
    if main is None or secondary is None:
        return _users_with_link_error(links.refused("accounts-missing"))
    try:
        links.check_pair(session, main, secondary)
    except links.LinkError as refusal:
        return _users_with_link_error(refusal)
    main_summary, secondary_summary = links.summarise(session, main), links.summarise(session, secondary)
    return templates.TemplateResponse(
        request,
        "admin_link_confirm.html",
        {
            "user": admin, "main": main_summary, "secondary": secondary_summary,
            "not_carried": links.not_carried_over(main_summary, secondary_summary),
        },
    )


@router.post("/links")
def create_link(
    main_id: int = Form(...),
    secondary_id: int = Form(...),
    admin: User = Depends(require_super_admin),
    session: Session = Depends(get_session),
):
    main, secondary = session.get(User, main_id), session.get(User, secondary_id)
    if main is None or secondary is None:
        raise HTTPException(status_code=404, detail="User not found")
    try:
        links.link_accounts(session, main=main, secondary=secondary, admin=admin)
        session.commit()
    except links.LinkError as refusal:
        session.rollback()
        return _users_with_link_error(refusal)
    return RedirectResponse(LINKS_TAB, status_code=303)


def _link_or_404(session: Session, link_id: int) -> LinkedIdentity:
    link = session.get(LinkedIdentity, link_id)
    if link is None:
        raise HTTPException(status_code=404, detail="Link not found")
    return link


@router.post("/links/{link_id}/approve")
def approve_link(
    link_id: int,
    return_to: str = Form("", max_length=512),
    admin: User = Depends(require_super_admin),
    session: Session = Depends(get_session),
):
    link = _link_or_404(session, link_id)
    try:
        links.approve(session, link, admin)
        session.commit()
    except links.LinkError as refusal:
        session.rollback()
        return _users_with_link_error(refusal, return_to)
    return RedirectResponse(_links_tab(return_to), status_code=303)


@router.post("/links/{link_id}/decline")
def decline_link(
    link_id: int,
    return_to: str = Form("", max_length=512),
    admin: User = Depends(require_super_admin),
    session: Session = Depends(get_session),
):
    link = _link_or_404(session, link_id)
    try:
        links.decline(session, link, admin)
        session.commit()
    except links.LinkError as refusal:
        session.rollback()
        return _users_with_link_error(refusal, return_to)
    return RedirectResponse(_links_tab(return_to), status_code=303)


@router.post("/links/{link_id}/unlink")
def unlink_link(
    request: Request,
    link_id: int,
    back: str = Form(""),
    return_to: str = Form("", max_length=512),
    admin: User = Depends(require_super_admin),
    session: Session = Depends(get_session),
):
    """`back` is the person whose page the Unlink button is on (#322): the browser returns there, and a refusal
    shows in that page's Linked identities card. Without it (the Link requests tab) it returns to the tab."""
    link = _link_or_404(session, link_id)
    person = session.get(User, int(back)) if back.isascii() and back.isdigit() and int(back) < 2**31 else None
    try:
        links.unlink(session, link, admin)
        session.commit()
    except links.LinkError as refusal:
        session.rollback()
        if person is not None:
            return refusal_page(request, session, admin, person, "linked", str(refusal))
        return _users_with_link_error(refusal, return_to)
    return _person_redirect(person.id, "linked", "unlinked") if person is not None else RedirectResponse(_links_tab(return_to), status_code=303)


@router.post("/users/{user_id}")
def update_user(
    request: Request,
    user_id: int,
    role: UserRole = Form(...),
    admin: User = Depends(require_super_admin),
    session: Session = Depends(get_session),
):
    target = session.get(User, user_id)
    if target is None:
        raise HTTPException(status_code=404, detail="User not found")

    if target.is_break_glass and role != UserRole.SUPER_ADMIN:
        return refusal_page(request, session, admin, target, "role", "A break-glass account stays a super admin; deactivate it instead")
    if target.role != role:
        log_action(session, admin.email, "user", target.id, "role_changed", f"{target.role.value} -> {role.value}")
        target.role = role
        # A changed role (including losing the agent role) ends every session of that person, so they sign in again.
        ended = revoke_user_sessions(session, target.id)
        if ended:
            log_action(session, admin.email, "user", target.id, "sessions_revoked", f"role changed; {ended} ended")
        if not emergency.may_hold_one(target) and target.emergency_password_hash:
            # End users get no outage-mode fallback (#164); the sign-in refuses them anyway, this leaves no hash behind.
            target.emergency_password_hash = target.emergency_password_set_at = target.emergency_password_used_at = None
            log_action(session, admin.email, "user", target.id, "emergency_password_invalidated", "role changed")
        if role not in ASSIGNABLE_ROLES:
            # Grants only mean something for a role that may hold them; drop them rather than leave them dormant.
            for row in session.exec(select(UserPermission).where(UserPermission.user_id == target.id)).all():
                log_action(session, admin.email, "user", target.id, "permission_revoked", row.permission)
                session.delete(row)

    session.add(target)
    session.commit()
    return _person_redirect(user_id, "role", "role")


@router.post("/users/{user_id}/permissions")
def set_user_permissions(
    request: Request,
    user_id: int,
    permissions: list[str] = Form(default=[]),
    admin: User = Depends(require_super_admin),
    session: Session = Depends(get_session),
):
    """Saves the ticked boxes as this person's extra permissions (app/permissions.py): grants the new
    ones, revokes the unticked ones, one audit entry each."""
    target = session.get(User, user_id)
    if target is None:
        raise HTTPException(status_code=404, detail="User not found")
    wanted = set(permissions)
    if not wanted <= set(PERMISSIONS):
        return refusal_page(request, session, admin, target, "perms", "Unknown permission")
    if wanted and target.role not in ASSIGNABLE_ROLES:
        return refusal_page(request, session, admin, target, "perms", "Only agents can be given extra permissions")
    rows = session.exec(select(UserPermission).where(UserPermission.user_id == target.id)).all()
    held = {row.permission: row for row in rows}
    if not target.is_active and wanted - set(held):
        return refusal_page(request, session, admin, target, "perms", "An inactive account cannot be given extra permissions")
    for key in sorted(wanted - set(held)):
        try:
            with session.begin_nested():  # a double submit may have added it already: not an error
                session.add(UserPermission(user_id=target.id, permission=key, granted_by=admin.email))
                session.flush()
        except IntegrityError:
            continue
        log_action(session, admin.email, "user", target.id, "permission_granted", key)
    for key, row in held.items():
        if key not in wanted:
            session.delete(row)
            log_action(session, admin.email, "user", target.id, "permission_revoked", key)
    session.commit()
    return _person_redirect(user_id, "perms", "perms")


@router.post("/users/{user_id}/memberships")
def set_membership(
    request: Request,
    user_id: int,
    team_id: int = Form(...),
    level: MembershipLevel = Form(...),
    admin: User = Depends(require_super_admin),
    session: Session = Depends(get_session),
):
    """Adds the user to a team, or changes their level if already a member."""
    target = session.get(User, user_id)
    team = session.get(Team, team_id)
    if target is None or team is None:
        raise HTTPException(status_code=404, detail="User or team not found")
    if target.role == UserRole.END_USER:
        # Team access only applies to agents; a row here would do nothing now and
        # quietly take effect if the person is made an agent later.
        return refusal_page(request, session, admin, target, "teams", "Make the user an agent before adding them to a team")

    membership = session.get(TeamMembership, (user_id, team_id))
    if membership is None:
        session.add(TeamMembership(user_id=user_id, team_id=team_id, level=level))
        log_action(session, admin.email, "user", target.id, "membership_added", f"{team.name}: {level.value}")
    elif membership.level != level:
        log_action(
            session, admin.email, "user", target.id, "membership_changed",
            f"{team.name}: {membership.level.value} -> {level.value}",
        )
        membership.level = level
        session.add(membership)
    session.commit()
    return _person_redirect(user_id, "teams", "teams")


@router.post("/users/{user_id}/memberships/{team_id}/remove")
def remove_membership(
    user_id: int,
    team_id: int,
    admin: User = Depends(require_super_admin),
    session: Session = Depends(get_session),
):
    membership = session.get(TeamMembership, (user_id, team_id))
    if membership is None:
        raise HTTPException(status_code=404, detail="Membership not found")

    team = session.get(Team, team_id)
    log_action(
        session, admin.email, "user", user_id, "membership_removed",
        f"{team.name if team else team_id}: {membership.level.value}",
    )
    session.delete(membership)
    session.commit()
    return _person_redirect(user_id, "teams", "teams")


@router.post("/users/{user_id}/active")
def set_user_active(
    request: Request,
    user_id: int,
    is_active: bool = Form(...),
    admin: User = Depends(require_super_admin),
    session: Session = Depends(get_session),
):
    """An inactive person is no longer polled for out-of-office, cannot sign in, and every session of theirs
    ends at once (#157)."""
    target = session.get(User, user_id)
    if target is None:
        raise HTTPException(status_code=404, detail="User not found")
    if is_active and links.link_of(session, target) is not None:
        return refusal_page(request, session, admin, target, "status", "This account was merged into another by a link; unlink it to use it again")
    if target.is_active != is_active:
        log_action(session, admin.email, "user", target.id, "activated" if is_active else "deactivated", "")
        target.is_active = is_active
        session.add(target)
        if not is_active:
            ended = revoke_user_sessions(session, target.id)
            if ended:
                log_action(session, admin.email, "user", target.id, "sessions_revoked", f"deactivated; {ended} ended")
            drop_votes_of(session, target, admin.email)  # their unanswered approval votes are dropped (#161)
        else:
            start_waiting_rounds(session, admin.email)  # a request waiting for approvers may now have one (#161)
        session.commit()
    return _person_redirect(user_id, "status", "activated" if is_active else "deactivated")


@router.post("/users/{user_id}/sign-out")
def sign_out_user_everywhere(
    user_id: int,
    admin: User = Depends(require_super_admin),
    session: Session = Depends(get_session),
):
    """Ends every signed-in session of this person (a lost laptop, a leaver). They can sign in again."""
    target = session.get(User, user_id)
    if target is None:
        raise HTTPException(status_code=404, detail="User not found")
    ended = revoke_user_sessions(session, target.id)
    log_action(session, admin.email, "user", target.id, "signed_out_everywhere", f"by a super admin; {ended} ended")
    session.commit()
    return _person_redirect(user_id, "signin", "signed_out")


@router.post("/users/{user_id}/clear-oid")
def clear_user_object_id(
    request: Request,
    user_id: int,
    admin: User = Depends(require_super_admin),
    session: Session = Depends(get_session),
):
    """Un-binds the Entra object id, so the next Entra sign-in with this email binds the new directory
    account (a re-hire, a recreated account). Their sessions end too. Never automatic (#157)."""
    target = session.get(User, user_id)
    if target is None:
        raise HTTPException(status_code=404, detail="User not found")
    if target.entra_object_id is None:
        return refusal_page(request, session, admin, target, "signin", "This user has no stored object id")
    log_action(session, admin.email, "user", target.id, "oid_cleared", f"was {target.entra_object_id}")
    target.entra_object_id = None
    session.add(target)
    revoke_user_sessions(session, target.id)
    session.commit()
    return _person_redirect(user_id, "signin", "oid_cleared")


@router.post("/users/{user_id}/unlock")
def unlock_user(
    user_id: int,
    admin: User = Depends(require_super_admin),
    session: Session = Depends(get_session),
):
    """Clears the failed-attempt count and any lock on a local account."""
    target = session.get(User, user_id)
    if target is None:
        raise HTTPException(status_code=404, detail="User not found")

    log_action(
        session, admin.email, "user", target.id, "unlocked",
        f"failed attempts {target.failed_login_count}, locked until {target.locked_until}",
    )
    target.failed_login_count = 0
    target.locked_until = None
    session.add(target)
    session.commit()
    return _person_redirect(user_id, "signin", "unlocked")


@router.post("/users/{user_id}/emergency-password")
def issue_emergency_password(
    request: Request,
    user_id: int,
    admin: User = Depends(require_super_admin),
    session: Session = Depends(get_session),
):
    """Sets or resets an agent's emergency password (#428). The app makes it up; it is shown once, in this response
    (not a redirect, never cached), and nowhere else."""
    target = session.get(User, user_id)
    if target is None:
        raise HTTPException(status_code=404, detail="User not found")
    if not emergency.may_hold_one(target):
        return refusal_page(request, session, admin, target, "signin", "This account cannot hold an emergency password.")
    if not target.is_active:
        return refusal_page(request, session, admin, target, "signin", "This account is inactive. Activate it first.")
    try:
        password = emergency.issue_for(session, target, admin)
    except emergency.PasswordRefused as refused:
        return refusal_page(request, session, admin, target, "signin", str(refused))
    session.commit()
    session.refresh(target)
    return templates.TemplateResponse(
        request,
        "admin_user_person.html",
        person_page_context(session, admin, target, issued_password=password),
        headers={"Cache-Control": "no-store"},
    )


@router.post("/users")
def create_local_user(
    email: str = Form(...),
    display_name: str = Form(...),
    password: str = Form(...),
    role: UserRole = Form(...),
    team_id: Optional[str] = Form(None),
    level: MembershipLevel = Form(MembershipLevel.MEMBER),
    admin: User = Depends(require_super_admin),
    session: Session = Depends(get_session),
):
    existing = session.exec(select(User).where(User.email == email.lower())).first()
    if existing:
        raise HTTPException(status_code=400, detail="A user with that email already exists")

    parsed_team_id = optional_int(team_id)
    team = session.get(Team, parsed_team_id) if parsed_team_id is not None else None
    if parsed_team_id is not None and team is None:
        raise HTTPException(status_code=400, detail="Team does not exist")
    if team is not None and role == UserRole.END_USER:
        raise HTTPException(status_code=400, detail="Team access only applies to agents")

    local_user = User(
        email=email.lower(),
        display_name=display_name,
        role=role,
        password_hash=hash_password(password),
    )
    session.add(local_user)
    session.flush()
    log_action(session, admin.email, "user", local_user.id, "created", f"local account, role={role}")
    if team is not None:
        session.add(TeamMembership(user_id=local_user.id, team_id=team.id, level=level))
        log_action(session, admin.email, "user", local_user.id, "membership_added", f"{team.name}: {level.value}")
    session.commit()
    return _person_redirect(local_user.id)


def _query_id(value: Optional[str]) -> Optional[int]:
    """An id from a page's query string (?team=, ?category=): a value that means nothing is ignored, not a 400."""
    try:
        number = int((value or "").strip())
    except ValueError:
        return None
    return number if 0 < number < 2**31 else None  # beyond the integer column's range it matches nothing


def _wants_new(value: Optional[str]) -> bool:
    """?new= on a list-and-panel page: any value but empty, 0, false or no opens the create panel."""
    return (value or "").strip().lower() not in ("", "0", "false", "no")


@router.get("/teams", response_class=HTMLResponse)
def list_teams(
    request: Request,
    team: Optional[str] = None,
    new: Optional[str] = None,
    user: User = Depends(require_super_admin),
    session: Session = Depends(get_session),
):
    teams = session.exec(select(Team).order_by(Team.name)).all()
    member_counts = dict(
        session.exec(select(TeamMembership.team_id, func.count(TeamMembership.user_id)).group_by(TeamMembership.team_id)).all()
    )
    ticket_counts = dict(
        session.exec(select(Ticket.team_id, func.count(Ticket.id)).group_by(Ticket.team_id)).all()
    )
    selected_id = _query_id(team)
    selected = session.get(Team, selected_id) if selected_id is not None else None
    selected_members = (
        session.exec(
            select(User, TeamMembership.level)
            .join(TeamMembership, TeamMembership.user_id == User.id)
            .where(TeamMembership.team_id == selected.id)
            .order_by(User.display_name)
        ).all()
        if selected is not None
        else []
    )
    return templates.TemplateResponse(
        request,
        "admin_teams.html",
        {
            "selected": selected,
            "selected_members": selected_members,
            "creating": _wants_new(new) and selected is None,
            "teams": teams,
            "teams_by_id": {team.id: team for team in teams},
            "member_counts": member_counts,
            "ticket_counts": ticket_counts,
            "user": user,
        },
    )

@router.post("/teams/{team_id}/msp-handoff")
def set_team_msp_handoff(
    team_id: int,
    included: Optional[str] = Form(None),
    admin: User = Depends(require_super_admin),
    session: Session = Depends(get_session),
):
    """Includes a team in (or leaves it out of) the automatic MSP handoff (app/msp.py)."""
    team = session.get(Team, team_id)
    if team is None:
        raise HTTPException(status_code=404, detail="Team not found")
    want = bool(included)
    if team.msp_handoff_included != want:
        team.msp_handoff_included = want
        session.add(team)
        log_action(session, admin.email, "team", team.id, "msp_handoff_included" if want else "msp_handoff_excluded", team.name)
        session.commit()
    return RedirectResponse(f"/admin/teams?team={team_id}", status_code=303)


@router.post("/teams")
def create_team(
    name: str = Form(...),
    parent_team_id: Optional[str] = Form(None),
    admin: User = Depends(require_super_admin),
    session: Session = Depends(get_session),
):
    existing = session.exec(select(Team).where(Team.name == name)).first()
    if existing:
        raise HTTPException(status_code=400, detail="A team with that name already exists")

    parent_id = optional_int(parent_team_id)
    parent = session.get(Team, parent_id) if parent_id is not None else None
    if parent_id is not None and parent is None:
        raise HTTPException(status_code=400, detail="Parent team does not exist")
    if parent is not None and parent.parent_team_id is not None:
        raise HTTPException(status_code=400, detail="Teams go one level deep: a sub-team cannot have its own sub-teams")

    team = Team(name=name, parent_team_id=parent_id)
    session.add(team)
    session.flush()
    log_action(session, admin.email, "team", team.id, "created", f"{name} (sub-team of {parent.name})" if parent else name)
    session.commit()
    return RedirectResponse(f"/admin/teams?team={team.id}", status_code=303)


FEEDBACK_RESULTS = "feedback-results"  # the id of the wrapper the live filters swap
FEEDBACK_SORTS = feedback_sorts  # Time and Rating (app/feedback.py)


@router.get("/feedback", response_class=HTMLResponse)
def view_feedback(
    request: Request,
    agent: Optional[str] = None,
    rating: Optional[str] = None,
    sort: Optional[str] = None,
    dir: Optional[str] = None,
    page: int = 1,
    user: User = Depends(require_super_admin),
    session: Session = Depends(get_session),
):
    agent_id, chosen_rating = optional_int(agent), optional_int(rating)
    sort, direction = checked_sort(sort, dir, FEEDBACK_SORTS, "time")
    entries = feedback_page(session, user, page, request.query_params, agent_id=agent_id, rating=chosen_rating, sort=sort, direction=direction)
    # Current agents plus anyone who has feedback (a resolver since demoted still has to be filterable).
    agents = resolvers_with_feedback(session)
    names = {u.id: u for u in agents}
    return templates.TemplateResponse(
        request,
        "_feedback_results.html" if wants_results_only(request, FEEDBACK_RESULTS) else "admin_feedback.html",
        {
            **list_context(request, "/admin/feedback", FEEDBACK_RESULTS, FEEDBACK_SORTS, sort, direction),
            "page": entries, "agents": agents, "names": names, "agent": agent_id, "rating": chosen_rating, "user": user,
        },
    )


AUDIT_RESULTS = "audit-results"  # the id of the wrapper the live filters swap
AUDIT_SORTS = {"time": ("Time", "desc")}  # the sortable columns: key -> (label, the direction a first click gives)
AUDIT_ENTITY_TYPES = ["ticket", "ticket_batch", "user", "team", "category", "setting", "email_template", "report", "subject_access"]


@router.get("/audit-log", response_class=HTMLResponse)
def view_audit_log(
    request: Request,
    entity_type: Optional[str] = None,
    actor: Optional[str] = None,
    subject_user_id: Optional[str] = None,
    sort: Optional[str] = None,
    dir: Optional[str] = None,
    page: int = 1,
    user: User = Depends(require_super_admin),
    session: Session = Depends(get_session),
):
    parsed_subject_user_id = optional_int(subject_user_id)
    sort, direction = checked_sort(sort, dir, AUDIT_SORTS, "time")

    newest_first = direction != "asc"  # the default, and what a blank sort means
    query = select(AuditLog).order_by(*((AuditLog.created_at.desc(), AuditLog.id.desc()) if newest_first else (AuditLog.created_at.asc(), AuditLog.id.asc())))
    if entity_type:
        query = query.where(AuditLog.entity_type == entity_type)
    if actor:
        query = query.where(AuditLog.actor_email == actor)
    if parsed_subject_user_id is not None:
        query = query.where(AuditLog.entity_type == "user", AuditLog.entity_id == parsed_subject_user_id)

    entries_page = paginate(session, query, page, request.query_params)
    actors = session.exec(select(AuditLog.actor_email).distinct().order_by(AuditLog.actor_email)).all()
    users = session.exec(select(User).order_by(User.email)).all()

    results_only = wants_results_only(request, AUDIT_RESULTS)
    return templates.TemplateResponse(
        request,
        "_audit_log_results.html" if results_only else "admin_audit_log.html",
        {
            **list_context(request, "/admin/audit-log", AUDIT_RESULTS, AUDIT_SORTS, sort, direction),
            "page": entries_page,
            "entity_types": AUDIT_ENTITY_TYPES,
            "actors": actors,
            "users": users,
            "entity_type": entity_type,
            "actor": actor,
            "subject_user_id": parsed_subject_user_id,
            "user": user,
        },
    )


# ---- Categories ----------------------------------------------------------------


@router.get("/categories", response_class=HTMLResponse)
def list_categories(
    request: Request,
    category: Optional[str] = None,
    new: Optional[str] = None,
    user: User = Depends(require_super_admin),
    session: Session = Depends(get_session),
):
    chosen_id = _query_id(category)
    ensure_other(session)
    session.commit()
    categories = session.exec(select(Category).order_by(Category.name)).all()
    teams = session.exec(select(Team).order_by(Team.name)).all()
    mains = sorted((c for c in categories if c.parent_id is None), key=lambda c: (c.is_other, c.name.lower()))
    subs: dict[int, list[Category]] = {}
    for child in categories:
        if child.parent_id is not None:
            subs.setdefault(child.parent_id, []).append(child)
    by_id = {c.id: c for c in categories}
    chosen = by_id.get(chosen_id)
    team_names = {team.id: team.name for team in teams}
    escalation_text = {}
    for c in categories:
        if c.parent_id is not None and c.escalation_inherits:
            escalation_text[c.id] = "Same as " + by_id[c.parent_id].name
        else:
            escalation_text[c.id] = team_names.get(c.escalation_team_id, "MSP") if c.escalation_team_id else "MSP"
    return templates.TemplateResponse(
        request,
        "admin_categories.html",
        {
            "selected": chosen,
            "creating": new if new in ("main", "sub") and chosen is None else None,
            "escalation_text": escalation_text,
            "mains": mains,
            "subs": subs,
            "teams": teams,
            "teams_by_id": {team.id: team for team in teams},
            "user": user,
        },
    )


@router.post("/categories")
def add_category(
    name: str = Form(..., max_length=200),
    parent_id: Optional[str] = Form(None),
    team_id: Optional[str] = Form(None),
    escalation: Optional[str] = Form(None),
    admin: User = Depends(require_super_admin),
    session: Session = Depends(get_session),
):
    try:
        category = create_category(
            session, name, optional_int(parent_id), optional_int(team_id), escalation or None
        )
    except CategoryError as error:
        raise HTTPException(status_code=400, detail=str(error))
    log_action(session, admin.email, "category", category.id, "created", path_of(session, category))
    default = "inherit" if category.parent_id is not None else "msp"
    if escalation and escalation != default:
        log_action(
            session, admin.email, "category", category.id, "escalation_changed",
            f"{path_of(session, category)}: {_escalation_label(session, category)}",
        )
    session.commit()
    return RedirectResponse(f"/admin/categories?category={category.id}", status_code=303)


@router.post("/categories/{category_id}")
def update_category(
    category_id: int,
    team_id: Optional[str] = Form(None),
    escalation: Optional[str] = Form(None),
    is_active: Optional[str] = Form(None),
    admin: User = Depends(require_super_admin),
    session: Session = Depends(get_session),
):
    """Sets a main category's team and where it escalates to, or a sub-category's
    escalation (inherit, MSP or a team), or switches a category on or off. Switching
    off hides it from triage; tickets already in it are untouched."""
    category = session.get(Category, category_id)
    if category is None:
        raise HTTPException(status_code=404, detail="Category not found")

    if escalation is not None:
        _set_escalation(session, admin, category, escalation)

    if category.parent_id is None:
        new_team = optional_int(team_id)
        if new_team is not None and session.get(Team, new_team) is None:
            raise HTTPException(status_code=400, detail="That team does not exist")
        if new_team is None and not category.is_other:
            raise HTTPException(status_code=400, detail="A main category needs a team")
        if new_team != category.team_id:
            log_action(session, admin.email, "category", category.id, "team_changed", f"{category.team_id} -> {new_team}")
            category.team_id = new_team

    # Other has no tick-box (it is always on), so a missing field must not read as
    # 'switch off'. Anything else is on only when its box is ticked.
    active = True if category.is_other else is_active == "on"
    if active != category.is_active:
        log_action(session, admin.email, "category", category.id, "activated" if active else "deactivated", path_of(session, category))
        category.is_active = active

    session.add(category)
    session.commit()
    return RedirectResponse(f"/admin/categories?category={category_id}", status_code=303)


def _escalation_label(session: Session, category: Category) -> str:
    """The audit wording for a category's escalation target: inherit, MSP or the team's name."""
    if category.escalation_inherits and category.parent_id is not None:
        return "inherit"
    return session.get(Team, category.escalation_team_id).name if category.escalation_team_id else "MSP"


def _set_escalation(session: Session, admin: User, category: Category, choice: str) -> None:
    """choice is "inherit" (sub-categories only), "msp", or a team id."""
    try:
        inherits, team_id = parse_escalation(session, category, choice)
    except CategoryError as error:
        raise HTTPException(status_code=400, detail=str(error))
    if (category.escalation_inherits, category.escalation_team_id) != (inherits, team_id):
        category.escalation_inherits, category.escalation_team_id = inherits, team_id
        session.add(category)
        log_action(
            session, admin.email, "category", category.id, "escalation_changed",
            f"{path_of(session, category)}: {_escalation_label(session, category)}",
        )


# ---- Canned responses -----------------------------------------------------------


@router.get("/canned", response_class=HTMLResponse)
def list_canned(
    request: Request,
    chosen: Optional[str] = Query(None, alias="response"),
    new: Optional[str] = None,
    user: User = Depends(require_super_admin),
    session: Session = Depends(get_session),
):
    responses = all_canned(session)
    selected = next((r for r in responses if r.id == _query_id(chosen)), None)
    return templates.TemplateResponse(
        request,
        "admin_canned.html",
        {
            "selected": selected,
            "creating": _wants_new(new) and selected is None,
            "responses": responses,
            "placeholders": PLACEHOLDERS,
            "max_title_length": MAX_TITLE_LENGTH,
            "max_message_length": MAX_MESSAGE_LENGTH,
            "user": user,
        },
    )


@router.post("/canned")
def add_canned(
    title: str = Form(..., max_length=500),
    body: str = Form(..., max_length=MAX_MESSAGE_LENGTH + 1000),
    admin: User = Depends(require_super_admin),
    session: Session = Depends(get_session),
):
    try:
        canned = create_canned(session, title, body)
    except CannedError as error:
        raise HTTPException(status_code=400, detail=str(error))
    log_action(session, admin.email, "canned_response", canned.id, "created", canned.title)
    session.commit()
    return RedirectResponse(f"/admin/canned?response={canned.id}", status_code=303)


@router.post("/canned/{canned_id}")
def edit_canned(
    canned_id: int,
    title: str = Form(..., max_length=500),
    body: str = Form(..., max_length=MAX_MESSAGE_LENGTH + 1000),
    is_active: Optional[str] = Form(None),
    admin: User = Depends(require_super_admin),
    session: Session = Depends(get_session),
):
    canned = session.get(CannedResponse, canned_id)
    if canned is None:
        raise HTTPException(status_code=404, detail="Canned response not found")
    was_active = canned.is_active
    old_title, old_body = canned.title, canned.body
    try:
        update_canned(session, canned, title, body, is_active == "on")
    except CannedError as error:
        raise HTTPException(status_code=400, detail=str(error))
    if (canned.title, canned.body) != (old_title, old_body):
        log_action(
            session, admin.email, "canned_response", canned.id, "edited",
            f"{old_title!r} -> {canned.title!r}" if canned.title != old_title else canned.title,
        )
    if canned.is_active != was_active:
        log_action(
            session, admin.email, "canned_response", canned.id,
            "activated" if canned.is_active else "deactivated", canned.title,
        )
    session.commit()
    return RedirectResponse(f"/admin/canned?response={canned.id}", status_code=303)


# ---- Never-follow list (4B-2) ----------------------------------------------------------


@router.get("/never-follow", response_class=HTMLResponse)
def list_never_follow(
    request: Request,
    user: User = Depends(require_super_admin),
    session: Session = Depends(get_session),
):
    return templates.TemplateResponse(
        request, "admin_never_follow.html",
        {"rows": all_listed(session), "max_reason_length": MAX_REASON_LENGTH, "user": user},
    )


@router.post("/never-follow")
def add_never_follow(
    email: str = Form(..., max_length=254),
    reason: str = Form("", max_length=1000),
    admin: User = Depends(require_super_admin),
    session: Session = Depends(get_session),
):
    try:
        address = normalise_email(email)
        row = add_listed(session, address, reason, admin.email)
    except InvalidEmail:
        raise HTTPException(status_code=400, detail="That is not a valid email address")
    except NeverFollowError as error:
        raise HTTPException(status_code=400, detail=str(error))
    log_action(session, admin.email, "never_follow", row.id, "added", f"{row.email}: {row.reason}" if row.reason else row.email)
    session.commit()
    return RedirectResponse("/admin/never-follow", status_code=303)


@router.post("/never-follow/{row_id}/remove")
def remove_never_follow(
    row_id: int,
    admin: User = Depends(require_super_admin),
    session: Session = Depends(get_session),
):
    email = remove_listed(session, row_id)
    if email is None:
        raise HTTPException(status_code=404, detail="Address not on the list")
    log_action(session, admin.email, "never_follow", row_id, "removed", email)
    session.commit()
    return RedirectResponse("/admin/never-follow", status_code=303)


# ---- Thank-you rules and review queue (4E-2) ---------------------------------------------


@router.get("/thanks-rules", response_class=HTMLResponse)
def list_thanks_rules(
    request: Request,
    user: User = Depends(require_super_admin),
    session: Session = Depends(get_session),
):
    return templates.TemplateResponse(
        request, "admin_thanks_rules.html",
        {
            "rules": all_thanks_rules(session), "candidates": pending_candidates(session),
            "match_types": THANKS_MATCH_TYPES, "max_pattern": THANKS_MAX_PATTERN, "max_length": THANKS_MAX_LENGTH,
            "user": user,
        },
    )


@router.post("/thanks-rules")
def add_thanks_rule_route(
    match_type: str = Form(..., max_length=20),
    pattern: str = Form(..., max_length=1000),
    max_length: str = Form(..., max_length=10),
    admin: User = Depends(require_super_admin),
    session: Session = Depends(get_session),
):
    try:
        rule = add_thanks_rule(session, match_type, pattern, max_length, admin.email)
    except ThanksRuleError as error:
        raise HTTPException(status_code=400, detail=str(error))
    log_action(session, admin.email, "thanks_rule", rule.id, "added", describe_thanks_rule(rule))
    session.commit()
    return RedirectResponse("/admin/thanks-rules", status_code=303)


@router.post("/thanks-rules/candidates/{candidate_id}/rule")
def thanks_candidate_to_rule(
    candidate_id: int,
    match_type: str = Form(..., max_length=20),
    pattern: str = Form(..., max_length=1000),
    max_length: str = Form(..., max_length=10),
    admin: User = Depends(require_super_admin),
    session: Session = Depends(get_session),
):
    try:
        made = candidate_to_rule(session, candidate_id, match_type, pattern, max_length, admin.email)
    except ThanksRuleError as error:
        raise HTTPException(status_code=400, detail=str(error))
    if made is None:
        raise HTTPException(status_code=404, detail="That reply is not waiting for review")
    _, rule = made
    log_action(session, admin.email, "thanks_rule", rule.id, "added_from_review", describe_thanks_rule(rule))
    session.commit()
    return RedirectResponse("/admin/thanks-rules", status_code=303)


@router.post("/thanks-rules/candidates/{candidate_id}/dismiss")
def dismiss_thanks_candidate(
    candidate_id: int,
    admin: User = Depends(require_super_admin),
    session: Session = Depends(get_session),
):
    row = dismiss_candidate(session, candidate_id, admin.email)
    if row is None:
        raise HTTPException(status_code=404, detail="That reply is not waiting for review")
    log_action(session, admin.email, "thanks_candidate", row.id, "dismissed", row.normalised_text[:200])
    session.commit()
    return RedirectResponse("/admin/thanks-rules", status_code=303)


@router.post("/thanks-rules/{rule_id}")
def edit_thanks_rule(
    rule_id: int,
    match_type: str = Form(..., max_length=20),
    pattern: str = Form(..., max_length=1000),
    max_length: str = Form(..., max_length=10),
    admin: User = Depends(require_super_admin),
    session: Session = Depends(get_session),
):
    try:
        rule = update_thanks_rule(session, rule_id, match_type, pattern, max_length)
    except ThanksRuleError as error:
        raise HTTPException(status_code=400, detail=str(error))
    if rule is None:
        raise HTTPException(status_code=404, detail="Rule not found")
    log_action(session, admin.email, "thanks_rule", rule.id, "edited", describe_thanks_rule(rule))
    session.commit()
    return RedirectResponse("/admin/thanks-rules", status_code=303)


@router.post("/thanks-rules/{rule_id}/{action}")
def toggle_thanks_rule(
    rule_id: int,
    action: str,
    admin: User = Depends(require_super_admin),
    session: Session = Depends(get_session),
):
    if action not in ("enable", "disable"):
        raise HTTPException(status_code=404, detail="Not found")
    rule = set_thanks_rule_enabled(session, rule_id, action == "enable")
    if rule is None:
        raise HTTPException(status_code=404, detail="Rule not found")
    log_action(session, admin.email, "thanks_rule", rule.id, action + "d", describe_thanks_rule(rule))
    session.commit()
    return RedirectResponse("/admin/thanks-rules", status_code=303)


# ---- "Treat as empty" rules (#359) ---------------------------------------------------------------


@router.get("/treat-as-empty", response_class=HTMLResponse)
def list_treat_as_empty(
    request: Request,
    user: User = Depends(require_super_admin),
    session: Session = Depends(get_session),
):
    return templates.TemplateResponse(
        request, "admin_treat_as_empty.html",
        {
            "rules": treat_as_empty.all_rules(session), "match_types": THANKS_MATCH_TYPES, "max_pattern": THANKS_MAX_PATTERN,
            "labels": treat_as_empty.CONTACT_LABELS, "user": user,
        },
    )


@router.post("/treat-as-empty")
def add_treat_as_empty(
    match_type: str = Form(..., max_length=20),
    pattern: str = Form(..., max_length=1000),
    admin: User = Depends(require_super_admin),
    session: Session = Depends(get_session),
):
    try:
        rule = treat_as_empty.add_rule(session, match_type, pattern, admin.email)
    except ThanksRuleError as error:
        raise HTTPException(status_code=400, detail=str(error))
    log_action(session, admin.email, "treat_as_empty_rule", rule.id, "added", treat_as_empty.describe(rule))
    session.commit()
    return RedirectResponse("/admin/treat-as-empty", status_code=303)


@router.post("/treat-as-empty/{rule_id}")
def edit_treat_as_empty(
    rule_id: int,
    match_type: str = Form(..., max_length=20),
    pattern: str = Form(..., max_length=1000),
    admin: User = Depends(require_super_admin),
    session: Session = Depends(get_session),
):
    try:
        rule = treat_as_empty.update_rule(session, rule_id, match_type, pattern)
    except ThanksRuleError as error:
        raise HTTPException(status_code=400, detail=str(error))
    if rule is None:
        raise HTTPException(status_code=404, detail="Rule not found")
    log_action(session, admin.email, "treat_as_empty_rule", rule.id, "edited", treat_as_empty.describe(rule))
    session.commit()
    return RedirectResponse("/admin/treat-as-empty", status_code=303)


@router.post("/treat-as-empty/{rule_id}/delete")
def delete_treat_as_empty(
    rule_id: int,
    admin: User = Depends(require_super_admin),
    session: Session = Depends(get_session),
):
    rule = treat_as_empty.delete_rule(session, rule_id)
    if rule is None:
        raise HTTPException(status_code=404, detail="Rule not found")
    log_action(session, admin.email, "treat_as_empty_rule", rule_id, "deleted", treat_as_empty.describe(rule))
    session.commit()
    return RedirectResponse("/admin/treat-as-empty", status_code=303)


@router.post("/treat-as-empty/{rule_id}/{action}")
def toggle_treat_as_empty(
    rule_id: int,
    action: str,
    admin: User = Depends(require_super_admin),
    session: Session = Depends(get_session),
):
    if action not in ("enable", "disable"):
        raise HTTPException(status_code=404, detail="Not found")
    rule = treat_as_empty.set_rule_enabled(session, rule_id, action == "enable")
    if rule is None:
        raise HTTPException(status_code=404, detail="Rule not found")
    log_action(session, admin.email, "treat_as_empty_rule", rule.id, action + "d", treat_as_empty.describe(rule))
    session.commit()
    return RedirectResponse("/admin/treat-as-empty", status_code=303)


MAX_FORM_TEXT = 50000  # a generous cap on posted template text; the real limits are in app/email_templates.py


# ---- Email templates (4T) --------------------------------------------------------------


def _email_templates_list(request: Request, user: User, session: Session):
    """The list page: every template under the audience it is for, with a chip when it differs from the default.
    The wording is edited on its own page (`/admin/email-templates/{key}`)."""
    groups = []
    customised = customised_keys(session)
    for audience_key, title, blurb in AUDIENCES:
        rows = [
            {"defn": defn, "customised": defn.key in customised}
            for defn in EMAIL_TEMPLATES.values() if AUDIENCE_OF[defn.key] == audience_key
        ]
        groups.append({"key": audience_key, "title": title, "blurb": blurb, "rows": rows})
    return templates.TemplateResponse(request, "admin_email_templates.html", {"groups": groups, "user": user})


def _email_template_editor(
    request: Request, user: User, session: Session, key: str, error: Optional[str] = None,
    draft_subject: str = "", draft_body: str = "", drafted: bool = False,
):
    """The editor page of one template. After a refused save the admin's own text is shown again, with the
    reason, so nothing typed is lost."""
    defn = EMAIL_TEMPLATES.get(key)
    if defn is None:
        raise HTTPException(status_code=404, detail="Email template not found")
    subject, body = current_text(session, key)
    subject = subject or ""
    if drafted:
        subject, body = draft_subject, draft_body
    try:
        preview, problem = render_preview(defn, subject, body), None
    except TemplateError as exc:
        preview, problem = None, str(exc)
    return templates.TemplateResponse(
        request,
        "admin_email_template_edit.html",
        {
            "defn": defn, "subject": subject, "body": body, "customised": is_customised(session, key),
            "preview": preview, "error": problem if drafted else None, "audience": AUDIENCE_OF[key],
            "max_subject_length": MAX_EMAIL_SUBJECT_LENGTH, "max_body_length": MAX_EMAIL_BODY_LENGTH, "user": user,
        },
        status_code=400 if drafted else 200,
    )


@router.get("/email-templates", response_class=HTMLResponse)
def list_email_templates(
    request: Request,
    user: User = Depends(require_super_admin),
    session: Session = Depends(get_session),
):
    return _email_templates_list(request, user, session)


@router.get("/email-templates/{key}", response_class=HTMLResponse)
def edit_email_template(
    request: Request,
    key: str,
    user: User = Depends(require_super_admin),
    session: Session = Depends(get_session),
):
    return _email_template_editor(request, user, session, key)


@router.post("/email-templates/{key}/preview", response_class=HTMLResponse)
def preview_email_template(
    request: Request,
    key: str,
    subject: str = Form("", max_length=MAX_FORM_TEXT),
    body: str = Form("", max_length=MAX_FORM_TEXT),
    user: User = Depends(require_super_admin),
):
    """The wording rendered with sample data, as the admin types. Saves nothing."""
    try:
        defn = email_template_def(key)
        preview, error = render_preview(defn, subject, body), None
    except TemplateError as problem:
        preview, error = None, str(problem)
    return templates.TemplateResponse(request, "_email_template_preview.html", {"preview": preview, "error": error})


@router.post("/email-templates/{key}")
def save_email_template(
    request: Request,
    key: str,
    subject: str = Form("", max_length=MAX_FORM_TEXT),
    body: str = Form(..., max_length=MAX_FORM_TEXT),
    admin: User = Depends(require_super_admin),
    session: Session = Depends(get_session),
):
    if key not in EMAIL_TEMPLATES:
        raise HTTPException(status_code=404, detail="Email template not found")
    before = current_text(session, key)
    try:
        save_template(session, key, subject, body, admin.email)
    except TemplateError as error:
        session.rollback()
        return _email_template_editor(request, admin, session, key, str(error), subject, body, drafted=True)
    after = current_text(session, key)
    if after != before:
        changed = [name for name, a, b in (("subject", before[0], after[0]), ("text", before[1], after[1])) if a != b]
        log_action(session, admin.email, "email_template", 0, "edited", f"{key}: {' and '.join(changed)} changed")
    session.commit()
    return RedirectResponse("/admin/email-templates", status_code=303)


@router.post("/email-templates/{key}/reset")
def reset_email_template(
    key: str,
    admin: User = Depends(require_super_admin),
    session: Session = Depends(get_session),
):
    if key not in EMAIL_TEMPLATES:
        raise HTTPException(status_code=404, detail="Email template not found")
    if reset_template(session, key):
        log_action(session, admin.email, "email_template", 0, "reset", f"{key}: back to the default")
    session.commit()
    return RedirectResponse("/admin/email-templates", status_code=303)


# ---- Approval groups --------------------------------------------------------------


@router.get("/approval-groups", response_class=HTMLResponse)
def list_approval_groups(
    request: Request,
    group: Optional[str] = None,
    new: Optional[str] = None,
    user: User = Depends(require_super_admin),
    session: Session = Depends(get_session),
):
    groups = [(g, members_of(session, g.id), types_using(session, g.id)) for g in all_groups(session)]
    selected = next((row for row in groups if row[0].id == _query_id(group)), None)
    return templates.TemplateResponse(
        request,
        "admin_approval_groups.html",
        {
            "selected": selected,
            "creating": _wants_new(new) and selected is None,
            "groups": groups,
            "max_name_length": MAX_GROUP_NAME_LENGTH,
            "max_notice_length": MAX_NOTICE_LENGTH,
            "user": user,
        },
    )


@router.post("/approval-groups")
def add_approval_group(
    name: str = Form(..., max_length=500),
    admin: User = Depends(require_super_admin),
    session: Session = Depends(get_session),
):
    try:
        group = create_group(session, name)
    except ApprovalGroupError as error:
        session.rollback()
        raise HTTPException(status_code=400, detail=str(error))
    log_action(session, admin.email, "approval_group", group.id, "created", group.name)
    session.commit()
    return RedirectResponse(f"/admin/approval-groups?group={group.id}", status_code=303)


@router.post("/approval-groups/{group_id}/rename")
def rename_approval_group(
    group_id: int,
    name: str = Form(..., max_length=500),
    admin: User = Depends(require_super_admin),
    session: Session = Depends(get_session),
):
    group = session.get(ApprovalGroup, group_id)
    if group is None:
        raise HTTPException(status_code=404, detail="Approval group not found")
    before = group.name
    try:
        rename_group(session, group, name)
    except ApprovalGroupError as error:
        session.rollback()
        raise HTTPException(status_code=400, detail=str(error))
    if before != group.name:
        log_action(session, admin.email, "approval_group", group.id, "renamed", f"{before!r} -> {group.name!r}")
    session.commit()
    return RedirectResponse(f"/admin/approval-groups?group={group_id}", status_code=303)


@router.post("/approval-groups/{group_id}/notice")
def set_approval_group_notice(
    group_id: int,
    request_notice: str = Form("", max_length=MAX_NOTICE_LENGTH + 500),
    admin: User = Depends(require_super_admin),
    session: Session = Depends(get_session),
):
    group = session.get(ApprovalGroup, group_id)
    if group is None:
        raise HTTPException(status_code=404, detail="Approval group not found")
    before = group.request_notice
    try:
        set_notice(session, group, request_notice)
    except ApprovalGroupError as error:
        session.rollback()
        raise HTTPException(status_code=400, detail=str(error))
    if before != group.request_notice:
        log_action(session, admin.email, "approval_group", group.id, "notice_changed", group.request_notice or "(default wording)")
    session.commit()
    return RedirectResponse(f"/admin/approval-groups?group={group_id}", status_code=303)


@router.post("/approval-groups/{group_id}/pauses-sla")
def set_approval_group_pauses_sla(
    group_id: int,
    pauses_sla: Optional[str] = Form(None),
    admin: User = Depends(require_super_admin),
    session: Session = Depends(get_session),
):
    group = session.get(ApprovalGroup, group_id)
    if group is None:
        raise HTTPException(status_code=404, detail="Approval group not found")
    before = group.pauses_sla
    set_pauses_sla(session, group, pauses_sla == "on")
    if before != group.pauses_sla:
        log_action(session, admin.email, "approval_group", group.id, "pauses_sla_changed", "pauses the SLA" if group.pauses_sla else "does not pause the SLA")
    session.commit()
    return RedirectResponse(f"/admin/approval-groups?group={group_id}", status_code=303)


@router.post("/approval-groups/{group_id}/members")
def add_approval_group_member(
    group_id: int,
    email: str = Form("", max_length=254),
    member_object_id: str = Form("", max_length=100),
    admin: User = Depends(require_super_admin),
    session: Session = Depends(get_session),
):
    """Adds a member: the person chosen in the directory picker (`member_object_id`, fetched again here; an account is made
    for someone who has never signed in, #497) or, with no script or nothing chosen, a typed address of an existing account."""
    group = session.get(ApprovalGroup, group_id)
    if group is None:
        raise HTTPException(status_code=404, detail="Approval group not found")
    created = False
    try:
        if member_object_id.strip():
            member, created = add_group_member_from_directory(session, group, admin, member_object_id)
        else:
            member = add_group_member(session, group, email)
    except ApprovalGroupError as error:
        session.rollback()
        raise HTTPException(status_code=400, detail=str(error))
    log_action(
        session, admin.email, "approval_group", group.id, "member_added",
        f"{member.email} (account created from the directory)" if created else member.email,
    )
    start_waiting_rounds(session, admin.email)  # a request waiting for approvers starts its round at once (#161)
    session.commit()
    return RedirectResponse(f"/admin/approval-groups?group={group_id}", status_code=303)


@router.post("/approval-groups/{group_id}/members/{user_id}/remove")
def remove_approval_group_member(
    group_id: int,
    user_id: int,
    admin: User = Depends(require_super_admin),
    session: Session = Depends(get_session),
):
    group = session.get(ApprovalGroup, group_id)
    if group is None:
        raise HTTPException(status_code=404, detail="Approval group not found")
    try:
        member = remove_group_member(session, group, user_id)
    except ApprovalGroupError as error:
        session.rollback()
        raise HTTPException(status_code=400, detail=str(error))
    log_action(session, admin.email, "approval_group", group.id, "member_removed", member.email)
    session.commit()
    return RedirectResponse(f"/admin/approval-groups?group={group_id}", status_code=303)


# ---- Request types (Service Requests) --------------------------------------------


def _type_snapshot(session: Session, request_type: RequestType) -> tuple:
    group = session.get(ApprovalGroup, request_type.approval_group_id) if request_type.approval_group_id else None
    return (
        request_type.name, request_type.description, group.name if group else "(none)",
        request_type.pass_percent, request_type.offers_required_by,
        request_type.due_days_before, request_type.queue_lead_days,
        _defaults_text(session, request_type), request_type.subrequests_need_own_approval,
        request_type.approvers_may_self_approve, request_type.is_featured, request_type.icon, request_type.mailbox_action,
        request_type.any_one_approver, request_type.first_response_minutes, request_type.fulfilment_days,
    )


def _defaults_text(session: Session, request_type: RequestType) -> str:
    team = session.get(Team, request_type.default_team_id) if request_type.default_team_id else None
    category = session.get(Category, request_type.default_category_id) if request_type.default_category_id else None
    return "team {}, category {}".format(team.name if team else "(none)", path_of(session, category) if category else "(none)")


def _stale_default_categories(session: Session, types: list[RequestType]) -> dict[int, str]:
    """A type's default category that has been switched off, by id, so the edit form still shows it as chosen
    (saving then says why it cannot be kept) instead of quietly clearing it."""
    stale = {}
    for request_type in types:
        category = session.get(Category, request_type.default_category_id) if request_type.default_category_id else None
        if category is not None and not is_selectable(session, category):
            stale[category.id] = f"{path_of(session, category)} (switched off)"
    return stale


def _defaults_from_form(team_id, category_id) -> TypeDefaults:
    return TypeDefaults(optional_int(team_id), optional_int(category_id))


@router.get("/request-types", response_class=HTMLResponse)
def list_request_types(
    request: Request,
    chosen: Optional[str] = Query(None, alias="type"),
    new: Optional[str] = None,
    icon: Optional[str] = None,
    icon_error: Optional[str] = None,
    user: User = Depends(require_request_templates),
    session: Session = Depends(get_session),
):
    types = all_request_types(session)
    custom_icons = all_icons(session)
    type_id = _query_id(chosen)
    selected = next((t for t in types if t.id == type_id), None)  # a value that means nothing shows the list
    sub_templates = all_templates_by_type(session)
    all_sub = [t for group in sub_templates.values() for t in group]
    question_labels = {q.id: q.label for group in all_questions_by_type(session).values() for q in group}
    return templates.TemplateResponse(
        request,
        "admin_request_types.html",
        {
            "types": types,
            "selected": selected,
            "creating": _wants_new(new) and selected is None,
            "groups": all_groups(session),
            "default_pass": get_setting(session, APPROVAL_DEFAULT_PASS_PERCENT),
            "default_due_days": get_setting(session, DUE_DAYS_BEFORE_REQUIRED_BY),
            "default_queue_days": get_setting(session, REQUIRED_BY_LEAD_DAYS),
            "default_first_response": get_setting(session, SR_FIRST_RESPONSE_MINUTES),
            "default_fulfilment_days": get_setting(session, SR_FULFILMENT_DAYS),
            "max_name_length": MAX_REQUEST_NAME_LENGTH,
            "max_description_length": MAX_REQUEST_DESCRIPTION_LENGTH,
            "icons": ICONS,
            "custom_icons": custom_icons,
            "icon_choice": _icon_choice(icon, selected, custom_icons),
            "max_icon_kb": MAX_ICON_BYTES // 1024,
            "max_icon_name_length": MAX_ICON_NAME_LENGTH,
            "icon_error": ICON_ERRORS.get(icon_error or ""),
            "icon_use": Counter(t.icon for t in types),
            "icon_labels": {**{k: label for k, (label, _m) in ICONS.items()}, **{custom_icon_name(i.id): i.name for i in custom_icons}},
            "mailbox_action_labels": MAILBOX_ACTION_LABELS,
            "teams": session.exec(select(Team).order_by(Team.name)).all(),
            "category_options": selectable(session),
            "stale_categories": _stale_default_categories(session, types),
            "self_triages": {t.id for t in types if self_triage_defaults(session, t) is not None},
            "questions": all_questions_by_type(session),
            "answered_questions": answered_question_ids(session),
            "question_kinds": QUESTION_KINDS,
            "sub_templates": sub_templates,
            "condition_text": {t.id: format_conditions(session, t.condition_groups, question_labels) for t in all_sub},
            "agents": session.exec(select(User).where(User.role.in_(ASSIGNEE_ROLES), User.is_active, User.is_break_glass.is_(False)).order_by(User.display_name)).all(),
            "user": user,
        },
    )


def _icon_choice(posted: Optional[str], selected: Optional[RequestType], custom_icons: list[RequestIcon]) -> str:
    """The icon the picker marks: the one just uploaded (?icon=custom:<id>, not saved until the type is), else the type's own."""
    wanted = (posted or "").strip()
    if wanted in ICONS or custom_icon_id(wanted) in {i.id for i in custom_icons}:
        return wanted
    return (selected.icon or "") if selected is not None else ""


def _back_to_editor(type_id: Optional[str], extra: str = "") -> RedirectResponse:
    where = f"type={_query_id(type_id)}" if _query_id(type_id) else "new=1"
    return RedirectResponse(f"/admin/request-types?{where}{extra}", status_code=303)


@router.post("/request-icons")
def upload_request_icon(
    file: UploadFile = File(...),
    name: str = Form("", max_length=200),
    back_type: Optional[str] = Form(None, max_length=20),
    admin: User = Depends(require_request_templates),
    session: Session = Depends(get_session),
):
    """Upload an SVG icon (#436). Cleaned by app/icon_upload.py; the editor is shown again with the new icon marked."""
    data = file.file.read(MAX_ICON_BYTES + 1)  # never reads more than the limit plus one byte
    try:
        icon = add_icon(session, admin, name, file.filename, data)
    except IconError as error:
        session.rollback()
        return _back_to_editor(back_type, "&icon_error=" + error.code)
    session.commit()
    return _back_to_editor(back_type, "&icon=" + custom_icon_name(icon.id))


@router.post("/request-icons/{icon_id}/delete")
def delete_request_icon(
    icon_id: int,
    back_type: Optional[str] = Form(None, max_length=20),
    admin: User = Depends(require_request_templates),
    session: Session = Depends(get_session),
):
    icon = session.get(RequestIcon, icon_id)
    if icon is None:
        raise HTTPException(status_code=404, detail="Icon not found")
    try:
        delete_icon(session, admin, icon)
    except IconError as error:
        session.rollback()
        return _back_to_editor(back_type, "&icon_error=" + error.code)
    session.commit()
    return _back_to_editor(back_type)


def _posted_pass_percent(raw: Optional[str], approval_group_id: Optional[str], any_one_approver: Optional[str], kept: int) -> int:
    """The editor hides Percent to pass while no approval group is chosen and while Any one approver is ticked (#324): a blank
    value then keeps `kept`. Otherwise it is required; a value that is not a whole number from 1 to 100 is a 422, as before."""
    text = (raw or "").strip()
    if not text and (optional_int(approval_group_id) is None or any_one_approver == "on"):
        return kept
    if not text.isascii() or not text.isdigit() or not 1 <= int(text) <= 100:
        raise HTTPException(status_code=422, detail="The pass percentage must be a whole number from 1 to 100")
    return int(text)


@router.post("/request-types")
def add_request_type(
    name: str = Form(..., max_length=500),
    description: str = Form("", max_length=5000),
    approval_group_id: Optional[str] = Form(None),
    pass_percent: Optional[str] = Form(None),
    is_active: Optional[str] = Form(None),
    offers_required_by: Optional[str] = Form(None),
    due_days_before: Optional[str] = Form(None),
    queue_lead_days: Optional[str] = Form(None),
    first_response_minutes: Optional[str] = Form(None),
    fulfilment_days: Optional[str] = Form(None),
    default_team_id: Optional[str] = Form(None),
    default_category_id: Optional[str] = Form(None),
    subrequests_need_own_approval: Optional[str] = Form(None),
    approvers_may_self_approve: Optional[str] = Form(None),
    is_featured: Optional[str] = Form(None),
    icon: Optional[str] = Form(None, max_length=40),
    mailbox_action: Optional[str] = Form(None, max_length=40),
    any_one_approver: Optional[str] = Form(None),
    admin: User = Depends(require_request_templates),
    session: Session = Depends(get_session),
):
    if (mailbox_action or "").strip() and admin.role != UserRole.SUPER_ADMIN:
        raise HTTPException(status_code=403, detail="Only a super admin can make a request type change a mailbox")
    try:
        request_type = create_request_type(
            session, name, description, optional_int(approval_group_id),
            _posted_pass_percent(pass_percent, approval_group_id, any_one_approver, get_int_setting(session, APPROVAL_DEFAULT_PASS_PERCENT) or 51), is_active == "on",
            offers_required_by == "on", optional_int(due_days_before), optional_int(queue_lead_days),
            defaults=_defaults_from_form(default_team_id, default_category_id),
            subrequests_need_own_approval=subrequests_need_own_approval == "on",
            approvers_may_self_approve=approvers_may_self_approve == "on",
            is_featured=is_featured == "on", icon=icon, mailbox_action=mailbox_action,
            any_one_approver=any_one_approver == "on",
            first_response_minutes=optional_int(first_response_minutes), fulfilment_days=optional_int(fulfilment_days),
        )
    except RequestTypeError as error:
        session.rollback()
        raise HTTPException(status_code=400, detail=str(error))
    log_action(session, admin.email, "request_type", request_type.id, "created", request_type.name)
    session.commit()
    return RedirectResponse(f"/admin/request-types?type={request_type.id}", status_code=303)


@router.post("/request-types/{type_id}")
def edit_request_type(
    type_id: int,
    name: str = Form(..., max_length=500),
    description: str = Form("", max_length=5000),
    approval_group_id: Optional[str] = Form(None),
    pass_percent: Optional[str] = Form(None),
    is_active: Optional[str] = Form(None),
    offers_required_by: Optional[str] = Form(None),
    due_days_before: Optional[str] = Form(None),
    queue_lead_days: Optional[str] = Form(None),
    first_response_minutes: Optional[str] = Form(None),
    fulfilment_days: Optional[str] = Form(None),
    default_team_id: Optional[str] = Form(None),
    default_category_id: Optional[str] = Form(None),
    subrequests_need_own_approval: Optional[str] = Form(None),
    approvers_may_self_approve: Optional[str] = Form(None),
    is_featured: Optional[str] = Form(None),
    icon: Optional[str] = Form(None, max_length=40),
    mailbox_action: Optional[str] = Form(None, max_length=40),
    any_one_approver: Optional[str] = Form(None),
    admin: User = Depends(require_request_templates),
    session: Session = Depends(get_session),
):
    request_type = session.get(RequestType, type_id)
    if request_type is None:
        raise HTTPException(status_code=404, detail="Request type not found")
    if ((mailbox_action or "").strip() or None) != request_type.mailbox_action and admin.role != UserRole.SUPER_ADMIN:
        raise HTTPException(status_code=403, detail="Only a super admin can change what a request type does to a mailbox")
    if request_type.mailbox_action and admin.role != UserRole.SUPER_ADMIN and (
        optional_int(approval_group_id) != request_type.approval_group_id or (any_one_approver == "on") != request_type.any_one_approver
    ):
        raise HTTPException(status_code=403, detail="Only a super admin can change who approves requests for someone else's mailbox")
    before = _type_snapshot(session, request_type)
    was_active = request_type.is_active
    try:
        update_request_type(
            session, request_type, name, description, optional_int(approval_group_id),
            _posted_pass_percent(pass_percent, approval_group_id, any_one_approver, request_type.pass_percent), is_active == "on", offers_required_by == "on",
            optional_int(due_days_before), optional_int(queue_lead_days),
            defaults=_defaults_from_form(default_team_id, default_category_id),
            subrequests_need_own_approval=subrequests_need_own_approval == "on",
            approvers_may_self_approve=approvers_may_self_approve == "on",
            is_featured=is_featured == "on", icon=icon, set_icon=True, mailbox_action=mailbox_action, set_mailbox_action=True,
            any_one_approver=any_one_approver == "on",
            first_response_minutes=optional_int(first_response_minutes), fulfilment_days=optional_int(fulfilment_days), set_targets=True,
        )
    except RequestTypeError as error:
        session.rollback()
        raise HTTPException(status_code=400, detail=str(error))
    session.flush()
    start_waiting_rounds(session, admin.email)  # a request waiting for approvers may have a group with someone to ask now (#161)
    after = _type_snapshot(session, request_type)
    if before != after:
        changes = []
        if before[0] != after[0]:
            changes.append(f"name {before[0]!r} -> {after[0]!r}")
        if before[1] != after[1]:
            changes.append("description changed")
        if before[2] != after[2]:
            changes.append(f"approval group {before[2]} -> {after[2]}")
        if before[3] != after[3]:
            changes.append(f"pass {before[3]}% -> {after[3]}%")
        if before[4] != after[4]:
            changes.append(f"Required by date offered {before[4]} -> {after[4]}")
        if before[5] != after[5]:
            changes.append(f"Due days before Required by {before[5]} -> {after[5]}")
        if before[6] != after[6]:
            changes.append(f"queue lead days {before[6]} -> {after[6]}")
        if before[7] != after[7]:
            changes.append(f"defaults {before[7]} -> {after[7]}")
        if before[8] != after[8]:
            changes.append(f"sub-requests of this type need their own approval {before[8]} -> {after[8]}")
        if before[9] != after[9]:
            changes.append(f"approvers may approve their own requests {before[9]} -> {after[9]}")
        if before[10] != after[10]:
            changes.append(f"featured on the portal {before[10]} -> {after[10]}")
        if before[11] != after[11]:
            changes.append(f"icon {before[11] or '(default)'} -> {after[11] or '(default)'}")
        if before[12] != after[12]:
            changes.append(f"mailbox action {before[12] or '(none)'} -> {after[12] or '(none)'}")
        if before[13] != after[13]:
            changes.append(f"any one approver is enough {before[13]} -> {after[13]}")
        if before[14] != after[14]:
            changes.append(f"first response target {before[14] or '(setting)'} -> {after[14] or '(setting)'}")
        if before[15] != after[15]:
            changes.append(f"fulfilment days {before[15] or '(setting)'} -> {after[15] or '(setting)'}")
        log_action(session, admin.email, "request_type", request_type.id, "edited", "; ".join(changes))
    if request_type.is_active != was_active:
        log_action(
            session, admin.email, "request_type", request_type.id,
            "activated" if request_type.is_active else "deactivated", request_type.name,
        )
    session.commit()
    return RedirectResponse(f"/admin/request-types?type={type_id}", status_code=303)


def _get_question(session: Session, question_id: int) -> RequestTypeQuestion:
    question = session.get(RequestTypeQuestion, question_id)
    if question is None:
        raise HTTPException(status_code=404, detail="Question not found")
    return question


def _template_args(
    subject_pattern, team_id, category_id, sub_request_type_id, assignee, due_days_before,
    conditions, is_active,
) -> dict:
    """The form fields of a sub-request template as save_sub_template takes them. The assignee box holds an agent's id,
    "parent" (the parent's assignee) or nothing."""
    parent = (assignee or "").strip() == "parent"
    return dict(
        subject_pattern=subject_pattern, team_id=optional_int(team_id), category_id=optional_int(category_id),
        sub_request_type_id=optional_int(sub_request_type_id),
        assignee_id=None if parent else optional_int(assignee),
        assign_to_parent_assignee=parent, due_days_before=optional_int(due_days_before),
        conditions_text=conditions, is_active=is_active == "on",
    )


@router.post("/request-types/{type_id}/subrequest-templates")
def add_subrequest_template(
    type_id: int,
    subject_pattern: str = Form("", max_length=1000),
    team_id: Optional[str] = Form(None),
    category_id: Optional[str] = Form(None),
    sub_request_type_id: Optional[str] = Form(None),
    assignee: Optional[str] = Form(None, max_length=20),
    due_days_before: Optional[str] = Form(None),
    conditions: str = Form("", max_length=5000),
    admin: User = Depends(require_request_templates),
    session: Session = Depends(get_session),
):
    request_type = session.get(RequestType, type_id)
    if request_type is None:
        raise HTTPException(status_code=404, detail="Request type not found")
    try:
        template = save_sub_template(session, request_type, None, **_template_args(
            subject_pattern, team_id, category_id, sub_request_type_id, assignee, due_days_before,
            conditions, "on",
        ))
    except SubTemplateError as error:
        session.rollback()
        raise HTTPException(status_code=400, detail=str(error))
    log_action(session, admin.email, "request_type", request_type.id, "subrequest_template_added", describe_template(session, template))
    session.commit()
    return RedirectResponse(f"/admin/request-types?type={type_id}", status_code=303)


def _get_template(session: Session, template_id: int) -> RequestSubTemplate:
    template = session.get(RequestSubTemplate, template_id)
    if template is None:
        raise HTTPException(status_code=404, detail="Template not found")
    return template


@router.post("/request-types/subrequest-templates/{template_id}")
def edit_subrequest_template(
    template_id: int,
    subject_pattern: str = Form("", max_length=1000),
    team_id: Optional[str] = Form(None),
    category_id: Optional[str] = Form(None),
    sub_request_type_id: Optional[str] = Form(None),
    assignee: Optional[str] = Form(None, max_length=20),
    due_days_before: Optional[str] = Form(None),
    conditions: str = Form("", max_length=5000),
    is_active: Optional[str] = Form(None),
    admin: User = Depends(require_request_templates),
    session: Session = Depends(get_session),
):
    template = _get_template(session, template_id)
    request_type = session.get(RequestType, template.request_type_id)
    before = describe_template(session, template)
    try:
        save_sub_template(session, request_type, template, **_template_args(
            subject_pattern, team_id, category_id, sub_request_type_id, assignee, due_days_before,
            conditions, is_active,
        ))
    except SubTemplateError as error:
        session.rollback()
        raise HTTPException(status_code=400, detail=str(error))
    log_action(
        session, admin.email, "request_type", request_type.id, "subrequest_template_edited",
        f"{before} -> {describe_template(session, template)}, available {template.is_active}",
    )
    session.commit()
    return RedirectResponse(f"/admin/request-types?type={template.request_type_id}", status_code=303)


@router.post("/request-types/subrequest-templates/{template_id}/move")
def move_subrequest_template(
    template_id: int,
    direction: str = Form(..., max_length=10),
    admin: User = Depends(require_request_templates),
    session: Session = Depends(get_session),
):
    template = _get_template(session, template_id)
    if direction not in ("up", "down"):
        raise HTTPException(status_code=400, detail="Choose up or down")
    if move_template(session, template, direction == "up"):
        log_action(session, admin.email, "request_type", template.request_type_id, "subrequest_template_moved", f"{template.subject_pattern} {direction}")
    session.commit()
    return RedirectResponse(f"/admin/request-types?type={template.request_type_id}", status_code=303)


@router.post("/request-types/subrequest-templates/{template_id}/delete")
def delete_subrequest_template(
    template_id: int,
    admin: User = Depends(require_request_templates),
    session: Session = Depends(get_session),
):
    template = _get_template(session, template_id)
    detail, type_id = describe_template(session, template), template.request_type_id
    delete_sub_template(session, template)
    log_action(session, admin.email, "request_type", type_id, "subrequest_template_deleted", detail)
    session.commit()
    return RedirectResponse(f"/admin/request-types?type={type_id}", status_code=303)


@router.post("/request-types/{type_id}/questions")
def add_type_question(
    type_id: int,
    label: str = Form("", max_length=1000),
    kind: str = Form(..., max_length=20),
    options: str = Form("", max_length=5000),
    is_required: Optional[str] = Form(None),
    admin: User = Depends(require_request_templates),
    session: Session = Depends(get_session),
):
    request_type = session.get(RequestType, type_id)
    if request_type is None:
        raise HTTPException(status_code=404, detail="Request type not found")
    try:
        question = add_question(session, request_type, label, kind, options, is_required == "on")
    except QuestionError as error:
        session.rollback()
        raise HTTPException(status_code=400, detail=str(error))
    log_action(
        session, admin.email, "request_type", request_type.id, "question_added",
        f"{question.label} ({QUESTION_KINDS[question.kind]}{', required' if question.is_required else ''})",
    )
    session.commit()
    return RedirectResponse(f"/admin/request-types?type={type_id}", status_code=303)


@router.post("/request-types/questions/{question_id}")
def edit_type_question(
    question_id: int,
    label: str = Form("", max_length=1000),
    options: str = Form("", max_length=5000),
    is_required: Optional[str] = Form(None),
    is_active: Optional[str] = Form(None),
    admin: User = Depends(require_request_templates),
    session: Session = Depends(get_session),
):
    question = _get_question(session, question_id)
    before = (question.label, list(question.options), question.is_required, question.is_active)
    try:
        update_question(session, question, label, options, is_required == "on", is_active == "on")
    except QuestionError as error:
        session.rollback()
        raise HTTPException(status_code=400, detail=str(error))
    if before != (question.label, list(question.options), question.is_required, question.is_active):
        log_action(
            session, admin.email, "request_type", question.request_type_id, "question_edited",
            f"{before[0]!r} -> {question.label!r}, required {question.is_required}, available {question.is_active}",
        )
    session.commit()
    return RedirectResponse(f"/admin/request-types?type={question.request_type_id}", status_code=303)


@router.post("/request-types/questions/{question_id}/move")
def move_type_question(
    question_id: int,
    direction: str = Form(..., max_length=10),
    admin: User = Depends(require_request_templates),
    session: Session = Depends(get_session),
):
    question = _get_question(session, question_id)
    if direction not in ("up", "down"):
        raise HTTPException(status_code=400, detail="Choose up or down")
    if move_question(session, question, direction == "up"):
        log_action(session, admin.email, "request_type", question.request_type_id, "question_moved", f"{question.label} {direction}")
    session.commit()
    return RedirectResponse(f"/admin/request-types?type={question.request_type_id}", status_code=303)


@router.post("/request-types/questions/{question_id}/delete")
def delete_type_question(
    question_id: int,
    admin: User = Depends(require_request_templates),
    session: Session = Depends(get_session),
):
    question = _get_question(session, question_id)
    label, type_id = question.label, question.request_type_id
    try:
        delete_question(session, question)
    except QuestionError as error:
        session.rollback()
        raise HTTPException(status_code=400, detail=str(error))
    log_action(session, admin.email, "request_type", type_id, "question_deleted", label)
    session.commit()
    return RedirectResponse(f"/admin/request-types?type={type_id}", status_code=303)


# ---- Category review ("Other" tickets, after resolution) ------------------------


def _review_queue(session: Session) -> list[Ticket]:
    return list(
        session.exec(
            select(Ticket)
            .where(*CATEGORY_REVIEW_CONDITIONS)
            .order_by(Ticket.resolved_at.desc(), Ticket.id.desc())
        ).all()
    )


@router.get("/category-review", response_class=HTMLResponse)
def category_review(
    request: Request,
    user: User = Depends(require_super_admin),
    session: Session = Depends(get_session),
):
    teams = session.exec(select(Team).order_by(Team.name)).all()
    options = [(c, label) for c, label in selectable(session) if not c.is_other]
    return templates.TemplateResponse(
        request,
        "admin_category_review.html",
        {
            "tickets": _review_queue(session),
            "category_options": options,
            "main_categories": [c for c, _ in options if c.parent_id is None],
            "teams": teams,
            "user": user,
        },
    )


@router.post("/category-review/{number}")
def review_category(
    number: int,
    category_id: Optional[str] = Form(None),
    new_category_name: Optional[str] = Form(None, max_length=200),
    new_category_parent_id: Optional[str] = Form(None),
    new_category_team_id: Optional[str] = Form(None),
    admin: User = Depends(require_super_admin),
    session: Session = Depends(get_session),
):
    """Gives a resolved 'Other' ticket a real category: an existing one or a new
    one. The ticket's team is not changed (it is already done); only the category,
    so the next ticket like it has a home and reports are accurate."""
    ticket = get_by_number(session, number)
    if ticket is None or not ticket.needs_category_review or ticket.status not in FINISHED_STATUSES:
        raise HTTPException(status_code=404, detail="That ticket is not waiting for a category review")

    try:
        if new_category_name and new_category_name.strip():
            category = create_category(
                session, new_category_name, optional_int(new_category_parent_id), optional_int(new_category_team_id)
            )
            log_action(session, admin.email, "category", category.id, "created", path_of(session, category))
        else:
            chosen = optional_int(category_id)
            category = session.get(Category, chosen) if chosen is not None else None
            if category is None or category.is_other or not is_selectable(session, category):
                raise HTTPException(status_code=400, detail="Choose a category, or create a new one")
    except CategoryError as error:
        session.rollback()
        raise HTTPException(status_code=400, detail=str(error))

    previous = session.get(Category, ticket.category_id) if ticket.category_id else None
    ticket.category_id = category.id
    ticket.needs_category_review = False
    session.add(ticket)
    record_event(
        session, ticket, EVENT_CATEGORY_REVIEWED, admin.email,
        from_value=path_of(session, previous) if previous else None, to_value=path_of(session, category),
    )
    log_action(session, admin.email, "ticket", ticket.id, "category_reviewed", path_of(session, category))
    session.commit()
    return RedirectResponse("/admin/category-review", status_code=303)


# ---- Settings -------------------------------------------------------------------


def _clean_setting_value(session: Session, definition, value: str, submitted: dict[str, str] | None = None) -> str:
    """One setting's value as it will be stored; raises ValueError with the message to show when it is not allowed.
    `submitted` holds the other values posted in the same save, so two settings that depend on each other
    (business hours start and end) are checked together."""
    key = definition.key
    value = value.strip()
    if definition.kind == "emails" and value:
        try:
            addresses = sorted({normalise_email(part) for part in re.split(r"[,;\s]+", value) if part})
        except InvalidEmail:
            raise ValueError("Enter email addresses separated by commas or spaces, or leave it blank")
        value = ", ".join(addresses)
        if len(value) > 2000:
            raise ValueError("That is too long (2000 characters at most)")
    if definition.kind == "domains" and value:
        if len(value) > 1000:
            raise ValueError("That is too long (1000 characters at most)")
        parts = sorted({part.lower() for part in re.split(r"[,;\s]+", value) if part})
        if not all(re.fullmatch(r"[a-z0-9]([a-z0-9-]*[a-z0-9])?(\.[a-z0-9]([a-z0-9-]*[a-z0-9])?)+", part) for part in parts):
            raise ValueError("Enter domains such as example.com separated by commas or spaces, or leave it blank")
        value = ", ".join(parts)
        if len(value) > 1000:
            raise ValueError("That is too long (1000 characters at most)")
    if len(value) > (500 if definition.kind in ("regex", "reaction_map") else 200) and definition.kind not in ("dates", "emails", "domains"):
        raise ValueError("That is too long (500 characters at most)" if definition.kind in ("regex", "reaction_map") else "That is too long (200 characters at most)")
    if definition.kind == "reaction_map":
        try:
            # Stored as written, tidied: lower case names, one comma and space between pairs. A blank value would mean every
            # reaction is neutral, which is allowed.
            value = ", ".join(f"{name}={sentiment}" for name, sentiment in parse_mapping(value).items())
        except ValueError as error:
            raise ValueError(str(error))
    if definition.kind == "email" and value:
        try:
            value = normalise_email(value)
        except InvalidEmail:
            raise ValueError("Enter one email address, or leave it blank")
    if definition.kind == "dates" and value:
        try:
            value = ", ".join(d.isoformat() for d in sorted(set(parse_dates(value))))
        except ValueError:
            raise ValueError("Enter dates like 2026-12-25, separated by commas or spaces")
    if definition.kind == "region" and value not in BANK_HOLIDAY_REGIONS:
        raise ValueError("Choose england-and-wales, scotland or northern-ireland")
    if definition.kind == "team" and value:
        if not (value.isascii() and value.isdigit()) or session.get(Team, int(value)) is None:
            raise ValueError("That team does not exist")

    if definition.kind == "minutes" and value:
        # Up to a year; a blank value means the target is not tracked.
        if not (value.isascii() and value.isdigit()) or not 1 <= int(value) <= 525600:
            raise ValueError("Enter a whole number of minutes, 1 to 525600, or leave it blank")
    if definition.kind == "days" and value:
        if not (value.isascii() and value.isdigit()) or not 1 <= int(value) <= 3650:
            raise ValueError("Enter a whole number of days, 1 to 3650, or leave it blank")
    if definition.kind == "count":
        if not (value.isascii() and value.isdigit()) or not 1 <= int(value) <= 1000:
            raise ValueError("Enter a whole number from 1 to 1000")
        if key == TEAMS_REPLY_EMAIL_FALLBACK_MINUTES and int(value) > MAX_TEAMS_REPLY_FALLBACK_MINUTES:
            raise ValueError(f"Enter a whole number from 1 to {MAX_TEAMS_REPLY_FALLBACK_MINUTES}")
    if key in (NOTIFICATION_KEEP_DISMISSED_DAYS, NOTIFICATION_DELETE_AFTER_DAYS):
        # Deleting for good: the age limit is at least a week and never shorter than the dismissed window, so the pair cannot
        # be saved in the order the purge would read as "delete everything".
        if key == NOTIFICATION_DELETE_AFTER_DAYS and int(value) < MIN_NOTIFICATION_DELETE_DAYS:
            raise ValueError(f"Enter at least {MIN_NOTIFICATION_DELETE_DAYS} days")
        other_key = NOTIFICATION_DELETE_AFTER_DAYS if key == NOTIFICATION_KEEP_DISMISSED_DAYS else NOTIFICATION_KEEP_DISMISSED_DAYS
        other_raw = (submitted or {}).get(other_key)
        if other_raw is None:
            other_raw = get_setting(session, other_key)
        other = other_raw.strip()
        if other.isascii() and other.isdigit():
            keep, delete = (int(value), int(other)) if key == NOTIFICATION_KEEP_DISMISSED_DAYS else (int(other), int(value))
            if keep > delete:
                raise ValueError("Dismissed notifications cannot be kept longer than notifications are kept at all")
    if definition.kind == "off_minutes":
        if not (value.isascii() and value.isdigit()) or not 0 <= int(value) <= 525600:
            raise ValueError("Enter a whole number of minutes, 0 to 525600 (0 is off)")
    if definition.kind == "off_days":
        if not (value.isascii() and value.isdigit()) or not 0 <= int(value) <= 3650:
            raise ValueError("Enter a whole number of days, 0 to 3650 (0 is never)")
    if definition.kind == "regex" and value:  # blank means the default pattern
        try:
            compile_subject_pattern(value)
        except ValueError as error:
            raise ValueError(str(error))
    if definition.kind == "hour":
        if not (value.isascii() and value.isdigit()) or not 0 <= int(value) <= 23:
            raise ValueError("Enter a whole number from 0 to 23")
    if definition.kind == "clock":
        if parse_clock(value) is None:
            raise ValueError("Enter a time of day like 09:00 or 17:30")
        value = f"{parse_clock(value):%H:%M}"
        other_key = {MSP_BUSINESS_START: MSP_BUSINESS_END, MSP_BUSINESS_END: MSP_BUSINESS_START}.get(key)
        other_raw = (submitted or {}).get(other_key) if other_key else None
        if other_key and other_raw is None:
            other_raw = get_setting(session, other_key)
        other = parse_clock(other_raw) if other_raw is not None else None
        if other is not None and ((key == MSP_BUSINESS_START and value >= f"{other:%H:%M}") or (key == MSP_BUSINESS_END and value <= f"{other:%H:%M}")):
            raise ValueError("Business hours must end after they start")
    if definition.kind == "time_zone" and value and valid_zone(value) is None:
        raise ValueError("Enter an IANA time zone name such as Europe/London")
    if definition.kind == "flag" and value not in ("on", "off"):
        raise ValueError("Choose on or off")
    if definition.kind == "words" and value:
        words = list(dict.fromkeys(" ".join(part.split()).lower() for part in value.split(",") if part.strip()))
        value = ", ".join(words)
    if definition.kind == "ticket_type" and value not in ("incident", "service_request", "problem"):
        raise ValueError("Choose incident, service_request or problem")
    if definition.kind == "level" and value not in ("low", "medium", "high"):
        raise ValueError("Choose low, medium or high")
    if definition.kind == "note" and not value:
        raise ValueError("Write the note: it cannot be blank")
    if definition.kind == "vote_percent":
        if not (value.isascii() and value.isdigit()) or not 1 <= int(value) <= 100:
            raise ValueError("Enter a whole number from 1 to 100")
    if definition.kind == "percent":
        if not (value.isascii() and value.isdigit()) or not 1 <= int(value) <= 99:
            raise ValueError("Enter a whole number from 1 to 99")
    return value


def _apply_setting(session: Session, admin: User, key: str, value: str, how: str = "") -> bool:
    """Store a cleaned value and audit it; False (and nothing written) when it is the value already held. Does not commit."""
    previous = get_setting(session, key)
    if previous == value:
        return False
    set_setting(session, key, value)
    log_action(session, admin.email, "setting", 0, "changed", f"{key}: {previous!r} -> {value!r}{how}")
    if key == BANK_HOLIDAY_REGION:  # fetch the new region at the next tick, not at the next slot
        job = session.get(ScheduledJob, "bank-holidays")
        if job is not None:
            job.next_run_at = datetime.now(timezone.utc)
            session.add(job)
    return True


def _differs_from_default(definition, stored: str) -> bool:
    if definition.kind == "flag":  # anything but "off" reads as on
        return (stored.strip().lower() != "off") != (definition.default.strip().lower() != "off")
    return stored != definition.default


def _default_shown(definition) -> str:
    if definition.kind == "flag":
        return "Off" if definition.default.strip().lower() == "off" else "On"
    if definition.default == "":
        return "None" if definition.kind == "team" else "blank"
    return definition.default


def _group_of(key: str | None) -> tuple[str, str, str]:
    for group in GROUPS:
        if group[0] == key:
            return group
    return GROUPS[0]


def _stored_values(session: Session) -> dict[str, str]:
    """Every setting's current value in one query (a key with no row holds its default)."""
    held = {row.key: row.value for row in session.exec(select(Setting)).all()}
    return {key: held.get(key, definition.default) for key, definition in REGISTRY.items()}


def _settings_rows(session: Session, definitions, values=None, errors=None) -> list[dict]:
    rows = []
    stored_values = _stored_values(session)
    for definition in definitions:
        stored = stored_values[definition.key]
        rows.append({
            "definition": definition,
            "original": stored,
            "value": (values or {}).get(definition.key, stored),
            "changed": _differs_from_default(definition, stored),
            "default": _default_shown(definition),
            "error": (errors or {}).get(definition.key),
        })
    return rows


SETTINGS_RESULTS = "settings-results"  # the wrapper the Settings search swaps (_settings_results.html)


def _settings_page(request, session, user, group_key, q="", values=None, errors=None, saved=None, status_code=200):
    group = _group_of(group_key)
    query = q.strip()[:100]
    found = []
    rows = []
    if query:
        found = _settings_rows(session, search_definitions(query))
        for row in found:
            row["group"] = _group_of(row["definition"].group)
    else:
        rows = _settings_rows(session, group_definitions(group[0]), values, errors)
    return templates.TemplateResponse(
        request,
        "_settings_results.html" if wants_results_only(request, SETTINGS_RESULTS) else "admin_settings.html",
        {
            "results_id": SETTINGS_RESULTS, "oob": wants_results_only(request, SETTINGS_RESULTS),
            "groups": GROUPS,
            "group": group,
            "lede": GROUP_LEDES.get(group[0], ""),
            "rows": rows,
            "q": query,
            "found": found,
            "teams": session.exec(select(Team).order_by(Team.name)).all(),
            "saved": saved,
            "has_resettable": any(r["definition"].has_default for r in rows),
            "user": user,
        },
        status_code=status_code,
    )


@router.get("/settings", response_class=HTMLResponse)
def view_settings(
    request: Request,
    group: str = "",
    q: str = "",
    saved: str = "",
    user: User = Depends(require_super_admin),
    session: Session = Depends(get_session),
):
    count = int(saved) if saved.isascii() and saved.isdigit() and len(saved) < 5 else None  # a bad value shows no banner
    return _settings_page(request, session, user, group, q, saved=count)


@router.post("/settings")
def save_setting(
    key: str = Form(...),
    value: str = Form("", max_length=2000),
    admin: User = Depends(require_super_admin),
    session: Session = Depends(get_session),
):
    definition = REGISTRY.get(key)
    if definition is None:
        raise HTTPException(status_code=404, detail="Unknown setting")
    try:
        value = _clean_setting_value(session, definition, value)
    except ValueError as error:
        raise HTTPException(status_code=400, detail=str(error))
    _apply_setting(session, admin, key, value)
    session.commit()
    return RedirectResponse(f"/admin/settings?group={definition.group}", status_code=303)


@router.post("/settings/group")
async def save_settings_group(
    request: Request,
    admin: User = Depends(require_super_admin),
    session: Session = Depends(get_session),
):
    """Save one group's settings together: the fields are named v_<key>, and only that group's keys are read. If any
    value is refused nothing is saved and the page comes back with the message under each field and what was typed."""
    form = await request.form()
    group_key = form.get("group")
    if group_key not in GROUP_KEYS:
        raise HTTPException(status_code=404, detail="Unknown group")
    submitted = {}
    for definition in group_definitions(group_key):
        raw = form.get(f"v_{definition.key}")
        if isinstance(raw, str):
            if len(raw) > 2000:
                raise HTTPException(status_code=400, detail="That is too long")
            # `o_<key>` is the value the form was drawn with: a field left as it was is not saved (so a stale form
            # cannot undo another admin's change) and is not checked again.
            if form.get(f"o_{definition.key}") != raw:
                submitted[definition.key] = raw
    cleaned, errors = {}, {}
    for key, raw in submitted.items():
        try:
            cleaned[key] = _clean_setting_value(session, REGISTRY[key], raw, submitted)
        except ValueError as error:
            errors[key] = str(error)
    if errors:
        return _settings_page(request, session, admin, group_key, values=submitted, errors=errors, status_code=400)
    changed = sum(_apply_setting(session, admin, key, value) for key, value in cleaned.items())
    session.commit()
    return RedirectResponse(f"/admin/settings?group={group_key}&saved={changed}", status_code=303)


def _reset_plan(session: Session, group_key: str):
    """The group's settings a reset would change, and those with no default, which it leaves alone."""
    to_reset, left = [], []
    stored_values = _stored_values(session)
    for definition in group_definitions(group_key):
        stored = stored_values[definition.key]
        if not _differs_from_default(definition, stored):
            continue
        if definition.has_default:
            to_reset.append((definition, stored))
        else:
            left.append(definition)
    return to_reset, left


@router.get("/settings/reset", response_class=HTMLResponse)
def confirm_reset_settings(
    request: Request,
    group: str,
    user: User = Depends(require_super_admin),
    session: Session = Depends(get_session),
):
    """The confirm step: what would change, before anything is posted."""
    if group not in GROUP_KEYS:
        raise HTTPException(status_code=404, detail="Unknown group")
    to_reset, left = _reset_plan(session, group)
    return templates.TemplateResponse(
        request,
        "admin_settings_reset.html",
        {"group": _group_of(group), "to_reset": to_reset, "left": left, "user": user},
    )


@router.post("/settings/reset")
def reset_settings_group(
    group: str = Form(...),
    confirm: str = Form(""),
    admin: User = Depends(require_super_admin),
    session: Session = Depends(get_session),
):
    """Put each setting of the group back to its default, one audit entry per change. Settings with no default are
    left as they are. Without the confirmation the person goes back to the confirm step and nothing changes."""
    if group not in GROUP_KEYS:
        raise HTTPException(status_code=404, detail="Unknown group")
    if confirm != "yes":
        return RedirectResponse(f"/admin/settings/reset?group={group}", status_code=303)
    to_reset, _left = _reset_plan(session, group)
    for definition, _stored in to_reset:
        _apply_setting(session, admin, definition.key, definition.default, " (reset to default)")
    session.commit()
    return RedirectResponse(f"/admin/settings?group={group}&saved={len(to_reset)}", status_code=303)


# ---- Activity log ---------------------------------------------------------------

ACTIVITY_EVENT_TYPES = [
    LOGIN_SUCCESS,
    LOGIN_FAILED,
    ACCOUNT_LOCKED,
    LOGOUT,
    SSO_FAILED,
    ACCESS_DENIED,
    REQUEST,
]


def _parse_day(value: Optional[str]) -> Optional[datetime]:
    if not value:
        return None
    try:
        return datetime.strptime(value, "%Y-%m-%d").replace(tzinfo=timezone.utc)
    except ValueError:
        raise HTTPException(status_code=400, detail="Dates look like 2026-10-31")


ACTIVITY_RESULTS = "activity-results"  # the id of the wrapper the live filters swap
ACTIVITY_SORTS = {"when": ("When", "desc")}  # the sortable columns: key -> (label, the direction a first click gives)


@router.get("/activity-log", response_class=HTMLResponse)
def view_activity_log(
    request: Request,
    event_type: Optional[str] = None,
    actor: Optional[str] = None,
    problems: bool = False,
    date_from: Optional[str] = None,
    date_to: Optional[str] = None,
    sort: Optional[str] = None,
    dir: Optional[str] = None,
    page: int = 1,
    user: User = Depends(require_super_admin),
    session: Session = Depends(get_session),
):
    """Sign-ins, failed sign-ins, lockouts, refused access and every state-changing
    request, newest first (the When header flips it). 'Problems only' shows failures, lockouts, refusals and
    any request that came back as an error."""
    sort, direction = checked_sort(sort, dir, ACTIVITY_SORTS, "when")
    newest_first = direction != "asc"
    query = select(ActivityLog).order_by(*((ActivityLog.created_at.desc(), ActivityLog.id.desc()) if newest_first else (ActivityLog.created_at.asc(), ActivityLog.id.asc())))
    if event_type:
        query = query.where(ActivityLog.event_type == event_type)
    if actor and actor.strip():
        # Part of an address is enough; wildcards the person typed are matched literally.
        needle = actor.strip().lower().replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
        query = query.where(ActivityLog.actor_email.like(f"%{needle}%", escape="\\"))
    if problems:
        query = query.where(or_(ActivityLog.event_type.in_(PROBLEM_EVENTS), ActivityLog.status_code >= 400))
    start, end = _parse_day(date_from), _parse_day(date_to)
    if start is not None and end is not None and end < start:
        raise HTTPException(status_code=400, detail="'To' date is before the 'From' date")
    if start is not None:
        query = query.where(ActivityLog.created_at >= start)
    if end is not None:
        query = query.where(ActivityLog.created_at < end + timedelta(days=1))

    rows_page = paginate(session, query, page, request.query_params)
    results_only = wants_results_only(request, ACTIVITY_RESULTS)
    return templates.TemplateResponse(
        request,
        "_activity_log_results.html" if results_only else "admin_activity_log.html",
        {
            **list_context(request, "/admin/activity-log", ACTIVITY_RESULTS, ACTIVITY_SORTS, sort, direction),
            "page": rows_page,
            "event_types": ACTIVITY_EVENT_TYPES,
            "event_type": event_type,
            "actor": actor or "",
            "problems": problems,
            "date_from": date_from or "",
            "date_to": date_to or "",
            "user": user,
        },
    )


# ---- Outbound mail --------------------------------------------------------------

OUTBOUND_RESULTS = "outbound-results"  # the wrapper the Outbound mail filter and paging swap (_outbound_mail_results.html)


@router.get("/outbound-mail", response_class=HTMLResponse)
def view_outbound_mail(
    request: Request,
    waiting: bool = False,
    page: int = 1,
    user: User = Depends(require_super_admin),
    session: Session = Depends(get_session),
):
    """Emails queued from the shared mailbox, newest first: what was sent (or in dev mode, would
    have been), to whom, and why a failed one failed. Approval emails show the text with the answer
    link left out. 'Waiting only' shows those not sent yet."""
    query = select(OutboundEmail).order_by(OutboundEmail.id.desc())
    if waiting:
        query = query.where(OutboundEmail.sent_at.is_(None))
    rows_page = paginate(session, query, page, request.query_params)
    tickets = {
        t.id: t
        for t in session.exec(select(Ticket).where(Ticket.id.in_({r.ticket_id for r in rows_page.items}))).all()
    } if rows_page.items else {}
    return templates.TemplateResponse(
        request,
        "_outbound_mail_results.html" if wants_results_only(request, OUTBOUND_RESULTS) else "admin_outbound_mail.html",
        {
            "results_id": OUTBOUND_RESULTS, "oob": wants_results_only(request, OUTBOUND_RESULTS), "list_path": "/admin/outbound-mail",
            "page": rows_page, "tickets": tickets, "waiting": waiting, "mode": settings.mail_sending,
            "max_attempts": MAX_ATTEMPTS, "user": user,
        },
    )


# ---- Mail intake ----------------------------------------------------------------------------------

@router.get("/mail-intake", response_class=HTMLResponse)
def view_mail_intake(
    request: Request,
    user: User = Depends(require_super_admin),
    session: Session = Depends(get_session),
):
    """Is mail reaching us? The Graph subscription (when it expires, when it was last renewed, the last
    error), the catch-up sync, and how many received notifications still wait to be processed. Tokens
    and the clientState are never shown."""
    now = datetime.now(timezone.utc)
    subscription = session.exec(
        select(GraphSubscription).where(GraphSubscription.resource == subscription_resource())
    ).first()
    sync = session.exec(select(MailSyncState).where(MailSyncState.folder == mail_folder())).first()
    reactions_sync = session.exec(select(MailSyncState).where(MailSyncState.folder == sent_folder())).first()
    waiting = session.exec(
        select(func.count()).select_from(GraphNotification).where(
            GraphNotification.processed_at.is_(None), GraphNotification.lifecycle_event.is_(None)
        )
    ).one()
    oldest = session.exec(
        select(func.min(GraphNotification.received_at)).where(
            GraphNotification.processed_at.is_(None), GraphNotification.lifecycle_event.is_(None)
        )
    ).one()
    flood_since = now - timedelta(hours=24)
    flood_day = session.exec(
        select(func.count()).select_from(InboundMail).where(
            InboundMail.outcome == IGNORED_FLOOD, InboundMail.created_at >= flood_since
        )
    ).one()
    flood_total = session.exec(
        select(func.count()).select_from(InboundMail).where(InboundMail.outcome == IGNORED_FLOOD)
    ).one()
    flood_recent = session.exec(
        select(InboundMail).where(InboundMail.outcome == IGNORED_FLOOD).order_by(InboundMail.created_at.desc()).limit(10)
    ).all()
    # Two different times: when the newest mail reached the mailbox, and when the intake last recorded one
    # (after an outage the catch-up records old mail, so the two can be far apart).
    last_arrived = session.exec(select(func.max(InboundMail.received_at))).one()
    last_processed = session.exec(select(func.max(InboundMail.created_at))).one()
    problems = health_problems(session, now)
    return templates.TemplateResponse(
        request,
        "admin_mail_intake.html",
        {
            "subscription": subscription, "sync": sync, "waiting": waiting, "oldest": oldest, "now": now,
            "flood_day": flood_day, "flood_total": flood_total, "flood_recent": flood_recent,
            "warnings": [p.text for p in problems],
            "last_arrived": last_arrived, "last_processed": last_processed,
            "subscription_problem": any(p.kind == SUBSCRIPTION_PROBLEM for p in problems),
            "catch_up_problem": any(p.kind == CATCH_UP_PROBLEM for p in problems),
            "reactions_sync": reactions_sync,
            "user": user,
        },
    )


def _every_text(seconds: int) -> str:
    """How often a job is due, for the jobs page: "5 minutes", "1 hour", "1 day"."""
    for size, unit in ((86400, "day"), (3600, "hour"), (60, "minute")):
        if seconds >= size and seconds % size == 0:
            count = seconds // size
            return f"{count} {unit}{'' if count == 1 else 's'}"
    return f"{seconds} second{'' if seconds == 1 else 's'}"


# ---- Recurring jobs -------------------------------------------------------------------------------

@router.get("/scheduled-jobs", response_class=HTMLResponse)
def view_scheduled_jobs(
    request: Request,
    done: str = "",
    job: str = "",
    user: User = Depends(require_super_admin),
    session: Session = Depends(get_session),
):
    """The recurring jobs driven by the scheduled_job table: when each is next due, when it last worked,
    and why it last failed, under one status line. `done` is a Run now result key (never text) for `job`."""
    now = datetime.now(timezone.utc)
    rows = session.exec(select(ScheduledJob).order_by(ScheduledJob.name)).all()
    late, registered = timing(session, JOB_LATE_MINUTES), {job_def.name for job_def in SCHEDULED_JOBS}
    # What the row shows of the stored error: a short summary, and whether the job has worked since (muted) or not (red).
    errors = {
        row.name: {
            "summary": summarise_error(row.last_error),
            "since_worked": bool(row.last_success_at and row.last_error_at and row.last_success_at > row.last_error_at),
        }
        for row in rows if row.last_error
    }
    return templates.TemplateResponse(
        request,
        "admin_scheduled_jobs.html",
        {
            "rows": rows, "status": status_line(rows, now, late, registered),
            "overdue": set(job_health(rows, now, late, registered).overdue), "registered": registered,
            "intervals": {job_def.name: _every_text(job_def.seconds(session)) for job_def in SCHEDULED_JOBS}, "now": now, "user": user,
            "descriptions": {job_def.name: job_def.description for job_def in SCHEDULED_JOBS}, "errors": errors,
            "result": run_now_sentence(done, job, registered), "last_runs": latest_run_sentences(session),
            "some_failed": latest_problem_jobs(session),
        },
    )


JOB_RUNS_RESULTS = "job-runs-results"  # the wrapper the Job runs filters and paging swap (_job_runs_results.html)


@router.get("/job-runs", response_class=HTMLResponse)
def view_job_runs(
    request: Request,
    job: Optional[str] = None,
    outcome: Optional[str] = None,
    run_now_only: bool = False,
    date_from: Optional[str] = None,
    date_to: Optional[str] = None,
    page: int = 1,
    user: User = Depends(require_super_admin),
    session: Session = Depends(get_session),
):
    """Logs > Job runs (#341): every recorded run of a scheduled job, newest first, with what it did in plain words (a fixed
    sentence per job and count key, app/job_runs.py). Filters: job, outcome, Run now only and a date range."""
    query = select(ScheduledJobRun).order_by(ScheduledJobRun.started_at.desc(), ScheduledJobRun.id.desc())
    if job:
        query = query.where(ScheduledJobRun.job_name == job)
    if outcome in OUTCOME_LABELS:
        query = query.where(ScheduledJobRun.outcome == outcome)
    if run_now_only:
        query = query.where(ScheduledJobRun.requested_by.is_not(None))
    start, end = _parse_day(date_from), _parse_day(date_to)
    if start is not None and end is not None and end < start:
        message = "'To' date is before the 'From' date"
        if not wants_results_only(request, JOB_RUNS_RESULTS):
            raise HTTPException(status_code=400, detail=message)
        # A live filter: htmx does not swap a 4xx on its own; base.html's htmx:beforeSwap handler does when the answer carries HX-Retarget,
        # so the message goes into the results that way (a test pins it).
        return templates.TemplateResponse(
            request, "_job_runs_results.html", {"date_error": message, "filtered": True, "oob": True, "list_path": "/admin/job-runs"},
            status_code=400, headers={"HX-Retarget": "#" + JOB_RUNS_RESULTS, "HX-Reswap": "innerHTML"},
        )
    if start is not None:
        query = query.where(ScheduledJobRun.started_at >= start)
    if end is not None:
        query = query.where(ScheduledJobRun.started_at < end + timedelta(days=1))
    runs_page = paginate(session, query, page, request.query_params)
    jobs = sorted({job_def.name for job_def in SCHEDULED_JOBS} | set(session.exec(select(ScheduledJobRun.job_name).distinct()).all()))
    ticket_ids = {i for run in runs_page.items for i in run.ticket_ids}
    tickets = {
        ticket.id: ticket for ticket in session.exec(select(Ticket).where(Ticket.id.in_(ticket_ids))).all()
    } if ticket_ids else {}
    people = {
        email: name for email, name in session.exec(
            select(User.email, User.display_name).where(User.email.in_({r.requested_by for r in runs_page.items if r.requested_by}))
        ).all()
    } if any(r.requested_by for r in runs_page.items) else {}
    rows = [
        {
            "run": run,
            "what": describe(run.job_name, run.summary_counts) if run.outcome in ("did_work", "nothing_to_do") else "",
            "tickets": [tickets[i] for i in run.ticket_ids if i in tickets],
            "error": summarise_error(run.error),
            "triggered": requested_label(session, run, people),
            "label": (chip := run_label_and_tone(run))[0], "tone": chip[1],
        }
        for run in runs_page.items
    ]
    return templates.TemplateResponse(
        request,
        "_job_runs_results.html" if wants_results_only(request, JOB_RUNS_RESULTS) else "admin_job_runs.html",
        {
            "results_id": JOB_RUNS_RESULTS, "oob": wants_results_only(request, JOB_RUNS_RESULTS), "list_path": "/admin/job-runs",
            "page": runs_page, "rows": rows, "jobs": jobs, "outcomes": OUTCOME_LABELS, "job": job or "", "outcome": outcome or "",
            "run_now_only": run_now_only, "date_from": date_from or "", "date_to": date_to or "", "user": user,
            "filtered": bool(job or outcome in OUTCOME_LABELS or run_now_only or date_from or date_to),
        },
    )


def _registered_job(name: str):
    """The registered job called `name`; a retired job (a row with no registration) or an unknown name is a 404."""
    job = next((job for job in SCHEDULED_JOBS if job.name == name), None)
    if job is None:
        raise HTTPException(status_code=404, detail="Job not found")
    return job


@router.get("/scheduled-jobs/{name}/run", response_class=HTMLResponse)
def run_job_now_page(
    name: str, request: Request, user: User = Depends(require_super_admin), session: Session = Depends(get_session),
):
    """The Run now confirm step: what the job does in plain words, a warning when it can email people or hand tickets to
    the MSP, and the button. Says why instead when the job is running or already due."""
    job = _registered_job(name)
    row = session.get(ScheduledJob, name)
    return templates.TemplateResponse(
        request,
        "admin_scheduled_job_run.html",
        {
            "job": job, "every": _every_text(job.seconds(session)), "warnings": [WARNINGS[w] for w in job.warns],
            "within": within_a_tick(), "refusal": run_now_refusal(row, datetime.now(timezone.utc)), "user": user,
        },
    )


@router.post("/scheduled-jobs/{name}/run")
def run_job_now(name: str, user: User = Depends(require_super_admin), session: Session = Depends(get_session)):
    """Run now: sets the job's next_run_at to now (app/scheduled_jobs.py `run_now`). The worker runs it on its next tick;
    the web app never runs job code."""
    job = _registered_job(name)
    result = run_now(session, job, user.email)
    key = run_now_key(session.get(ScheduledJob, job.name), result.requested, datetime.now(timezone.utc))
    session.commit()
    return RedirectResponse("/admin/scheduled-jobs?" + urlencode({"done": key, "job": job.name}), status_code=303)


def _count(text: str) -> int:
    """A display count from the URL: a non-negative integer, else 0 (a mangled link still shows the page)."""
    return int(text) if text.isascii() and text.isdigit() and len(text) < 9 else 0


@router.get("/outage", response_class=HTMLResponse)
def outage_page(
    request: Request, done: str = "", sessions: str = "", passwords: str = "",
    user: User = Depends(require_super_admin), session: Session = Depends(get_session),
):
    """Outage mode (#164, app/outage.py): the state, who may switch it on, and which agents have no emergency password yet.
    `done` is a result key (never text); the two counts only go with `off`."""
    agents = session.exec(
        select(User).where(User.role.in_([UserRole.AGENT, UserRole.SUPER_ADMIN]), User.is_active, User.is_break_glass.is_(False)).order_by(User.email)
    ).all()
    return templates.TemplateResponse(
        request,
        "admin_outage.html",
        {
            "user": user, "message": outage_sentence(done, _count(sessions), _count(passwords)), "status": outage.status(session),
            "without": [a for a in agents if not a.emergency_password_hash], "with_count": sum(1 for a in agents if a.emergency_password_hash),
        },
    )


@router.post("/outage/on")
def outage_on(user: User = Depends(require_super_admin), session: Session = Depends(get_session)):
    try:
        outage.turn_on(session, user)
    except outage.OutageError as refusal:
        session.rollback()
        return RedirectResponse("/admin/outage?" + urlencode({"done": outage_refusal_key(refusal)}), status_code=303)
    session.commit()
    return RedirectResponse("/admin/outage?" + urlencode({"done": "on"}), status_code=303)


@router.post("/outage/off")
def outage_off(user: User = Depends(require_super_admin), session: Session = Depends(get_session)):
    try:
        result = outage.turn_off(session, user)
    except outage.OutageError as refusal:
        session.rollback()
        return RedirectResponse("/admin/outage?" + urlencode({"done": outage_refusal_key(refusal)}), status_code=303)
    session.commit()
    counts = {"done": "off", "sessions": result.sessions_ended, "passwords": result.passwords_invalidated}
    return RedirectResponse("/admin/outage?" + urlencode(counts), status_code=303)
