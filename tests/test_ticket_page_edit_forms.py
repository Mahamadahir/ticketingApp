"""The inline edit forms of the ticket page's boxes (#406): every edit mode draws one form through the `edit_form` macro in
app/templates/_tp_macros.html, posting to the right route, swapping the page, and offering Save and Cancel."""

import re
from datetime import date

import pytest

from app.models import TicketType
from app.attachments import store_attachment
from app.storage import LocalStorage
from tests.test_sla import triaged_ticket

PNG = b"\x89PNG\r\n\x1a\n" + b"x" * 64


def edit_forms(html):
    """The inline edit forms of the boxes (not the End user picker, which is its own panel)."""
    forms = re.findall(r'<form class="tp-form tp-edit"[^>]*>.*?</form>', html, flags=re.S)
    return [f for f in forms if "/requester" not in f.split(">")[0]]


@pytest.mark.parametrize(
    "mode, route, box, doing",
    [
        ("type", "type", "box-triage", "editing the type"),
        ("category", "category", "box-triage", "editing the category"),
        ("priority", "priority", "box-triage", "editing the priority"),
        ("status", "status", "box-sla", "changing the status"),
        ("required_by", "required-by", "box-sla", "setting Required by"),
        ("due", "due", "box-sla", "setting the Due date"),
    ],
)
def test_each_box_edit_mode_draws_one_form_with_save_and_cancel(client, db_session, mode, route, box, doing):
    ticket, _ = triaged_ticket(client, db_session)
    if mode != "priority":  # the priority pencil is an incident's: a service request has no priority (#423)
        ticket.type = TicketType.SERVICE_REQUEST  # Required by and Due are a service request's
    ticket.required_by = date(2026, 12, 31)  # Required by is offered once it has a value
    db_session.add(ticket)
    db_session.commit()
    forms = edit_forms(client.get(f"/tickets/{ticket.number}?edit={mode}").text)

    assert len(forms) == 1
    form, action = forms[0], f"/tickets/{ticket.number}/{route}"
    assert f'method="post" action="{action}" hx-post="{action}" hx-target="main" hx-swap="innerHTML" data-doing="{doing}"' in form
    assert f'<a class="btn" href="/tickets/{ticket.number}#{box}"' in form  # Cancel goes back to the same box
    if mode == "status":
        assert 'type="submit" class="btn btn-primary"' not in form  # the status buttons are the Save
        assert 'name="status" value="open"' in form
    else:
        assert '<button type="submit" class="btn btn-primary">Save</button>' in form


def test_the_status_form_of_an_ordinary_ticket_keeps_its_scheduled_fields_and_has_no_save(client, db_session):
    ticket, _ = triaged_ticket(client, db_session)  # an incident: Scheduled asks for a day and a reason
    [form] = edit_forms(client.get(f"/tickets/{ticket.number}?edit=status").text)

    assert f'action="/tickets/{ticket.number}/status"' in form and "Scheduled for" in form and 'name="due_reason"' in form
    assert 'btn btn-primary">Save' not in form and "Cancel</a>" in form


def test_a_file_rename_draws_the_same_form(client, db_session, tmp_path):
    ticket, _ = triaged_ticket(client, db_session)
    file = store_attachment(db_session, LocalStorage(tmp_path), ticket=ticket, filename="a.png", data=PNG)
    db_session.commit()
    forms = edit_forms(client.get(f"/tickets/{ticket.number}?edit=file-{file.id}").text)

    assert len(forms) == 1
    action = f"/tickets/{ticket.number}/attachments/{file.id}/rename"
    assert f'action="{action}" hx-post="{action}" hx-target="main" hx-swap="innerHTML" data-doing="renaming a file"' in forms[0]
    assert '<button type="submit" class="btn btn-primary">Save</button>' in forms[0]
    assert f'href="/tickets/{ticket.number}#box-files"' in forms[0]  # Cancel
