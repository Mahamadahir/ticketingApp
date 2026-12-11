"""The Set up mailbox change card finds the requester in the directory when their account has no object id (#515).

An account made by "Change the end user" or by email intake for someone who never signed in has no `entra_object_id`; with Graph on
the card used to say "no mailbox" without asking the directory. The real Graph lookup is proved only on staging."""

import pytest
from sqlmodel import select

from app import agent_mailbox
from app.models import User
from app.settings_store import MAILBOX_TARGET_BLOCKLIST, set_setting
from tests.test_agent_mailbox import (  # noqa: F401  (fixtures)
    JANE, REQUESTER, changes_of, fake_exchange, nothing_made, setup, world,
)
from tests.test_portal_mailbox import directory, raw_user  # noqa: F401  (a fixture: Graph on, a directory the test fills in)
from tests.test_resolution import dev_mail  # noqa: F401

CARD = "/tickets/{}?action=mailbox&kind=forwarding"


def graph_world(directory, world):
    """Graph on; Alex's account (no object id, never signed in) is in the directory under a different name, and so is Jane."""
    directory["a1"] = raw_user("a1", "Alexandra Owner", REQUESTER)
    directory["j1"] = raw_user("j1", "Jane Friend", JANE)
    assert world.alex.entra_object_id is None


def test_an_account_with_no_object_id_is_found_in_the_directory_and_the_set_up_works(client, db_session, world, directory):
    graph_world(directory, world)
    card = client.get(CARD.format(world.ticket.number)).text
    assert "no mailbox in the directory" not in card and 'id="mb-form"' in card and "Alexandra Owner" in card
    assert setup(client, world, target_object_id="j1").status_code == 200
    (change,) = changes_of(db_session, world.ticket)
    assert (change.owner_address, change.target_address) == (REQUESTER, JANE)
    db_session.expire_all()
    assert db_session.get(User, world.alex.id).entra_object_id is None  # read-only: sign-in stores the id, not this


def test_a_requester_with_no_account_at_all_is_found_in_the_directory(client, db_session, world, directory):
    from tests.test_mailbox_changes import request_ticket

    graph_world(directory, world)
    directory["n1"] = raw_user("n1", "Nora New", "nora@example.com")
    ticket = request_ticket(db_session, world.team, requester="nora@example.com")
    assert db_session.exec(select(User).where(User.email == "nora@example.com")).first() is None
    card = client.get(CARD.format(ticket.number)).text
    assert 'id="mb-form"' in card and "Nora New" in card


@pytest.mark.parametrize("extra", [None, {"enabled": False}, {"kind": "Guest"}])
def test_not_in_the_directory_or_disabled_or_a_guest_gets_the_no_mailbox_card(client, db_session, world, directory, extra):
    graph_world(directory, world)
    del directory["a1"]
    if extra is not None:
        directory["a1"] = raw_user("a1", "Alexandra Owner", REQUESTER, **extra)
    card = client.get(CARD.format(world.ticket.number)).text
    assert agent_mailbox.NO_MAILBOX in card and 'id="mb-form"' not in card
    response = setup(client, world, target_object_id="j1")
    assert response.status_code == 400 and "no mailbox in the directory" in response.text and nothing_made(db_session, world.ticket)


def test_a_directory_failure_says_so_and_is_not_no_mailbox(client, db_session, world, directory, monkeypatch):
    graph_world(directory, world)

    def broken(text, limit=25):
        raise RuntimeError("graph down")

    monkeypatch.setattr("app.graph_client.graph_client.search_users", broken)
    card = client.get(CARD.format(world.ticket.number)).text
    assert agent_mailbox.DIRECTORY_DOWN in card and "no mailbox in the directory" not in card and "graph down" not in card
    response = setup(client, world, target_object_id="j1")
    assert response.status_code == 400 and agent_mailbox.DIRECTORY_DOWN in response.text
    assert "no mailbox in the directory" not in response.text and nothing_made(db_session, world.ticket)


def test_the_block_list_still_applies_to_a_requester_found_in_the_directory(client, db_session, world, directory):
    graph_world(directory, world)
    set_setting(db_session, MAILBOX_TARGET_BLOCKLIST, REQUESTER)
    db_session.commit()
    assert agent_mailbox.NO_MAILBOX in client.get(CARD.format(world.ticket.number)).text
    assert setup(client, world, target_object_id="j1").status_code == 400 and nothing_made(db_session, world.ticket)


def test_a_directory_failure_gives_the_same_message_for_an_account_that_has_an_object_id(client, db_session, world, directory, monkeypatch):
    graph_world(directory, world)
    world.alex.entra_object_id = "a1"
    db_session.add(world.alex)
    db_session.commit()

    def broken(oid):
        raise RuntimeError("graph down")

    monkeypatch.setattr("app.graph_client.graph_client.get_user", broken)
    card = client.get(CARD.format(world.ticket.number)).text
    assert agent_mailbox.DIRECTORY_DOWN in card and "no mailbox in the directory" not in card
