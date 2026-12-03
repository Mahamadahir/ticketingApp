"""Searching tickets from the agent list (phase 1F).

Search only narrows the list an agent already has: the route applies
visibility.visible_ticket_condition first, so a match in a ticket the agent cannot
open never shows. It looks at the ticket number (1042, #1042, INC-1042), the subject,
the requester and the text of every message, internal notes included, because only
agents search.

Typing a ticket number that exists finds that ticket alone, so "1042" does not also
bring up every ticket that mentions 1042. Otherwise the text is matched with Postgres
full-text search (English stemming, so "printers" finds "printer") plus a plain
substring match, which finds fragments full-text cannot, such as part of an address,
a hostname or an error code. A search of only common words ("the") has no full-text
terms, so it falls back on the substring match alone.
"""

from sqlalchemy import and_, func, or_, union
from sqlalchemy.orm import aliased
from sqlmodel import Session, select

from app.models import Message, Ticket
from app.ticket_service import parse_ticket_number

MAX_QUERY_LENGTH = 200
_CONFIG = "english"


def normalise(text: str | None) -> str:
    return (text or "").strip()[:MAX_QUERY_LENGTH]


def _like_pattern(text: str) -> str:
    """The text as a literal substring pattern: % and _ in what was typed mean themselves."""
    escaped = text.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
    return f"%{escaped}%"


def search_condition(session: Session, text: str | None):
    """The SQL condition matching tickets for the typed text, or None for a blank search."""
    text = normalise(text)
    if not text:
        return None

    number = parse_ticket_number(text)
    if number is not None and session.exec(select(Ticket.id).where(Ticket.number == number)).first() is not None:
        return Ticket.number == number

    query = func.websearch_to_tsquery(_CONFIG, text)
    pattern = _like_pattern(text)
    # One IN over a union, rather than an OR with an EXISTS on messages: each half is then a bitmap scan of its own GIN
    # indexes (full-text and trigram, app/models.py), where the OR made Postgres read every ticket and test each one.
    # The expressions must stay exactly what those indexes are built on. `matched` is its own alias of the ticket table so the
    # subquery is never correlated with the ticket list the condition is used on.
    matched = aliased(Ticket)
    by_ticket = select(matched.id).where(
        or_(
            func.to_tsvector(_CONFIG, matched.subject).op("@@")(query),
            matched.subject.ilike(pattern, escape="\\"),
            matched.requester_email.ilike(pattern, escape="\\"),
        )
    )
    by_message = select(Message.ticket_id).where(
        and_(
            Message.deleted_at.is_(None),  # a deleted note is not found (#255)
            or_(
                func.to_tsvector(_CONFIG, Message.body).op("@@")(query),
                Message.body.ilike(pattern, escape="\\"),
            ),
        )
    )
    return Ticket.id.in_(union(by_ticket, by_message))
