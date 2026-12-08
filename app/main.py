from contextlib import asynccontextmanager
from html import escape
from urllib.parse import parse_qs, urlencode

from fastapi import Depends, FastAPI, Request
from fastapi.exception_handlers import http_exception_handler, request_validation_exception_handler
from fastapi.exceptions import RequestValidationError
from fastapi.responses import HTMLResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from app.templating import is_htmx, templates, wants_full_page
from starlette.exceptions import HTTPException as StarletteHTTPException
from starlette.middleware.sessions import SessionMiddleware

from app.activity import ActivityMiddleware
from app.auth import NotAuthenticated, get_current_user
from app.visibility import NoTicketAccess
from app.config import settings, unsafe_setting_errors
from app.log_redaction import redact_approval_tokens
from app.static_url import STATIC_DIR, file_version
from app.sessions import COOKIE_MAX_AGE_SECONDS
from app.telemetry import quiet_http_client_logging, start_telemetry
from app.models import User, UserRole
from app.routers import action_links, admin, approvals, attachments, auth, bulk_resolve, data_protection, merging, ticket_deletion, dev_tools, feedback, health, legal, msp_mail, link_account, my_settings, notifications, people, portal, reports, teams_bot, tickets, webhooks


@asynccontextmanager
async def lifespan(app: FastAPI):
    errors = unsafe_setting_errors(settings)
    if errors:
        raise RuntimeError("Refusing to start: " + "; ".join(errors))
    yield


class AppStaticFiles(StaticFiles):
    """Static files with explicit caching. vendor/ scripts and fonts/ carry their version in the name and get a year,
    immutable. Our own stylesheets get the same when asked for with the current `?v=` hash (app/static_url.py); a
    stale or missing `?v=` gets no-cache (always revalidated), so a wrong address can never pin old content."""

    async def get_response(self, path, scope):
        response = await super().get_response(path, scope)
        if response.status_code not in (200, 304):  # a revalidation answer carries the header too
            return response
        name = path.replace("\\", "/")
        versioned = (name.startswith("vendor/") and name.endswith(".js")) or (name.startswith("fonts/") and name.endswith(".woff2"))
        if name.endswith(".css") and "/" not in name:
            asked = parse_qs(scope.get("query_string", b"").decode("latin-1")).get("v", [])
            versioned = asked == [file_version(STATIC_DIR / name)]
            if not versioned:
                response.headers["Cache-Control"] = "no-cache"
        if versioned:
            response.headers["Cache-Control"] = "public, max-age=31536000, immutable"
        return response


def _htmx_error(message: str, status_code: int) -> HTMLResponse:
    """A small message for a form that was submitted with htmx. htmx ignores 4xx
    responses unless told otherwise, so the response names its own target (the
    #flash area in base.html) and a script there lets it through. Without this a
    refused action (not triaged yet, bad address, no access) looks like a button
    that does nothing."""
    return HTMLResponse(
        f'<p class="error">{escape(message)}</p>',
        status_code=status_code,
        headers={"HX-Retarget": "#flash", "HX-Reswap": "innerHTML"},
    )


def _htmx_error_in_preview(message: str, status_code: int, target: str) -> HTMLResponse:
    """A card's Preview button asks for its preview into a box inside the card (#msp-preview, #close-preview ...). A refusal
    shows in that same box, so it is in the card and the form above it is untouched."""
    return HTMLResponse(f'<p class="error" role="alert">{escape(message)}</p>', status_code=status_code,
                        headers={"HX-Retarget": f"#{target}", "HX-Reswap": "innerHTML"})


_HEADINGS = {403: "No access", 404: "Not found", 422: "Check what you entered"}


def _boosted_error_page(request: Request, status_code: int, message: str):
    """A link or form followed with hx-boost swaps the response into the whole <body>, so a refusal must be a full page (the frame
    and the message), not the small fragment an htmx form gets. base.html lets htmx swap it although it is a 4xx."""
    heading = _HEADINGS.get(status_code, "That did not work")
    return templates.TemplateResponse(
        request, "error_page.html", {"user": getattr(request.state, "user", None), "heading": heading, "message": message}, status_code=status_code
    )


