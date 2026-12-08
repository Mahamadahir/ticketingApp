"""The shared people picker in `directory_or_address` mode in three more places (#498): the agent's Add follower, Raise a ticket
for someone else, and the portal's Copy someone on updates (through /portal/people?outside_address=1). Each keeps its own rules;
a picked object id is fetched again on the server and the person's mail address is what is used."""

import pytest
from sqlmodel import select

from app.followers import MAX_EXTERNAL_FOLLOWERS, followers_of
from app.models import Ticket, TicketSource, UserRole
from app.never_follow import add_listed
from tests.conftest import create_team, login_as, set_role
from tests.test_followers import agent_for, follower_emails, make_ticket
from tests.test_portal_mailbox import directory, raw_user  # noqa: F401  (a fixture and a helper)
from tests.test_raising import desk, last_ticket, raise_it

OID = "22222222-aaaa-bbbb-cccc-000000000001"


@pytest.fixture
def jane(directory):
    directory[OID] = raw_user(OID, "Jane Friend", "jane.friend@example.com")
    return OID


# ---- Agent: Add follower ----------------------------------------------------------------------------------------------------


def agent_ticket(client, db_session):
    team = create_team(db_session, "Service Desk")
    ticket = make_ticket(db_session, team.id)
    agent_for(client, db_session, team)
    return ticket


def add(client, ticket, **data):
    return client.post(f"/tickets/{ticket.number}/followers", data=data)


def test_the_follower_box_uses_the_picker_with_a_plain_email_field(client, db_session):
    ticket = agent_ticket(client, db_session)
    page = client.get(f"/tickets/{ticket.number}").text
    assert 'data-pp-mode="directory_or_address"' in page and 'name="follower_object_id"' in page
    assert 'type="email"' in page and 'name="email"' in page and "people-picker.js" in page


def test_a_picked_directory_person_is_added_by_their_directory_address(client, db_session, jane):
    ticket = agent_ticket(client, db_session)
    # The text field says something else: the address the server fetched is the one used.
    assert add(client, ticket, email="somebody-else@example.com", follower_object_id=jane).status_code == 200
    assert follower_emails(db_session, ticket) == ["jane.friend@example.com"]


def test_use_address_adds_an_outside_address(client, db_session, directory):
    ticket = agent_ticket(client, db_session)
    assert add(client, ticket, email="  Outside@Partner.ORG ", follower_object_id="").status_code == 200
    assert follower_emails(db_session, ticket) == ["outside@partner.org"]


def test_the_plain_field_works_without_javascript(client, db_session):
    ticket = agent_ticket(client, db_session)
    assert add(client, ticket, email="boss@example.org").status_code == 200
    assert follower_emails(db_session, ticket) == ["boss@example.org"]


def test_a_tampered_object_id_adds_nobody(client, db_session, jane):
    ticket = agent_ticket(client, db_session)
    for bad in ("not-in-the-directory", jane + "x", "local-999999", "jane.friend@example.com"):
        assert add(client, ticket, email="a@example.org", follower_object_id=bad).status_code == 400, bad
    assert follower_emails(db_session, ticket) == []


def test_the_follower_rules_still_apply_to_a_picked_person(client, db_session, jane):
    ticket = agent_ticket(client, db_session)
    add_listed(db_session, "jane.friend@example.com", "", "admin@example.com")
    db_session.commit()
    assert add(client, ticket, email="", follower_object_id=jane).status_code == 400
    assert follower_emails(db_session, ticket) == []
    for number in range(MAX_EXTERNAL_FOLLOWERS):
        assert add(client, ticket, email=f"p{number}@x.org").status_code == 200
    assert add(client, ticket, email="one-too-many@x.org").status_code == 400


def test_an_empty_post_adds_nobody(client, db_session):
    ticket = agent_ticket(client, db_session)
    assert add(client, ticket, email="", follower_object_id="").status_code == 400


# ---- Raise a ticket for someone else ----------------------------------------------------------------------------------------


def test_the_raise_form_uses_the_picker_for_agents_only(client, db_session):
    login_as(client, "jo@example.com")
    assert "for_object_id" not in client.get("/portal/new").text
    client.post("/auth/logout")
    desk(client, db_session)
    page = client.get("/portal/new").text
    assert 'name="for_object_id"' in page and 'name="for_email"' in page and 'data-pp-mode="directory_or_address"' in page


def test_a_picked_person_becomes_the_requester_by_their_directory_address(client, db_session, jane):
    desk(client, db_session)
    response = raise_it(client, for_email="typo@example.com", for_object_id=jane)
    assert response.status_code == 204
    ticket = last_ticket(db_session)
    assert (ticket.source, ticket.requester_email) == (TicketSource.AGENT, "jane.friend@example.com")


