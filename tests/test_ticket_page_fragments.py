"""#411: opening or cancelling a box edit (`?edit=`, the pencils) or an action card (`?action=`, the chips and Cancel) answers an htmx
request aimed at that box or at #tp-card with only that part, built from only what it reads (with the chip row out of band for the
card). The same address without htmx, or aimed at anything else, is still the whole page, and what a fragment draws is what the
whole page draws for the same state."""

import re
from datetime import date, datetime, timezone

import pytest

from app.attachments import store_attachment
from app.models import TicketStatus, TicketType
from app.routers.tickets import BOX_TEMPLATES, EDIT_FIELDS
from app.storage import LocalStorage
from app.ticket_actions import CARDS
from tests.test_sla import triaged_ticket
from tests.test_tp_cards import STATES, dev_mail, fake_exchange, world  # noqa: F401  (fixtures)
from tests.test_ticket_page_edit_forms import PNG

BOXES = ("box-triage", "box-sla", "box-files")
BOX_OF = {"type": "box-triage", "category": "box-triage", "priority": "box-triage", "status": "box-sla", "due": "box-sla", "required_by": "box-sla", "training": "box-sla"}
HTMX = {"HX-Request": "true"}


def aimed_at(target, **more):
    return {**HTMX, "HX-Target": target, **more}


def flat(html):
    """The markup with its whitespace squeezed, to compare what two responses draw."""
    return re.sub(r"\s+", " ", re.sub(r">\s+<", "><", html)).strip()


def box_of(html, box):
    """One box as the whole page draws it."""
    found = re.search(rf'<section class="card tp-card tp-box" id="{box}".*?</section>', html, flags=re.S)
    assert found, box
    return found.group(0)


def service_request(client, db_session, keep_incident=False):
    ticket, _ = triaged_ticket(client, db_session)
    if not keep_incident:  # the priority pencil is an incident's: a service request has no priority (#423)
        ticket.type = TicketType.SERVICE_REQUEST  # Required by and Due are a service request's
    ticket.required_by = date(2026, 12, 31)
    db_session.add(ticket)
    db_session.commit()
    return ticket


def assert_only_the_box(response, box):
    assert response.status_code == 200, response.text
    text = response.text
    assert "<html" not in text.lower() and "<nav>" not in text and 'id="tp-chips"' not in text
    assert [b for b in re.findall(r'id="(box-[a-z]+)"', text)] == [box]  # no other box
    assert 'id="thread"' not in text and 'class="tp-head"' not in text and 'id="tp-card"' not in text


def test_every_fragment_target_is_a_box_the_page_draws_with_its_template():
    assert set(BOX_OF.values()) | {"box-files"} == set(BOXES) == set(BOX_TEMPLATES)


@pytest.mark.parametrize("mode", EDIT_FIELDS)
def test_a_box_edit_returns_only_that_box_as_the_page_draws_it(client, db_session, mode):
    ticket = service_request(client, db_session, keep_incident=mode == "priority")
    if mode == "training":  # the training tick (#491) is edited on a Resolved or Closed ticket only
        ticket.status, ticket.resolved_at = TicketStatus.RESOLVED, datetime.now(timezone.utc)
        db_session.add(ticket)
        db_session.commit()
    url = f"/tickets/{ticket.number}?edit={mode}"
    box = BOX_OF[mode]

    fragment = client.get(url, headers=aimed_at(box))
    assert_only_the_box(fragment, box)
    assert 'class="tp-form tp-edit"' in fragment.text and "data-doing=" in fragment.text  # the form, and what the presence strip reads
    assert flat(fragment.text) == flat(box_of(client.get(url).text, box))


@pytest.mark.parametrize("box", BOXES)
def test_cancelling_an_edit_returns_the_box_without_its_form(client, db_session, tmp_path, box):
    ticket = service_request(client, db_session)
    store_attachment(db_session, LocalStorage(tmp_path), ticket=ticket, filename="a.png", data=PNG)
    db_session.commit()
    fragment = client.get(f"/tickets/{ticket.number}", headers=aimed_at(box))

    assert_only_the_box(fragment, box)
    assert 'class="tp-form tp-edit"' not in fragment.text and "tp-pencil" in fragment.text
    assert flat(fragment.text) == flat(box_of(client.get(f"/tickets/{ticket.number}").text, box))


def test_a_file_rename_returns_only_the_attachments_box(client, db_session, tmp_path):
    ticket, _ = triaged_ticket(client, db_session)
    file = store_attachment(db_session, LocalStorage(tmp_path), ticket=ticket, filename="a.png", data=PNG)
    db_session.commit()
    url = f"/tickets/{ticket.number}?edit=file-{file.id}"

    fragment = client.get(url, headers=aimed_at("box-files"))
    assert_only_the_box(fragment, "box-files")
    assert f'action="/tickets/{ticket.number}/attachments/{file.id}/rename"' in fragment.text and "renaming a file" in fragment.text
    assert flat(fragment.text) == flat(box_of(client.get(url).text, "box-files"))


