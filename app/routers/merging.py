"""Merging tickets (#381). The rules are in app/merging.py; these routes only read the form and draw the pages.

- GET /merge: "Check before merging". From the queue (the ticked numbers) or from a ticket's Merge into... card (`number` and `into`). It
  shows which ticket stays, what moves, what happens to the others and the email, and changes nothing. A change of survivor
  re-draws only the preview (htmx).
- POST /merge: Confirm. Re-checks every rule inside the lock; a refusal changes nothing and shows the same page with the reasons.
- GET /tickets/{number}/merge-into: the lookup under the number field of the Merge into... card (htmx partial)."""

from typing import Optional

from fastapi import APIRouter, Depends, Form, Query, Request
from fastapi.responses import HTMLResponse, RedirectResponse
from sqlmodel import Session

from app.auth import require_roles
from app.database import get_session
from app.merging import (
    MAX_TICKETS, MIN_TICKETS, MergeError, Plan, build_plan, into_itself, merge_tickets, not_found, refusal, sane_numbers, typed_target,
)
from app.models import User
from app.notifications import AGENT_ROLES
from app.settings_store import MERGE_EMAIL_ENABLED, get_flag
from app.templating import templates
from app.ticket_service import find_ticket, get_by_number
from app.visibility import access_context

router = APIRouter(tags=["merging"])


def _page(
    request: Request, session: Session, user: User, numbers: list[int], survivor: Optional[int], add_followers: bool,
    *, into_problem=None, errors: Optional[list[str]] = None, status_code: int = 200, strict: bool = False,
) -> HTMLResponse:
    plan: Plan = build_plan(session, user, access_context(session, user), numbers, survivor, strict=strict)
    context = {
        "plan": plan, "numbers": list(dict.fromkeys(numbers)), "add_followers": add_followers, "user": user,
        "into_problem": into_problem, "errors": errors or [], "max_tickets": MAX_TICKETS, "min_tickets": MIN_TICKETS,
        "email_on": get_flag(session, MERGE_EMAIL_ENABLED),
        "single": len(set(numbers)) == 1 and into_problem is None,
    }
    # A change of survivor on the page swaps only the preview.
    template = "_merge_preview.html" if request.headers.get("HX-Target") == "merge-preview" else "merge.html"
    return templates.TemplateResponse(request, template, context, status_code=status_code)


@router.get("/merge", response_class=HTMLResponse)
def check(
    request: Request,
    number: list[int] = Query(default=[]),
    survivor: Optional[int] = None,
    into: Optional[str] = Query(None, max_length=20),
    add_followers: Optional[str] = Query(None),
    followers_set: Optional[str] = Query(None),
    user: User = Depends(require_roles(*AGENT_ROLES)),
    session: Session = Depends(get_session),
):
    """The tickets ticked on the queue, or a ticket and the number typed in its Merge into... card (`into`, which is then the ticket
    to keep). Changes nothing."""
    numbers = sane_numbers(list(dict.fromkeys(number)))[: MAX_TICKETS + 1]
    survivor = survivor if survivor is not None and sane_numbers([survivor]) else None
    into_problem = None
    if into is not None and into.strip():
        target = find_ticket(session, into)
        if target is None:
            from app.ticket_service import parse_ticket_number

            typed = parse_ticket_number(into)
            into_problem = not_found(typed) if typed is not None else not_found(0)
            if typed is None:
                into_problem.reason = f'"{into.strip()}" is not a ticket number. Enter the number of the ticket you want to keep.'
        else:
            survivor = target.number
            hidden = typed_target(session, user, access_context(session, user), target)
            if hidden is not None:
                into_problem = hidden
                survivor = None
            elif target.number in numbers:
                into_problem = into_itself(target)
            else:
                numbers.append(target.number)
    # The tick is on until the form that holds it has been shown once (`followers_set`): unticked, the browser sends nothing.
    return _page(
        request, session, user, numbers, survivor, bool(add_followers) if followers_set else True, into_problem=into_problem,
        strict=into is not None and bool(into.strip()),
    )


@router.post("/merge", response_class=HTMLResponse)
def confirm(
    request: Request,
    number: list[int] = Form(default=[]),
    survivor: int = Form(...),
    add_followers: Optional[str] = Form(None),
    user: User = Depends(require_roles(*AGENT_ROLES)),
    session: Session = Depends(get_session),
):
    """Merges the other tickets into `survivor`. Nothing moves when any ticket is refused (a rule that changed since the page was
    drawn): the page is shown again with the reasons. On success it goes to the kept ticket, which says what happened."""
    sources = [n for n in sane_numbers(list(dict.fromkeys(number))) if n != survivor]
    if not sane_numbers([survivor]):
        return RedirectResponse("/tickets", status_code=303)
    try:
        result = merge_tickets(
            session, user, access_context(session, user), survivor, sources, add_requesters=bool(add_followers),
        )
    except MergeError as error:
        session.rollback()
        return _page(
            request, session, user, [survivor, *sources], survivor, bool(add_followers), errors=str(error).split("\n"), status_code=409,
        )
    session.commit()
    kept = result.survivor.number
    destination = (
        f"/tickets/{kept}?merged={','.join(str(t.number) for t in result.merged)}&mailed={result.emailed}&followed={result.followers}"
    )
    return RedirectResponse(destination, status_code=303)


@router.get("/tickets/{number}/merge-into", response_class=HTMLResponse)
def lookup(
    number: int,
    request: Request,
    into: str = Query("", max_length=20),
    user: User = Depends(require_roles(*AGENT_ROLES)),
    session: Session = Depends(get_session),
):
    """Under the number field of the Merge into... card: the ticket that was typed, or why it cannot be the one to keep. The same
    rules as the merge page and the Confirm (app/merging.refusal), so the answer cannot differ."""
    ticket = get_by_number(session, number)
    if ticket is None or not into.strip():
        return HTMLResponse("")
    levels = access_context(session, user)
    target = find_ticket(session, into)
    problem = None
    if target is None:
        problem = not_found(0)
        problem.reason = f'There is no ticket "{into.strip()}" that you can open. Check the number.'
    elif typed_target(session, user, levels, target) is not None:
        problem = typed_target(session, user, levels, target)
    elif target.id == ticket.id:
        problem = into_itself(target)
    else:
        problem = refusal(session, user, levels, target, keep=True)
    return templates.TemplateResponse(request, "_merge_lookup.html", {"target": target if problem is None else None, "problem": problem})