def test_use_address_and_the_plain_field_still_raise_for_an_outside_address(client, db_session, directory):
    desk(client, db_session)
    assert raise_it(client, for_email=" Walk.In@Example.com ", for_object_id="").status_code == 204
    assert last_ticket(db_session).requester_email == "walk.in@example.com"


def test_a_tampered_object_id_raises_nothing(client, db_session, jane):
    desk(client, db_session)
    for bad in ("not-in-the-directory", jane + "x", "local-999999"):
        assert raise_it(client, for_email="a@example.com", for_object_id=bad).status_code == 400, bad
    assert db_session.exec(select(Ticket)).all() == []


def test_a_non_agent_cannot_raise_for_someone_by_object_id(client, db_session, jane):
    login_as(client, "jo@example.com")
    assert raise_it(client, for_object_id=jane).status_code == 400
    assert raise_it(client, for_email="x@example.com", for_object_id=jane).status_code == 400
    assert db_session.exec(select(Ticket)).all() == []


# ---- Portal: Copy someone on updates ----------------------------------------------------------------------------------------


def own_ticket(client, db_session, email="me@example.com"):
    ticket = make_ticket(db_session, requester=email)
    login_as(client, email)
    return ticket


def copy(client, ticket, **data):
    return client.post(f"/portal/{ticket.number}/followers", data=data)


def test_the_portal_form_uses_the_picker_against_portal_people(client, db_session):
    ticket = own_ticket(client, db_session)
    page = client.get(f"/portal/{ticket.number}").text
    assert 'hx-get="/portal/people?outside_address=1"' in page and 'name="follower_object_id"' in page
    assert 'name="email"' in page and "people-picker.js" in page


def test_portal_people_offers_use_address_only_when_asked_and_keeps_the_mailbox_rules(client, db_session, directory, monkeypatch):
    from app.config import settings

    login_as(client, "me@example.com")
    directory["o1"] = raw_user("o1", "Jane Friend", "jane@example.com")
    monkeypatch.setattr(settings, "graph_shared_mailbox", "blocked@example.com")
    directory["bl"] = raw_user("bl", "Blocked Person", "blocked@example.com")
    plain = client.get("/portal/people", params={"q": "someone@outside.com"}).text
    assert "Use someone@outside.com" not in plain
    assert 'data-oid="bl"' not in client.get("/portal/people", params={"q": "blocked"}).text  # the mailbox forms' blocklist
    outside = client.get("/portal/people", params={"q": "someone@outside.com", "outside_address": 1}).text
    assert "Use someone@outside.com" in outside and 'data-address="someone@outside.com"' in outside
    listed = client.get("/portal/people", params={"q": "jane@example.com", "outside_address": 1}).text
    assert 'data-oid="o1"' in listed and "Use jane@example.com" not in listed
    assert 'data-oid="bl"' in client.get("/portal/people", params={"q": "blocked", "outside_address": 1}).text


def test_a_requester_copies_a_picked_person_by_their_directory_address(client, db_session, jane):
    ticket = own_ticket(client, db_session)
    assert copy(client, ticket, email="other@example.com", follower_object_id=jane).status_code == 200
    assert follower_emails(db_session, ticket) == ["jane.friend@example.com"]


def test_a_requester_copies_an_outside_address_and_the_plain_field_works(client, db_session, directory):
    ticket = own_ticket(client, db_session)
    assert copy(client, ticket, email="Outside@Partner.org").status_code == 200
    assert copy(client, ticket, email="again@partner.org", follower_object_id="").status_code == 200
    assert follower_emails(db_session, ticket) == ["outside@partner.org", "again@partner.org"]


def test_a_tampered_object_id_copies_nobody_on_the_portal(client, db_session, jane):
    ticket = own_ticket(client, db_session)
    for bad in ("not-in-the-directory", jane + "x", "local-999999"):
        assert copy(client, ticket, email="a@example.org", follower_object_id=bad).status_code == 400, bad
    assert follower_emails(db_session, ticket) == []


def test_the_portal_rules_still_apply(client, db_session, jane):
    ticket = own_ticket(client, db_session)
    add_listed(db_session, "jane.friend@example.com", "", "admin@example.com")
    db_session.commit()
    assert copy(client, ticket, follower_object_id=jane).status_code == 400
    for number in range(MAX_EXTERNAL_FOLLOWERS):
        assert copy(client, ticket, email=f"p{number}@x.org").status_code == 200
    assert copy(client, ticket, email="one-too-many@x.org").status_code == 400
    other = make_ticket(db_session, requester="someone-else@example.com")
    assert copy(client, other, email="x@example.org").status_code == 404