def test_a_field_that_is_not_on_offer_opens_nothing_in_the_box(client, db_session, tmp_path):
    ticket, _ = triaged_ticket(client, db_session)  # an incident: Required by and Due are not its rows
    for edit in ("required_by", "due", "nonsense", "file-99999", "file-abc", ""):
        for box in BOXES:
            fragment = client.get(f"/tickets/{ticket.number}?edit={edit}", headers=aimed_at(box))
            assert_only_the_box(fragment, box)
            assert 'class="tp-form tp-edit"' not in fragment.text, (edit, box)
            assert flat(fragment.text) == flat(box_of(client.get(f"/tickets/{ticket.number}?edit={edit}").text, box))


def test_a_file_edit_asked_of_another_box_changes_nothing_there(client, db_session, tmp_path):
    ticket, _ = triaged_ticket(client, db_session)
    file = store_attachment(db_session, LocalStorage(tmp_path), ticket=ticket, filename="a.png", data=PNG)
    db_session.commit()
    url = f"/tickets/{ticket.number}?edit=file-{file.id}"
    fragment = client.get(url, headers=aimed_at("box-triage"))
    assert flat(fragment.text) == flat(box_of(client.get(url).text, "box-triage"))


@pytest.mark.parametrize("card", list(STATES))
def test_a_card_returns_only_the_card_and_the_chips_out_of_band(client, db_session, request, dev_mail, card):  # noqa: F811
    state, expected = STATES[card]
    ticket = state(client, db_session, request)
    url = f"/tickets/{ticket.number}?action={card}" + ("&kind=forwarding" if card == "mailbox" else "")

    fragment = client.get(url, headers=aimed_at("tp-card"))
    text = fragment.text
    assert fragment.status_code == 200
    assert "<html" not in text.lower() and "<nav>" not in text and 'id="thread"' not in text and 'id="box-' not in text
    assert 'class="tp-head"' not in text
    assert f'<h2 id="tp-card-title">{CARDS[card][0]}</h2>' in text
    assert expected.format(n=ticket.number) in text.split('id="tp-card-title"', 1)[1]
    assert "data-doing=" in text or not CARDS[card][1]  # what the presence strip reads, for a card that has a name

    page = client.get(url).text
    slot, chips = text.split('<nav id="tp-chips"', 1)
    assert 'hx-swap-oob="outerHTML"' in chips.split(">", 1)[0]
    assert flat(text).startswith('<div id="tp-card" class="tp-card-slot">')
    assert flat(slot) in flat(page)  # the card the page draws
    chips = flat('<nav id="tp-chips"' + chips).replace(' hx-swap-oob="outerHTML"', "")
    assert chips in flat(page)  # the chip row, marking the open chip as the page does
    assert 'aria-current="true"' in chips


def test_cancelling_a_card_returns_the_empty_slot_and_the_chips(client, db_session):
    ticket, _ = triaged_ticket(client, db_session)
    fragment = client.get(f"/tickets/{ticket.number}", headers=aimed_at("tp-card"))

    assert fragment.status_code == 200
    assert flat(fragment.text).startswith('<div id="tp-card" class="tp-card-slot"></div>')
    assert 'hx-swap-oob="outerHTML"' in fragment.text and 'id="tp-chips"' in fragment.text and 'aria-current' not in fragment.text
    assert "<nav>" not in fragment.text and 'id="thread"' not in fragment.text


def test_a_card_that_is_not_on_offer_opens_nothing_and_still_sends_the_chips(client, db_session):
    ticket, _ = triaged_ticket(client, db_session)
    for card in ("nonsense", "triage", "takeback", "mbx_retry", "mailbox", ""):
        fragment = client.get(f"/tickets/{ticket.number}?action={card}", headers=aimed_at("tp-card"))
        assert fragment.status_code == 200
        assert "tp-card-title" not in fragment.text and flat(fragment.text).startswith('<div id="tp-card" class="tp-card-slot"></div>')
        assert 'id="tp-chips"' in fragment.text


