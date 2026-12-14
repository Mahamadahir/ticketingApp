"""The one place the Jinja2 environment is built, so every router renders the same way."""

import logging
import re
from datetime import timezone
from urllib.parse import parse_qs
from zoneinfo import ZoneInfo

from fastapi import Request
from jinja2 import pass_context
from markupsafe import Markup, escape
from sqlalchemy.orm import object_session
from sqlmodel import Session

from app.attachments import opens_in_browser
from app.mail_display import body_html, mail_html
from app.status_display import status_label, status_tone
from fastapi.templating import Jinja2Templates

from app.icon_upload import custom_markups
from app.request_icons import custom_icon_id, icon_markup
from app.static_url import static_url

from app.backdating import FORMAT as MOMENT_FORMAT
from app.database import engine
from app.forms import MAX_MESSAGE_LENGTH
from app.models import UserRole
from app.navigation import Shell, build_shell
from app.theme import LABELS as THEME_LABELS, next_theme, return_target, theme_for
from app import outage
from app.permissions import ASSIGNABLE_ROLES
from app.presence import agent_label
from app.visibility import has_permission, may_delete_tickets
from app.time_zones import default_zone, format_date, format_moment, valid_zone, zone_for_user


def is_boosted(request: Request) -> bool:
    """An hx-boost link or form: htmx swaps the response into the whole <body>, so it needs the full page."""
    return request.headers.get("HX-Boosted") == "true"


def is_htmx(request: Request) -> bool:
    """An htmx request that wants a fragment (a form or card swapping <main>, #flash or a box). A boosted request or a history
    restore is sent by htmx too, but swaps the whole <body>: it is a plain page request here, so every route that answers an
    htmx form with a fragment (or a plain form with a redirect) treats it like the plain one. See wants_full_page."""
    return request.headers.get("HX-Request") == "true" and not wants_full_page(request)


def wants_full_page(request: Request) -> bool:
    """True for a request that swaps the whole <body>: an hx-boost link or form, or a history restore after Back. Such a request
    is htmx, but it needs what a plain request gets (the full page, the full error page), never a fragment for <main> or #flash."""
    return is_boosted(request) or "HX-History-Restore-Request" in request.headers


def _htmx_partial(request: Request) -> dict:
    """An htmx form swaps the response into <main>, so a full page rendered for it must come
    back as its content block only. base.html reads this and leaves out the header and scripts.
    Every full page an htmx request gets today targets <main>; htmx sends no HX-Target for it
    because <main> has no id, so the header alone is the rule."""
    # A history restore (Back after a pushed address) asks for the whole page and swaps it into <body>.
    return {"htmx_partial": is_htmx(request)}


templates = Jinja2Templates(directory="app/templates", context_processors=[_htmx_partial])
templates.env.globals["max_message_length"] = MAX_MESSAGE_LENGTH
templates.env.globals["static_url"] = static_url  # the versioned address of our own stylesheet (base.html)
templates.env.globals["agent_label"] = agent_label  # a name, plus "(out of office)" when they are
templates.env.globals["may_delete_tickets"] = may_delete_tickets  # the queue shows Delete permanently only to super admins (#395)


def _can(user, key: str) -> bool:
    """{{ can(user, "manage_request_templates") }}: for navigation only; routes use require_permission."""
    if user.role == UserRole.SUPER_ADMIN:
        return True
    if user.role not in ASSIGNABLE_ROLES:
        return False  # no query for someone who can never hold a permission
    session = object_session(user)
    if session is None:  # detached (an error page): look it up on its own connection
        with Session(engine) as own:
            return has_permission(own, user, key)
    return has_permission(session, user, key)


templates.env.globals["can"] = _can


@pass_context
def _outage(context):
    """{% set outage = outage_status() %}: when outage mode is on, who switched it on and since when, else None. Read
    once per request (cached on it). Used only by _outage_banner.html, which base.html and the sign-in page include."""
    request = context.get("request")
    state = getattr(request, "state", None)
    if state is not None and hasattr(state, "outage_status"):
        return state.outage_status
    user = context.get("user") or getattr(state, "user", None)
    session = object_session(user) if user is not None else None
    if session is not None:
        found = outage.status(session)
    else:  # no one signed in (the sign-in page), or detached (an error page)
        with Session(engine) as own:
            found = outage.status(own)
    if state is not None:
        state.outage_status = found
    return found


templates.env.globals["outage_status"] = _outage


@pass_context
def _icon_markup(context, name):
    """{{ icon_markup(name) }}: the SVG elements of a request type icon, built-in or uploaded (#436), for _icons.html (imported
    `with context`). The uploaded icons are read once per request (cached on it); a built-in icon needs no query."""
    if custom_icon_id(name) is None:
        return Markup(icon_markup(name))
    request = context.get("request")
    state = getattr(request, "state", None)
    found = getattr(state, "custom_icon_markups", None) if state is not None else None
    if found is None:
        user = context.get("user") or getattr(state, "user", None)
        session = object_session(user) if user is not None else None
        if session is not None:
            found = custom_markups(session)
        else:
            with Session(engine) as own:
                found = custom_markups(own)
        if state is not None:
            state.custom_icon_markups = found
    return Markup(icon_markup(name, found))  # trusted: built-in markup, or cleaned by app/icon_upload.py before it was stored


