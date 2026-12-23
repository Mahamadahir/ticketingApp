"""Attachments: the one place a file is checked and stored (docs/plan.md, "Storage decisions").

Everything that adds a file to a ticket (an agent's upload, and later mail ingestion) calls
store_attachment, so the size limit, the type checks, the detection of what the file really is,
the skipping of tiny inline pictures and the deduplication are decided here and nowhere else.
Who may download a file is decided only in app/visibility.py (may_view_attachment); how it is
served is decided by serving_headers below, from the detected type alone.
"""

import hashlib
import re
from dataclasses import dataclass
from email.utils import parseaddr
from typing import Optional

from sqlalchemy import text
from sqlmodel import Session, select

from app.config import settings
from app.models import Attachment, Message, MessageDirection, ReplyHeldFile, TeamsHeldFile, Ticket, User
from app.storage import Storage, content_disposition
from app.visibility import AccessContext, may_view_attachment

# Pictures the browser may show in the page. Never SVG or HTML: both can carry script.
PICTURE_TYPES = frozenset({"image/png", "image/jpeg", "image/gif", "image/webp"})
PDF_TYPE = "application/pdf"
# The only types that open in a browser tab: the pictures, and PDFs (with their own policy, PDF_CSP). Everything else downloads.
INLINE_TYPES = PICTURE_TYPES | {PDF_TYPE}

# The policy on every response that is not a PDF: nothing may load or run, and the document is sandboxed.
STRICT_CSP = "default-src 'none'; sandbox"
# The policy on a PDF shown in the browser. Checked 9 Dec 2026 in headed Chrome 158 and Edge 158: both render a PDF served with
# the strict policy above (`sandbox` included), so a PDF needs no looser one; the Firefox check is manual (PR #512).
# Kept as its own name so it can be loosened in one place if a browser's viewer needs it.
PDF_CSP = STRICT_CSP

# Refused outright: files whose only use is to be run. Compared with the final extension.
BLOCKED_EXTENSIONS = frozenset(
    {"exe", "dll", "com", "scr", "msi", "bat", "cmd", "ps1", "vbs", "vbe", "js", "jse", "wsf", "hta", "jar", "lnk"}
)

MAX_FILENAME_LENGTH = 200


class AttachmentRejected(ValueError):
    """The file may not be stored; the message says why and is safe to show."""


@dataclass
class NewFile:
    """A file an agent chose to attach to a message of their own (app/reply_files.py): the name it came with and its bytes."""

    filename: str
    data: bytes


