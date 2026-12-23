"""The portal ticket page asks what the requester may see once per page, not once per file (#340)."""

from datetime import datetime, timezone

import pytest
from sqlalchemy import event

from app.database import engine
from app.main import app
from app.models import Message, MessageDirection, MessageVisibility, Ticket, TicketFollower, TicketStatus
from app.storage import LocalStorage, get_storage
from app.attachments import store_attachment
from tests.conftest import login_as

PDF = b"%PDF-1.4 report"


@pytest.fixture
def storage(tmp_path):
    store = LocalStorage(tmp_path)
    app.dependency_overrides[get_storage] = lambda: store
    yield store
    app.dependency_overrides.pop(get_storage, None)


def queries(fn) -> int:
    statements = []

    def record(conn, cursor, statement, parameters, context, executemany):
        statements.append(statement)

    event.listen(engine, "before_cursor_execute", record)
    try:
        fn()
    finally:
        event.remove(engine, "before_cursor_execute", record)
    return len(statements)


def add(db_session, storage, ticket, number, internal=False):
    message = Message(
        ticket_id=ticket.id, sender="someone", body=f"message {number}",
        direction=MessageDirection.INTERNAL if internal else MessageDirection.INBOUND,
        visibility=MessageVisibility.AGENTS_ONLY if internal else MessageVisibility.PUBLIC,
    )
    db_session.add(message)
    db_session.commit()
    store_attachment(db_session, storage, ticket=ticket, filename=f"file{number}.pdf", data=PDF + str(number).encode(), message=message)
    db_session.commit()


@pytest.mark.parametrize("who", ["me@example.com", "boss@example.com"])  # the requester, and a follower
def test_the_portal_file_list_costs_the_same_however_many_files(client, db_session, storage, who):
    ticket = Ticket(subject="Printer", requester_email="me@example.com", status=TicketStatus.OPEN, triaged_at=datetime.now(timezone.utc))
    db_session.add(ticket)
    db_session.commit()
    db_session.add(TicketFollower(ticket_id=ticket.id, email="boss@example.com", added_by_email="agent@example.com"))
    db_session.commit()
    login_as(client, who)
    add(db_session, storage, ticket, 1)
    add(db_session, storage, ticket, 100, internal=True)

    def view():
        page = client.get(f"/portal/{ticket.number}")
        assert page.status_code == 200
        view.text = page.text

    view()  # the first view of a session does one-off work (the time zone, last seen)
    view()
    few = queries(view)
    for number in range(2, 9):
        add(db_session, storage, ticket, number)
    view()
    view()
    many = queries(view)

    assert many == few
    assert all(f"file{n}.pdf" in view.text for n in range(1, 9))
    assert "file100.pdf" not in view.text  # an internal note's file is still not the requester's