async def handle_http_exception(request: Request, exc: StarletteHTTPException):
    if wants_full_page(request) and 400 <= exc.status_code < 500:
        return _boosted_error_page(request, exc.status_code, str(exc.detail))
    if is_htmx(request) and 400 <= exc.status_code < 500:
        target = request.headers.get("hx-target", "")
        if target.endswith("-preview") and target.replace("-", "").isalpha():
            return _htmx_error_in_preview(str(exc.detail), exc.status_code, target)
        return _htmx_error(str(exc.detail), exc.status_code)
    return await http_exception_handler(request, exc)


async def handle_validation_error(request: Request, exc: RequestValidationError):
    if wants_full_page(request):
        return _boosted_error_page(request, 422, "Check what you entered: a field is missing, too long or not valid.")
    if is_htmx(request):
        return _htmx_error("Check what you entered: a field is missing, too long or not valid.", 422)
    return await request_validation_exception_handler(request, exc)


def handle_no_ticket_access(request: Request, exc: NoTicketAccess):
    if is_htmx(request):
        return _htmx_error("You don't have access to do that on this ticket.", 403)
    # The viewer is signed in (a route that raises this has already resolved
    # the user), so the page can show the normal navigation.
    return templates.TemplateResponse(request, "no_access.html", {"user": getattr(request.state, "user", None)}, status_code=403)


def handle_not_authenticated(request: Request, exc: NotAuthenticated):
    if exc.message:
        return RedirectResponse(url="/auth/login?" + urlencode({"error": exc.message}))
    return RedirectResponse(url="/auth/login")


def root(user: User = Depends(get_current_user)):
    if user.role == UserRole.END_USER:
        return RedirectResponse(url="/portal")
    return RedirectResponse(url="/tickets")


# Which routers each role serves. The public app is open to the internet, so it carries only what
# Microsoft and people off the VPN must reach (the Graph webhook, the emailed approval link, the Teams bot) and
# /health; nothing that needs a signed-in agent. "all" is every route in one process, for local
# development and tests (it is refused outside dev, see unsafe_setting_errors).
PUBLIC_ROUTERS = [health.router, webhooks.router, approvals.router, action_links.router, teams_bot.router, legal.router]
WEB_ROUTERS = [
    health.router, auth.router, tickets.router, tickets.reference_router, portal.router,
    notifications.router, my_settings.router, link_account.router, admin.router, dev_tools.router,
    attachments.router, feedback.router, bulk_resolve.router, merging.router, ticket_deletion.router, msp_mail.router, reports.router, data_protection.router, people.router,
]
ROLE_ROUTERS = {
    "web": WEB_ROUTERS,
    "public": PUBLIC_ROUTERS,
    "all": WEB_ROUTERS + [webhooks.router, approvals.router, action_links.router, teams_bot.router, legal.router],
    "worker": [health.router],  # the worker runs python -m app.worker and serves nothing
}


def build_app(role: str) -> FastAPI:
    app = FastAPI(title="IT Support Ticketing", lifespan=lifespan)
    app.add_exception_handler(StarletteHTTPException, handle_http_exception)
    app.add_exception_handler(RequestValidationError, handle_validation_error)
    app.add_exception_handler(NoTicketAccess, handle_no_ticket_access)
    app.add_exception_handler(NotAuthenticated, handle_not_authenticated)
    if role != "public":
        # Added first, so it runs inside the session middleware and can see who is signed in. Not on
        # the public app: anyone on the internet can POST to its routes, and each request would cost
        # a database write and a permanent row.
        app.add_middleware(ActivityMiddleware)
        # The public app has no sign-in, so no session cookie and no cookie key.
        app.add_middleware(
            SessionMiddleware,
            secret_key=settings.session_secret_key,
            https_only=not settings.is_dev,
            # The cookie only carries a random session token; the server-side row decides how long a
            # sign-in lasts (app/sessions.py), so the cookie must not run out first.
            max_age=COOKIE_MAX_AGE_SECONDS,
            same_site="lax",
        )
    app.mount("/static", AppStaticFiles(directory="app/static"), name="static")
    for router in ROLE_ROUTERS[role]:
        if router is dev_tools.router and not settings.is_dev:
            continue  # the dev helper exists only in dev, not merely refuses outside it
        app.include_router(router)
    if role in ("web", "all"):
        app.add_api_route("/", root, methods=["GET"])
    return app


redact_approval_tokens()
quiet_http_client_logging()
start_telemetry()
# An unknown role is not served as anything wider than public: the start-up check refuses it with a
# clear message, and until then it gets the smallest set of routes.
app = build_app(settings.app_role if settings.app_role in ROLE_ROUTERS else "public")
