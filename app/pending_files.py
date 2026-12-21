"""Files the Teams bot received on the public app, stored by the worker (#551).

The public app has no storage role (infra/main.bicep): it never touches files. So when the bot runs on it
(`APP_ROLE=public`), a file that passes the checks that need no storage (`attachments.check_file`) is written to the
`pending_attachment` table in the same transaction as its message (`queue_files`), and the bot answers at once. The worker's
`pending-files` job (`store_pending`) then stores each one on the message's ticket with `attachments.store_attachment`, the one
place a file is checked and stored, and deletes the row.

What the job does with a row: stored, or an inline picture too small to keep, or the message is gone: the row goes. Refused by
`store_attachment`: an `attachment_skipped` event and the row goes. Any other error: attempts + 1 and the next try waits 1, 2, 4
... minutes (capped); after the 6th failure, or once the row is 24 hours old, it gives up with an `attachment_skipped` event
("could not be stored") and the row goes. Rows are taken oldest first, each under a row lock that skips rows another worker
holds, and each in its own transaction, so one bad file never holds up the rest.

`has_pending` is what `mail-out` asks before sending mail about a message (app/mail.py): it holds the mail while files wait.
"""

import logging
from datetime import datetime, timedelta, timezone
from typing import Optional

from sqlalchemy import delete, or_, update
from sqlmodel import Session, select

from app.attachments import AttachmentRejected, check_file, store_attachment
from app.intake import EVENT_ATTACHMENT_SKIPPED, IncomingAttachment
from app.models import Message, PendingAttachment, Ticket
from app.storage import Storage, get_storage
from app.ticket_service import record_event

log = logging.getLogger("app.pending_files")

EVERY_SECONDS = 15
MAX_FAILURES = 6
GIVE_UP_AFTER = timedelta(hours=24)
MAX_BACKOFF_MINUTES = 30
BATCH = 50
COULD_NOT_BE_STORED = "could not be stored"


def queue_files(session: Session, ticket: Ticket, message: Message, files: list[IncomingAttachment]) -> list[str]:
    """The public app's `intake.store_files`: no storage is touched. A file that was skipped when it was fetched, or fails
    `check_file` now (empty, too large, a blocked type), leaves an `attachment_skipped` event and is named in the returned
    "name (why)" list; every other file becomes a `PendingAttachment`. Adds to the session; the caller commits."""
    session.flush()  # the ticket and message need their ids
    not_kept: list[str] = []
    for item in files:
        reason = item.skipped
        if reason is None and item.data is not None:
            try:
                check_file(item.filename, item.data)
            except AttachmentRejected as error:
                reason = str(error)
            else:
                session.add(
                    PendingAttachment(ticket_id=ticket.id, message_id=message.id, filename=item.filename, is_inline=item.inline, data=item.data)
                )
        elif reason is None:
            reason = "could not be downloaded"
        if reason is not None:
            record_event(session, ticket, EVENT_ATTACHMENT_SKIPPED, None, to_value=item.filename[:200], detail=reason)
            not_kept.append(f"{item.filename} ({reason})")
    return not_kept


def has_pending(session: Session, *message_ids: Optional[int]) -> bool:
    ids = [i for i in message_ids if i is not None]
    if not ids:
        return False
    return session.exec(select(PendingAttachment.id).where(PendingAttachment.message_id.in_(ids)).limit(1)).first() is not None


def release_for_tickets(session: Session, ticket_ids: list[int]) -> int:
    """Drops the pending files of these tickets (deleting a ticket, anonymising its requester). Returns how many went."""
    if not ticket_ids:
        return 0
    on_these = select(Message.id).where(Message.ticket_id.in_(ticket_ids))  # where the message is now, whatever moved it
    condition = or_(PendingAttachment.ticket_id.in_(ticket_ids), PendingAttachment.message_id.in_(on_these))
    return session.exec(delete(PendingAttachment).where(condition)).rowcount or 0


def move_to_ticket(session: Session, message_ids: list[int], ticket_id: int) -> None:
    """A message moved to another ticket (a merge, "Not this one"): its waiting files follow it."""
    if message_ids:
        session.exec(update(PendingAttachment).where(PendingAttachment.message_id.in_(message_ids)).values(ticket_id=ticket_id))


def _skip(session: Session, row: PendingAttachment, ticket: Optional[Ticket], reason: str) -> None:
    if ticket is not None:
        record_event(session, ticket, EVENT_ATTACHMENT_SKIPPED, None, to_value=row.filename[:200], detail=reason)


def _handle(session: Session, row: PendingAttachment, storage: Storage) -> None:
    """Stores one row's file and deletes the row. Raises what `store_attachment` raises for a storage error."""
    message = session.get(Message, row.message_id)
    ticket = session.get(Ticket, message.ticket_id) if message is not None else None
    if message is None or ticket is None:
        session.delete(row)  # the message is gone: a row never outlives it
        return
    try:
        with session.begin_nested():
            store_attachment(session, storage, ticket=ticket, filename=row.filename, data=row.data, message=message, inline=row.is_inline)
    except AttachmentRejected as error:
        _skip(session, row, ticket, str(error))
    session.delete(row)


def store_pending(session: Session, now: Optional[datetime] = None, storage: Optional[Storage] = None) -> int:
    """The `pending-files` job: stores every due file, oldest first. Commits after each row, so a stored file is recorded
    even if a later one fails. Returns how many rows were finished (stored, refused or given up on)."""
    now = now or datetime.now(timezone.utc)
    ids = list(
        session.exec(
            select(PendingAttachment.id).where(PendingAttachment.next_attempt_at <= now).order_by(PendingAttachment.id).limit(BATCH)
        ).all()
    )
    session.commit()
    finished = 0
    for row_id in ids:
        row = session.exec(
            select(PendingAttachment).where(PendingAttachment.id == row_id, PendingAttachment.next_attempt_at <= now).with_for_update(skip_locked=True)
        ).first()
        if row is None:
            session.commit()
            continue  # another worker has it, or it is done
        try:
            _handle(session, row, storage or get_storage())
            session.commit()
            finished += 1
        except Exception as error:
            log.warning("Pending file %s could not be stored (%s)", row_id, type(error).__name__)
            session.rollback()
            row = session.get(PendingAttachment, row_id)
            if row is None:
                continue
            row.attempts += 1
            row.last_error = type(error).__name__
            if row.attempts >= MAX_FAILURES or now - row.created_at >= GIVE_UP_AFTER:
                message = session.get(Message, row.message_id)
                _skip(session, row, session.get(Ticket, message.ticket_id if message is not None else row.ticket_id), COULD_NOT_BE_STORED)
                session.delete(row)
                finished += 1
            else:
                row.next_attempt_at = now + timedelta(minutes=min(2 ** (row.attempts - 1), MAX_BACKOFF_MINUTES))
                session.add(row)
            session.commit()
    return finished