def detect_content_type(data: bytes) -> str:
    """What the bytes are, from their first bytes. The sender's claimed type and the filename
    are ignored: a file called photo.png that starts like HTML is not an image. Anything not
    recognised is application/octet-stream, which is always downloaded."""
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png"
    if data.startswith(b"\xff\xd8\xff"):
        return "image/jpeg"
    if data[:6] in (b"GIF87a", b"GIF89a"):
        return "image/gif"
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "image/webp"
    if data.startswith(b"%PDF-"):
        return "application/pdf"
    if data.startswith((b"PK\x03\x04", b"PK\x05\x06")):
        return "application/zip"  # also .docx, .xlsx and .pptx, which download like any other
    if data.startswith(b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1"):
        return "application/x-ole-storage"  # legacy Office
    if data.startswith(b"\x1f\x8b"):
        return "application/gzip"
    return "application/octet-stream"


def clean_filename(name: str) -> str:
    """Just the file's own name: no directories, no control characters, a sensible length."""
    name = re.split(r"[\\/]", name or "")[-1]
    name = "".join(c for c in name if c.isprintable()).strip().strip(".")
    if len(name) > MAX_FILENAME_LENGTH:
        stem, dot, extension = name.rpartition(".")
        name = (stem[: MAX_FILENAME_LENGTH - len(extension) - 1] + dot + extension) if dot and len(extension) < 20 else name[:MAX_FILENAME_LENGTH]
    return name or "attachment"


def is_inline_type(content_type: str) -> bool:
    return content_type in INLINE_TYPES


def opens_in_browser(attachment: Attachment) -> bool:
    """Whether View (a new tab) shows this file rather than downloading it: decided from the detected type alone (never the file
    name or the type the sender claimed), so a .pdf that is really HTML still downloads. The one rule behind the eye icon and
    the target of a file link on the ticket page, the thread and the portal."""
    return is_inline_type(attachment.content_type)


def shown_name(attachment: Attachment) -> str:
    """What the file is called on the ticket page and in a download: the name an agent gave it, else the one it arrived with."""
    return attachment.display_name or attachment.filename


def serving_headers(attachment: Attachment, download: bool = False) -> dict[str, str]:
    """Headers for a response that streams the file itself. Shown in the browser only if the detected type is a safe
    picture or a PDF (and the person did not ask to download it); everything else is forced to download. The type sent is
    the detected one, so a PDF can never be treated as HTML. nosniff stops a browser guessing a more dangerous type."""
    show = opens_in_browser(attachment) and not download
    return {
        "Content-Type": attachment.content_type,
        "Content-Disposition": content_disposition(shown_name(attachment), inline=show),
        "X-Content-Type-Options": "nosniff",
        # Nothing the file contains may run or load anything, even if it is shown.
        "Content-Security-Policy": PDF_CSP if attachment.content_type == PDF_TYPE else STRICT_CSP,
        "Cache-Control": "private, no-store",
    }


def blob_key(content_hash: str) -> str:
    return f"{content_hash[:2]}/{content_hash}"


def lock_blob(session: Session, key: str) -> None:
    """Holds a transaction-long lock on one stored file's key. An upload takes it before asking whether the blob exists
    and keeps it until its row is committed; the anonymisation cleanup (app/anonymisation.py) takes the same lock before
    it checks that no row uses the blob and deletes it. So a file uploaded again while it is being deleted either has its
    row seen by the cleanup, or finds the blob gone and writes it again."""
    session.execute(text("SELECT pg_advisory_xact_lock(hashtextextended(:key, 0))"), {"key": key})


def keys_in_use(session: Session, keys: set[str]) -> set[str]:
    """Which of these stored files a row still points at: an attachment, or a file held for a Teams question or for an
    agent's reply preview. The one list a delete of a stored file asks (anonymisation's cleanup, the release of held files),
    so a new kind of holder is added here and nowhere else."""
    keys = set(keys)
    if not keys:
        return set()
    used = set(session.exec(select(Attachment.blob_key).where(Attachment.blob_key.in_(keys))).all())
    used |= set(session.exec(select(TeamsHeldFile.blob_key).where(TeamsHeldFile.blob_key.in_(keys))).all())
    used |= set(session.exec(select(ReplyHeldFile.blob_key).where(ReplyHeldFile.blob_key.in_(keys))).all())
    return used


def try_lock_blob(session: Session, key: str) -> bool:
    """The same lock without waiting: False when an upload holds it (the cleanup then leaves the file for its next run)."""
    return bool(session.execute(text("SELECT pg_try_advisory_xact_lock(hashtextextended(:key, 0))"), {"key": key}).scalar())


def check_file(filename: str, data: bytes) -> str:
    """The rules every stored file meets, in one place: not empty, within the size limit, not a file whose only use is to be
    run. Returns the cleaned file name; raises AttachmentRejected, with a reason that is safe to show. store_attachment calls
    it, and so does the preview of an agent's reply, so a file is refused for the same reasons at both."""
    if not data:
        raise AttachmentRejected("The file is empty.")
    if len(data) > settings.attachment_max_bytes:
        limit = settings.attachment_max_bytes // (1024 * 1024)
        raise AttachmentRejected(f"The file is larger than the {limit} MB limit.")
    name = clean_filename(filename)
    extension = name.rpartition(".")[2].lower() if "." in name else ""
    if extension in BLOCKED_EXTENSIONS:
        raise AttachmentRejected(f"Files ending .{extension} cannot be attached.")
    return name


def store_blob(session: Session, storage: Storage, data: bytes, content_type: Optional[str] = None) -> tuple[str, str]:
    """Stores the bytes under their content hash unless they are already there, holding the lock that the cleanup of a
    stored file also takes (`lock_blob`). Returns (content_hash, key). The one place bytes are written: an attachment, a file
    held for the Teams question and a file held for an agent's preview all go through it."""
    content_hash = hashlib.sha256(data).hexdigest()
    key = blob_key(content_hash)
    lock_blob(session, key)
    if not storage.exists(key):
        storage.put(key, data, content_type or detect_content_type(data))
    return content_hash, key


def store_attachment(
    session: Session,
    storage: Storage,
    *,
    ticket: Ticket,
    filename: str,
    data: bytes,
    message: Optional[Message] = None,
    uploaded_by: Optional[User] = None,
    inline: bool = False,
) -> Optional[Attachment]:
    """Checks the file and stores it on the ticket. Returns the Attachment, or None when an
    inline picture was too small to keep (a signature logo). Raises AttachmentRejected for a
    file that may not be stored. Adds the row to the session; the caller commits.

    The bytes are stored under their hash, so the same file added twice is one blob (one that
    ends up with no row, because the request failed afterwards, is harmless and costs a few
    bytes). An inline picture already on the same message is not added again: its row is returned."""
    name = check_file(filename, data)
    if message is not None and message.ticket_id != ticket.id:
        raise AttachmentRejected("That message belongs to another ticket.")

    content_type = detect_content_type(data)
    if inline and content_type in PICTURE_TYPES and len(data) < settings.attachment_inline_min_bytes:
        return None

    content_hash = hashlib.sha256(data).hexdigest()
    if inline:
        # The same picture on the same message (or on the ticket itself) once; on another message it
        # is its own row, so each message can show it to whoever may see that message.
        existing = session.exec(
            select(Attachment).where(
                Attachment.ticket_id == ticket.id,
                Attachment.content_hash == content_hash,
                Attachment.is_inline,
                Attachment.message_id == (message.id if message is not None else None),
            )
        ).first()
        if existing is not None:
            return existing

    content_hash, key = store_blob(session, storage, data, content_type)

    attachment = Attachment(
        ticket_id=ticket.id,
        message_id=message.id if message is not None else None,
        filename=name,
        size=len(data),
        content_type=content_type,
        content_hash=content_hash,
        blob_key=key,
        is_inline=inline,
        uploaded_by_id=uploaded_by.id if uploaded_by is not None else None,
    )
    session.add(attachment)
    session.flush()
    return attachment


class RenameRefused(ValueError):
    """The new name is not acceptable; the message says why and is safe to show."""


def rename_attachment(attachment: Attachment, new_name: str) -> Optional[tuple[str, str]]:
    """Gives a file a new SHOWN name (#254). The name it arrived with stays on the row (`filename`); only `display_name` changes,
    and so what the page and a download call it. The same rules as a new file's name: no directories or control characters, a
    sensible length, and not a name that ends in a file type only used to run things. Returns (old shown name, new shown
    name), or None when nothing changed. Adds nothing to the session beyond the change; the caller records the event and commits."""
    if not (new_name or "").strip():
        raise RenameRefused("Give the file a name.")
    name = clean_filename(new_name)
    extension = name.rpartition(".")[2].lower() if "." in name else ""
    if extension in BLOCKED_EXTENSIONS:
        raise RenameRefused(f"A file cannot be named with .{extension} at the end.")
    old = shown_name(attachment)
    if name == old:
        return None
    # Back to the name it arrived with is no rename at all.
    attachment.display_name = None if name == attachment.filename else name
    return old, name


def chosen_name(original: str, requested: Optional[str]) -> str:
    """The name a person gave a file they were about to send (the attach control, #506), by the rules of `rename_attachment`:
    cleaned by `clean_filename`, the file's own extension kept whatever was typed, and the file's own (cleaned) name when the
    request is blank or empty after cleaning. Never an error."""
    own = clean_filename(original)
    if not (requested or "").strip():
        return own
    stem, dot, extension = own.rpartition(".")
    ending = f".{extension}" if dot and stem else ""
    typed = re.split(r"[\\/]", requested)[-1]
    typed = "".join(c for c in typed if c.isprintable()).strip()  # what clean_filename starts with, before its fallback
    if ending and typed.lower().endswith(ending.lower()):
        typed = typed[: -len(ending)]
    typed = typed.strip().strip(".")
    if not typed:
        return own
    return clean_filename(typed + ending)


def attachments_of(session: Session, ticket: Ticket) -> list[Attachment]:
    return list(
        session.exec(select(Attachment).where(Attachment.ticket_id == ticket.id).order_by(Attachment.id)).all()
    )


def files_by_message(session: Session, user: User, levels: AccessContext, messages: list[Message]) -> dict[int, list[Attachment]]:
    """The files that came with each of these messages, by message id, for the agent ticket page: only the ones this
    person may download (app/visibility.may_view_attachment), so a link never ends on a refusal."""
    ids = [m.id for m in messages]
    files: dict[int, list[Attachment]] = {}
    if not ids:
        return files
    tickets: dict[int, Ticket] = {}
    seen: dict = {}  # what the requester may see, loaded once per ticket however many files there are (#340)
    for attachment in session.exec(select(Attachment).where(Attachment.message_id.in_(ids)).order_by(Attachment.id)).all():
        ticket = tickets.get(attachment.ticket_id) or session.get(Ticket, attachment.ticket_id)
        tickets[attachment.ticket_id] = ticket
        if ticket is not None and may_view_attachment(session, user, attachment, ticket, levels, seen):
            files.setdefault(attachment.message_id, []).append(attachment)
    return files


@dataclass
class TicketFile:
    """One row of the ticket page's Attachments box: the file, what it is called, and who added it."""

    attachment: Attachment
    name: str
    who: str
    viewable: bool  # opens_in_browser: a picture or a PDF; anything else downloads either way
    copies: int = 1  # an emailed picture: how many copies of it this person can see (shown once, "sent N times", #345)


def file_origin(person: Optional[User], message: Optional[Message]) -> str:
    """Who a file on the ticket came from, as the whole phrase the Attachments box shows (#445), decided here and nowhere else.
    A file a person uploaded (an agent, or a requester in the portal) is "Added by <name>". One that arrived on an email says who
    sent it ("From jane@example.com"), or "From an email" when the mail carried no address. Any other message's file is "Added by
    <the sender's name>"; a file with neither a person nor a message is "Added by Unknown"."""
    if person is not None:
        return f"Added by {person.display_name or person.email}"
    if message is None:
        return "Added by Unknown"
    name, address = parseaddr(message.sender or "")
    # Only mail that came in: an agent's emailed reply also has channel "email" (where it went), and its files are theirs.
    if message.direction == MessageDirection.INBOUND and message.channel in (None, "email"):
        return f"From {address}" if "@" in address else "From an email"
    # parseaddr reads a bare "Agent Smith" as the address "Agent", so a sender with no address is shown as written.
    return f"Added by {name or (address if '@' in address else (message.sender or '').strip()) or 'Unknown'}"


def ticket_files(session: Session, user: User, levels: AccessContext, ticket: Ticket) -> list[TicketFile]:
    """Every file on the ticket, newest first, that this person may download (`may_view_attachment`), with who added it. A file
    an agent uploaded is theirs by name; one that arrived on a message is the message's sender (the requester, a follower, the MSP)."""
    # One query (#263): each file with who uploaded it and the message it came with. The rows (so the messages) stay alive
    # through the loop, which is what lets `may_view_attachment` find each message in the session instead of asking again.
    rows = session.exec(
        select(Attachment, User, Message)
        .outerjoin(User, User.id == Attachment.uploaded_by_id)
        .outerjoin(Message, Message.id == Attachment.message_id)
        .where(Attachment.ticket_id == ticket.id)
        .order_by(Attachment.created_at.desc(), Attachment.id.desc())
    ).all()
    files = []
    for attachment, person, message in rows:
        if not may_view_attachment(session, user, attachment, ticket, levels):
            continue
        files.append(TicketFile(attachment, shown_name(attachment), file_origin(person, message), opens_in_browser(attachment)))
    return _one_entry_per_picture(files)


def _one_entry_per_picture(files: list[TicketFile]) -> list[TicketFile]:
    """Identical emailed pictures (the same `content_hash`, a signature logo that arrives on every reply) become one entry: the
    most recent copy (the list is newest first), with `copies` set. Display only: the rows stay. Real files are never grouped.
    Only the files passed in are counted, which are the ones this person may see."""
    first: dict[str, TicketFile] = {}
    out = []
    for f in files:
        if not f.attachment.is_inline:
            out.append(f)
            continue
        kept = first.get(f.attachment.content_hash)
        if kept is None:
            first[f.attachment.content_hash] = f
            out.append(f)
        else:
            kept.copies += 1
    return out


def picture_copies(session: Session, user: User, levels: AccessContext, ticket: Ticket, attachment: Attachment) -> list[Attachment]:
    """The rows a rename of this file applies to: for an emailed picture, every copy of it on the ticket this person may see
    (what the page shows as one entry); for anything else, just the file."""
    if not attachment.is_inline:
        return [attachment]
    same = session.exec(
        select(Attachment).where(
            Attachment.ticket_id == ticket.id, Attachment.is_inline, Attachment.content_hash == attachment.content_hash
        ).order_by(Attachment.id)
    ).all()
    return [a for a in same if a.id == attachment.id or may_view_attachment(session, user, a, ticket, levels)]
