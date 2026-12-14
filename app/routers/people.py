"""The shared people picker's search (#497): GET /people/search, for any page of the agent frame that needs to choose a person.

One endpoint for the three modes of the picker macro (`app/templates/_people_picker.html`, `app/static/people-picker.js`):
`directory` (Microsoft Entra ID through `people_directory.search`), `directory_or_address` (the same, plus "Use {address}" for a
valid address nobody in the results has) and `local` (people who already have an account in this app). Agents and super admins
only; the portal keeps its own `/portal/people`. The mailbox picker's two rules (never yourself, the `mailbox_target_blocklist`)
do not apply here. The answer is only a convenience: whatever a form posts is resolved again on the server.
"""

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from fastapi.responses import HTMLResponse
from sqlmodel import Session

from app import people_directory
from app.auth import require_roles
from app.database import get_session
from app.models import User, UserRole
from app.rate_limit import PEOPLE_SEARCH, rate_limited
from app.requester_change import typed_address
from app.templating import templates

router = APIRouter(prefix="/people", tags=["people"])

DIRECTORY, DIRECTORY_OR_ADDRESS, LOCAL = "directory", "directory_or_address", "local"
MODES = (DIRECTORY, DIRECTORY_OR_ADDRESS, LOCAL)


@router.get("/search", response_class=HTMLResponse, dependencies=[Depends(rate_limited(PEOPLE_SEARCH))])
def search_people(
    request: Request,
    mode: str = Query(DIRECTORY, max_length=30),
    q: str = Query("", max_length=100),
    user: User = Depends(require_roles(UserRole.SUPER_ADMIN, UserRole.AGENT)),
    session: Session = Depends(get_session),
):
    """Up to ten people matching `q` (at least two characters) as the buttons the picker script turns into a choice."""
    if mode not in MODES:
        raise HTTPException(status_code=400, detail="Unknown picker mode")
    error = ""
    found: list[people_directory.Person] = []
    try:
        if mode == LOCAL:
            found = people_directory.local_search(session, q)
        else:
            found = people_directory.search(session, user, q, exclude_self=False, use_blocklist=False)
    except people_directory.DirectoryError as problem:
        error = str(problem)
    typed = typed_address(q) if mode == DIRECTORY_OR_ADDRESS else None
    return templates.TemplateResponse(
        request, "_people_results.html",
        {
            "people": found, "error": error, "mode": mode, "too_short": len(q.strip()) < people_directory.MIN_QUERY_LENGTH,
            "use_address": typed if typed and all((p.mail or "").lower() != typed for p in found) else "",
        },
    )