@pytest.mark.parametrize(
    "headers",
    [
        {},  # no script, a new tab
        HTMX,  # htmx aimed at <main> (no HX-Target)
        {**HTMX, "HX-Target": "thread"},  # aimed at something else
        {**HTMX, "HX-Target": "box-enduser"},  # a box with no pencil
        {**HTMX, "HX-Target": "box-triage", "HX-Boosted": "true"},  # a boosted link swaps the whole <body>
        {**HTMX, "HX-Target": "tp-card", "HX-History-Restore-Request": "true"},  # Back
        {"HX-Target": "tp-card"},  # the header alone, no htmx
    ],
)
def test_anything_else_still_gets_the_whole_page(client, db_session, headers):
    ticket, _ = triaged_ticket(client, db_session)
    for query in ("", "?action=note", "?edit=type"):
        page = client.get(f"/tickets/{ticket.number}{query}", headers=headers)
        assert page.status_code == 200
        assert 'class="tp-head"' in page.text and 'id="thread"' in page.text and 'id="box-enduser"' in page.text


def test_the_same_urls_without_htmx_are_the_whole_page_with_the_card_and_boxes(client, db_session):
    ticket, _ = triaged_ticket(client, db_session)
    page = client.get(f"/tickets/{ticket.number}?action=note&edit=type")
    assert page.text.count("<nav>") == 1 and "tp-card-title" in page.text and 'class="tp-form tp-edit"' in page.text
    assert all(f'id="{box}"' in page.text for box in BOXES)


def test_a_ticket_the_viewer_cannot_open_is_refused_for_a_fragment_as_for_the_page(client, db_session):
    from tests.conftest import create_team, login_as
    from tests.test_triage import new_ticket

    other = new_ticket(db_session, create_team(db_session, "Elsewhere"))
    other.triaged_at = other.created_at
    db_session.add(other)
    db_session.commit()
    triaged_ticket(client, db_session)  # signs in an agent who is in a different team
    whole = client.get(f"/tickets/{other.number}")
    assert whole.status_code in (403, 404)
    for target in ("tp-card", *BOXES):
        fragment = client.get(f"/tickets/{other.number}?action=note&edit=type", headers=aimed_at(target))
        assert fragment.status_code == whole.status_code and "tp-card-title" not in fragment.text and 'id="box-' not in fragment.text
    login_as(client, "nobody@example.com")  # a signed-in requester is not an agent at all
    assert client.get(f"/tickets/{other.number}", headers=aimed_at("tp-card")).status_code in (303, 401, 403)


def test_a_ticket_that_has_just_moved_swaps_nothing_for_a_fragment_and_says_so_on_the_page(client, db_session, monkeypatch):
    from app.routers import tickets as routes
    from tests.conftest import create_team
    from tests.test_triage import new_ticket

    other = new_ticket(db_session, create_team(db_session, "Elsewhere"))
    other.triaged_at = other.created_at  # triaged, so only its team's agents may open it
    db_session.add(other)
    db_session.commit()
    triaged_ticket(client, db_session)  # an agent of another team
    monkeypatch.setattr(routes, "_get_ticket", lambda session, number, user, need=None: other)  # moved after the check

    fragment = client.get(f"/tickets/{other.number}", headers=aimed_at("tp-card"))
    assert fragment.status_code == 204 and fragment.text == ""
    assert "has been moved" in client.get(f"/tickets/{other.number}").text


def test_triage_box_shows_short_impact_and_urgency_names_with_the_full_wording_under_them(client, db_session, dev_mail):
    """#442: a short name, the full wording as its title and as a muted line; the editor keeps the full wording."""
    ticket, _ = triaged_ticket(client, db_session, impact="high", urgency="medium")
    box = box_of(client.get(f"/tickets/{ticket.number}").text, "box-triage")
    full_impact, full_urgency = "Many people (a department or more)", "Work is slowed"
    assert f'<span class="tp-lvl" title="{full_impact}">High</span>' in box
    assert f'<span class="tp-lvl" title="{full_urgency}">Medium</span>' in box
    assert "tp-lvl-full" not in box and full_impact in box  # the full wording is only the title
    assert 'class="tp-prio"' in box and "from impact and urgency" in box
    editor = box_of(client.get(f"/tickets/{ticket.number}?edit=priority").text, "box-triage")
    assert f">{full_impact}</option>" in editor and ">Work is slowed</option>" in editor
    assert "tp-lvl" not in editor


def test_every_level_has_a_short_name():
    from app.sla import IMPACT_LABELS, IMPACT_SHORT, URGENCY_LABELS, URGENCY_SHORT, impact_names, urgency_names
    assert set(IMPACT_SHORT) == set(IMPACT_LABELS) and set(URGENCY_SHORT) == set(URGENCY_LABELS)
    assert impact_names()["low"] == ("Low", "One person") and urgency_names()["high"][0] == "High"


def test_a_service_request_shows_kind_of_request_and_no_levels(client, db_session, dev_mail):
    ticket = service_request(client, db_session)
    box = box_of(client.get(f"/tickets/{ticket.number}").text, "box-triage")
    assert "Kind of request" in box and "tp-lvl" not in box and "tp-prio" not in box