templates.env.globals["icon_markup"] = _icon_markup


@pass_context
def _viewer_zone(context) -> str:
    """The viewer's time zone. For a signed-in person `get_current_user` has already worked it out with the
    request's own database session (request.state.viewer_zone), so rendering opens no second connection.
    Only a page with no signed-in user (or a render outside a request) falls back to reading it here."""
    request = context.get("request")
    state = getattr(request, "state", None)
    cached = getattr(state, "viewer_zone", None)
    if cached:
        return cached
    user = context.get("user") or getattr(state, "user", None)
    zone = valid_zone(user.time_zone) if user is not None else None
    if zone is None:
        with Session(engine) as session:
            zone = zone_for_user(session, user) if user is not None else default_zone(session)
    return zone


@pass_context
def _local_time(context, moment, seconds: bool = False) -> str:
    """{{ moment|local_time }}: the moment in the viewer's time zone, with the zone shown."""
    return format_moment(moment, _viewer_zone(context), seconds=seconds) if moment is not None else ""


@pass_context
def _local_date(context, moment) -> str:
    """{{ moment|local_date }}: only the date, in the viewer's time zone."""
    return format_date(moment, _viewer_zone(context)) if moment is not None else ""


@pass_context
def _local_input(context, moment) -> str:
    """{{ moment|local_input }}: the value of a datetime-local box, in the viewer's time zone."""
    if moment is None:
        return ""
    zone = ZoneInfo(_viewer_zone(context))
    return (moment if moment.tzinfo else moment.replace(tzinfo=timezone.utc)).astimezone(zone).strftime(MOMENT_FORMAT)


def _initials(sender: str) -> str:
    """{{ message.sender|initials }}: up to two letters for a message's avatar, from a name or an address."""
    sender = (sender or "").strip()
    name = sender.split("<")[0].strip().strip('"')
    if "," in name:  # "Smith, John"
        last, _, first = name.partition(",")
        name = f"{first.strip()} {last.strip()}"
    if not name:  # "<j.smith@example.com>": the address is all there is
        name = sender.strip("<>")
    name = name.split("@")[0]
    words = [w for w in name.replace(".", " ").replace("_", " ").replace("-", " ").split() if w[:1].isalnum()]
    letters = (words[0][0] + words[-1][0]) if len(words) > 1 else (words[0][:2] if words else "?")
    return letters.upper()


def _file_size(size: int) -> str:
    """"209 bytes", "2.9 KB": the one wording of a file's size (the attach control's script writes the same)."""
    return f"{size} bytes" if size < 1024 else f"{size / 1024:.1f} KB"


def _break_points(value) -> Markup:
    """Escape a long technical value (a resource path, an id, an address) and offer a line break after each of / - . @ _ so
    it wraps at those, not in the middle of a word. Use with the `mono-wrap` class."""
    return Markup(re.sub(r"([/\-.@_])", r"\1<wbr>", str(escape(value))))


templates.env.filters["break_points"] = _break_points
templates.env.filters["mail_html"] = mail_html
templates.env.globals["email_body"] = body_html
templates.env.filters["initials"] = _initials
templates.env.filters["file_size"] = _file_size
templates.env.globals["opens_in_browser"] = opens_in_browser
templates.env.filters["status_label"] = status_label
templates.env.filters["status_tone"] = status_tone
templates.env.filters["local_time"] = _local_time
templates.env.filters["local_input"] = _local_input
templates.env.filters["local_date"] = _local_date
templates.env.globals["viewer_zone"] = _viewer_zone


def _viewer(context):
    """The signed-in person a page is drawn for: the page's own `user`, else the one the request already loaded."""
    state = getattr(context.get("request"), "state", None)
    return context.get("user") or getattr(state, "user", None)


@pass_context
def _shell(context) -> Shell:
    """{% set shell = app_shell() %}: the navigation around a page (app/navigation.py). Only a full page asks for it,
    never an htmx partial. A failure here must not turn a page (or an error page) into a second error, so it falls back to
    the bare frame."""
    request = context.get("request")
    user = _viewer(context)
    if user is None or request is None:
        return Shell(kind="bare")
    query = parse_qs(request.url.query)
    try:
        session = object_session(user)
        if session is not None:
            return build_shell(session, user, request.url.path, query)
        with Session(engine) as own:  # detached (an error page): its own connection
            return build_shell(own, user, request.url.path, query)
    except Exception:
        logging.getLogger(__name__).exception("Could not build the navigation")
        return Shell(kind="bare")


@pass_context
def _theme(context) -> str:
    """{{ app_theme() }}: system, light or dark, written as a class on <html> so there is no flash on load."""
    return theme_for(_viewer(context))


templates.env.globals["app_shell"] = _shell
templates.env.globals["app_theme"] = _theme
templates.env.globals["next_theme"] = next_theme
templates.env.globals["theme_labels"] = THEME_LABELS
templates.env.globals["return_here"] = lambda request: return_target(request.url.path, request.url.query) if request else ""


@pass_context
def _app_viewer(context):
    """{{ app_viewer() }}: the signed-in person for the frame, even on a page that does not pass `user` itself."""
    return _viewer(context)


templates.env.globals["app_viewer"] = _app_viewer
