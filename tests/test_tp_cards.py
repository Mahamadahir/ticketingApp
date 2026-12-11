"""#407: every action card of the agent ticket page (app/templates/_tp_card.html, one file per card in app/templates/_tp_cards/)
opens on a ticket that offers it, with its heading and its form's action; a card value that is not on offer opens nothing, and
the frame alone is what an htmx swap of #tp-card returns."""

import pytest

from app.models import TicketSource, TicketStatus, TicketType, UserRole
from app.ticket_actions import CARDS
from app.settings_store import MSP_ADDRESS, set_setting
from tests.conftest import create_team, escalatable, login_as, set_role
from tests.test_agent_mailbox import fake_exchange, world  # noqa: F401  (fixtures)
from tests.test_agent_mailbox_stop import make, turn_on
from tests.test_mailbox_changes import failed_start
from tests.test_resolution import dev_mail  # noqa: F401  (a fixture)
from tests.test_sla import triaged_ticket
from tests.test_triage import new_ticket

HTMX = {"HX-Request": "true"}


def save(db_session, ticket, **fields):
    for name, value in fields.items():
        setattr(ticket, name, value)
    db_session.add(ticket)
    db_session.commit()
    db_session.refresh(ticket)


def untriaged(client, db_session, request):
    ticket = new_ticket(db_session, create_team(db_session, "Service Desk"))
    admin = login_as(client, "admin@example.com")
    set_role(db_session, admin, UserRole.SUPER_ADMIN)
    return ticket


def triaged(client, db_session, request):
    return triaged_ticket(client, db_session)[0]


def agent_raised(client, db_session, request):
    ticket = triaged(client, db_session, request)
    save(db_session, ticket, source=TicketSource.AGENT)  # only an agent-raised ticket can be backdated
    return ticket


def resolved(client, db_session, request):
    ticket = triaged(client, db_session, request)
    save(db_session, ticket, status=TicketStatus.RESOLVED)
    return ticket


def reopened(client, db_session, request):
    ticket = triaged(client, db_session, request)
    save(db_session, ticket, reopen_count=1)
    return ticket


def problem(client, db_session, request):
    ticket = triaged(client, db_session, request)
    save(db_session, ticket, type=TicketType.PROBLEM)
    return ticket


def with_msp(client, db_session, request):
    ticket = triaged(client, db_session, request)
    save(db_session, ticket, status=TicketStatus.WITH_MSP)
    return ticket


def escalating(client, db_session, request):
    ticket = triaged(client, db_session, request)
    escalatable(db_session, ticket)
    db_session.refresh(ticket)
    return ticket


def msp_set(client, db_session, request):
    set_setting(db_session, MSP_ADDRESS, "msp@example.net")
    db_session.commit()
    return triaged(client, db_session, request)


def failed_mailbox_change(client, db_session, request):
    ticket = failed_start(db_session, request.getfixturevalue("fake_exchange"))[2]
    login_as(client, "agent@example.com")
    return ticket


def mailbox_request(client, db_session, request):
    return request.getfixturevalue("world").ticket  # the fixture makes its own team, so only this state asks for it


def mailbox_change_on(client, db_session, request):
    world = request.getfixturevalue("world")
    turn_on(db_session, make(db_session, world.ticket))
    return world.ticket


def mailbox_change_scheduled(client, db_session, request):
    world = request.getfixturevalue("world")
    make(db_session, world.ticket)
    return world.ticket


# card -> (a state that offers it, text its form carries). The mailbox card is drawn with its kind chosen (`&kind=forwarding`).
STATES = {
    "email": (triaged, "/email/preview"),
    "note": (triaged, "/note"),
    "triage": (untriaged, 'id="triage-form"'),
    "assign": (untriaged, 'action="/tickets/{n}/assign"'),
    "reassign": (triaged, 'action="/tickets/{n}/reassign"'),
    "escalate": (escalating, 'action="/tickets/{n}/escalate"'),
    "msp": (msp_set, "/send-to-msp/preview"),
    "takeback": (with_msp, "/take-back-from-msp/preview"),
    "link": (triaged, 'action="/tickets/{n}/link"'),
    "split": (triaged, 'action="/tickets/{n}/split"'),
    "backdate": (agent_raised, 'action="/tickets/{n}/backdate"'),
    "merge": (triaged, 'action="/merge"'),
    "close": (triaged, "/close/preview"),
    "resolve": (triaged, "/resolve/preview"),
    "reopen": (resolved, 'action="/tickets/{n}/reopen"'),
    "reclose": (reopened, 'action="/tickets/{n}/reclose"'),
    "mbx_retry": (failed_mailbox_change, 'action="/tickets/{n}/mailbox/try-again"'),
    "mbx_done": (failed_mailbox_change, 'action="/tickets/{n}/mailbox/done-by-hand"'),
    "mbx_cancel": (failed_mailbox_change, 'action="/tickets/{n}/mailbox/cancel"'),
    "mbx_stop": (mailbox_change_on, 'action="/tickets/{n}/mailbox/stop"'),
    "mbx_drop": (mailbox_change_scheduled, 'action="/tickets/{n}/mailbox/drop"'),
    "mailbox": (mailbox_request, 'action="/tickets/{n}/mailbox/set-up"'),
    "review": (problem, 'action="/tickets/{n}/review"'),
}


def test_every_card_has_a_state_in_this_test():
    assert set(STATES) == set(CARDS)


@pytest.mark.parametrize("card", list(STATES))
def test_a_card_opens_with_its_heading_and_its_form(client, db_session, request, dev_mail, card):  # noqa: F811
    state, expected = STATES[card]
    ticket = state(client, db_session, request)
    suffix = "&kind=forwarding" if card == "mailbox" else ""

    page = client.get(f"/tickets/{ticket.number}?action={card}{suffix}")
    assert page.status_code == 200 and "<html" in page.text
    assert f'<h2 id="tp-card-title">{CARDS[card][0]}</h2>' in page.text
    assert expected.format(n=ticket.number) in page.text.split('id="tp-card-title"', 1)[1]

    swap = client.get(f"/tickets/{ticket.number}?action={card}{suffix}", headers=HTMX)  # what a chip's htmx swap draws
    assert f'<h2 id="tp-card-title">{CARDS[card][0]}</h2>' in swap.text


def test_a_card_that_is_not_on_offer_opens_nothing(client, db_session, request, dev_mail):  # noqa: F811
    ticket = triaged(client, db_session, request)
    for card in ("nonsense", "triage", "takeback", "mbx_retry", "mailbox", ""):  # unknown, or a real card this ticket does not offer
        page = client.get(f"/tickets/{ticket.number}?action={card}")
        assert page.status_code == 200
        assert "tp-card-title" not in page.text and 'class="card tp-acard' not in page.text
