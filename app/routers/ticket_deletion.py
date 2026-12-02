"""Deleting tickets permanently (#395). The rules are in app/ticket_deletion.py; these routes only read the form and draw the pages.

- GET /delete-tickets: "Check before deleting", from the queue's ticks. Lists what goes and what is left out; changes nothing.
- POST /delete-tickets: Confirm. The number of tickets must be typed; anything else changes nothing and shows the page again.

Super admins only, decided by `visibility.may_delete_tickets`: an agent gets 403 on both."""

from fastapi import APIRouter, Depends, Form, HTTPException, Query, Request
from fastapi.responses import HTMLResponse
from sqlalchemy.exc import IntegrityError
from sqlmodel import Session

from app import anonymisation
from app.auth import get_current_user
from app.database import get_session
from app.models import User
from app.storage import Storage, get_storage
from app.templating import templates
from app.ticket_deletion import MAX_TICKETS, DeletionError, build_plan, delete_tickets, sane_numbers
from app.visibility import may_delete_tickets

router = APIRouter(tags=["ticket-deletion"])


def require_deleter(user: User = Depends(get_current_user)) -> User:
    if not may_delete_tickets(user):
        raise HTTPException(status_code=403, detail="Not permitted")
    return user


def _check_page(request: Request, session: Session, user: User, numbers: list[int], *, error: str = "", status_code: int = 200) -> HTMLResponse:
    plan = build_plan(session, numbers)
    return templates.TemplateResponse(
        request, "delete_tickets.html",
        {"plan": plan, "numbers": numbers, "user": user, "error": error, "result": None, "max_tickets": MAX_TICKETS},
        status_code=status_code,
    )


@router.get("/delete-tickets", response_class=HTMLResponse)
def check(
    request: Request,
    number: list[int] = Query(default=[]),
    user: User = Depends(require_deleter),
    session: Session = Depends(get_session),
):
    numbers = sane_numbers(number)
    return _check_page(request, session, user, numbers)


@router.post("/delete-tickets", response_class=HTMLResponse)
def confirm(
    request: Request,
    number: list[int] = Form(default=[]),
    confirm_count: str = Form("", max_length=20),
    user: User = Depends(require_deleter),
    session: Session = Depends(get_session),
    storage: Storage = Depends(get_storage),
):
    """Deletes the tickets, when the typed number is how many are going. A rule that changed since the page was drawn leaves that
    ticket out (it is reported); the stored files are removed from storage only after the database change has committed."""
    numbers = sane_numbers(number)
    typed = confirm_count.strip()
    if not numbers or not typed.isascii() or not typed.isdigit() or int(typed) != len(numbers):
        plural = "" if len(numbers) == 1 else "s"
        return _check_page(
            request, session, user, numbers,
            error=f"Nothing was deleted. Type {len(numbers)} to confirm that you want to delete {len(numbers)} ticket{plural}.",
            status_code=409,
        )
    try:
        result = delete_tickets(session, user, numbers)
        session.commit()  # inside the try: a failure at commit time is the same refusal, nothing changed
    except DeletionError as error:
        session.rollback()
        return _check_page(request, session, user, numbers, error=str(error), status_code=409)
    except IntegrityError:
        # Something now points at a ticket that was to go (linked, split or merged in the meantime): nothing was changed.
        session.rollback()
        return _check_page(
            request, session, user, numbers, status_code=409,
            error="Nothing was deleted. A ticket changed while you were reading this page. Check the list again.",
        )
    except BaseException:
        session.rollback()
        raise
    # The database change is committed; only now are the stored files deleted. A failure stays queued for the `blob-cleanup` job.
    deleted_files, failed_files = anonymisation.purge_pending_blobs(session, storage, result.blob_keys)
    session.commit()
    return templates.TemplateResponse(
        request, "delete_tickets.html",
        {"plan": None, "numbers": [], "user": user, "error": "", "max_tickets": MAX_TICKETS,
         "result": result, "files_deleted": deleted_files, "files_failed": failed_files},
    )
