"""Setting up, cancelling and stopping a mailbox change from the Teams bot (#454; tracker #305). Every request here goes through the bot's
endpoint as a signed activity (a message, or the press of a card button), with Exchange the FakeExecutor and the people picker's directory
the local users. The rules themselves (checks, refusals, approvals, notices) are the portal's and are tested in tests/test_portal_mailbox.py,
tests/test_mailbox_access.py and tests/test_mailbox_on_behalf.py; what is tested here is that Teams reaches the same ones, and the conversation."""

import json
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest
from sqlmodel import select

from app import mailbox_changes, rate_limit, teams
from app.approval_groups import add_member
from app.config import settings
from app.mailbox_executor import FakeExecutor, set_executor
from app.models import (
    AuditLog, MailboxChange, Message, Ticket, TeamsIntake, TeamsPost, TicketApproval, TicketSource, TicketStatus, User, UserRole,
)
from app.portal_mailbox import rows_for, submit_rows
from app.request_types import TypeDefaults, create_request_type
from app.settings_store import DEFAULT_TIME_ZONE, MAILBOX_CHANGE_MAX_DAYS, TEAMS_MAX_PER_PERSON_HOUR, set_setting
from tests.conftest import create_category, create_team
from tests.test_portal_mailbox import later
from tests.test_request_types import group_of
from tests.test_teams_bot import activity, bot, connector, make_user, metadata, post, public, token  # noqa: F401  (fixtures)
from tests.test_teams_intake import ann, card_buttons, card_of, replies, say, last_text  # noqa: F401

OID = "aaaaaaaa-0000-0000-0000-000000000001"  # Ann, who sets things up
JANE_OID = "cccccccc-0000-0000-0000-000000000003"
BEE_OID = "dddddddd-0000-0000-0000-000000000004"
GUEST_OID = "eeeeeeee-0000-0000-0000-000000000005"
BEE = "bee@example.com"

_ids = iter(range(1, 100_000))


@pytest.fixture(autouse=True)
def isolate(db_session, monkeypatch):
    monkeypatch.setattr(settings, "teams_new_ticket_enabled", False)
    monkeypatch.setattr(settings, "graph_shared_mailbox", "itsupport@example.com")
    rate_limit.TEAMS_PERSON.reset()
    rate_limit.TEAMS_PERSON_NOTICE.reset()
    set_setting(db_session, DEFAULT_TIME_ZONE, "UTC")
    db_session.commit()
    set_executor(FakeExecutor())
    yield
    set_executor(None)


@pytest.fixture
def world(db_session, ann):
    """Types for forwarding and for Full access, each with an approval group (so "Someone else's" is offered); Jane and Bee have accounts."""
    team = create_team(db_session, "Service Desk")
    category = create_category(db_session, team, "Mailbox")
    group = group_of(db_session, "Mailbox access approvers", ("it1@example.com", "it2@example.com"))
    defaults = TypeDefaults(team.id, category.id)
    forwarding = create_request_type(db_session, "Forward my mail", "", group.id, 51, defaults=defaults, mailbox_action="forwarding", any_one_approver=True)
    access = create_request_type(db_session, "Mailbox access", "", group.id, 52, defaults=defaults, mailbox_action="full_access", any_one_approver=True)
    jane = make_user(db_session, "jane@example.com", JANE_OID, "Jane Friend")
    bee = make_user(db_session, BEE, BEE_OID, "Bee Owner")
    db_session.commit()
    for row in (forwarding, access):
        db_session.refresh(row)
    return SimpleNamespace(forwarding=forwarding, access=access, jane=jane, bee=bee, ann=ann)


def invoke(public, verb, data=None, oid=OID, id=None):
    """The press of a button: the verb and data Teams sends back (the card's data, with the card's inputs merged in)."""
    body = activity(
        "invoke", oid=oid, id=id or f"mb-{next(_ids)}", name="adaptiveCard/action",
        value={"action": {"type": "Action.Execute", "verb": verb, "data": data or {}}, "trigger": "manual"},
    )
    response = post(public, body, token())
    assert response.status_code == 200
    return response.json()


def form_data(kind="forwarding", whose="mine", **over):
    end_date, end_time = later(30)
    data = {
        "k": kind, "w": whose, "people": JANE_OID, "what": "full_access", "start_mode": "now", "start_date": "", "start_time": "09:00",
        "end_date": end_date, "end_time": end_time,
    }
    data.update(over)
    return data


def submit(public, kind="forwarding", whose="mine", oid=OID, **over):
    return invoke(public, "mailbox.submit", form_data(kind, whose, **over), oid=oid)


def confirm(public, kind="access", whose="mine", understand="1", **over):
    return invoke(public, "mailbox.confirm", {**form_data(kind, whose, **over), "understand": understand})


def card_text(answer):
    return json.dumps(answer["value"])


def input_of(answer, id):
    found = []

    def walk(node):
        if isinstance(node, dict):
            if node.get("id") == id and str(node.get("type", "")).startswith("Input."):
                found.append(node)
            for value in node.values():
                walk(value)
        elif isinstance(node, list):
            for value in node:
                walk(value)

    walk(answer["value"])
    return found[0] if found else None


def buttons_of(answer):
    return card_buttons(answer["value"])


def changes(db_session):
    db_session.expire_all()
    return db_session.exec(select(MailboxChange).order_by(MailboxChange.id)).all()


def the_tickets(db_session):
    db_session.expire_all()
    return db_session.exec(select(Ticket).order_by(Ticket.id)).all()


def run_worker(db_session, at=None):
    mailbox_changes.run_mailbox_changes(db_session, at)
    db_session.commit()


# ---- Starting ----------------------------------------------------------------------------------------------


def test_the_word_mailbox_shows_the_first_card_with_every_kind_on_offer(public, connector, db_session, world):
    say(public, "Mailbox")

    card = card_of(connector)
    assert [b for b in card_buttons(card)] == ["Forward my mail", "Give someone access to my mailbox", "Someone else's mailbox"]
    assert the_tickets(db_session) == []  # nothing was raised
    assert db_session.exec(select(TeamsIntake)).one().outcome == "ignored_mailbox_menu"


@pytest.mark.parametrize("words", ["forward", "FORWARD MY MAIL!", " mail forwarding. ", "set up a mailbox change"])
def test_the_other_words_start_it_too(public, connector, db_session, world, words):
    say(public, words)
    assert "Forward my mail" in card_buttons(card_of(connector))
    assert the_tickets(db_session) == []


def test_an_ordinary_message_still_raises_a_ticket(public, connector, db_session, world):
    say(public, "My mailbox is full and I cannot send anything")
    [ticket] = the_tickets(db_session)
    assert ticket.source == TicketSource.TEAMS and ticket.request_type_id is None


def test_a_message_sent_twice_shows_the_card_once(public, connector, db_session, world):
    say(public, "mailbox", id="same")
    say(public, "mailbox", id="same")
    assert len(replies(connector)) == 1


def test_the_welcome_has_a_button_while_mailbox_changes_are_on_offer(public, connector, db_session, world):
    say(public, "help")
    assert "Set up a mailbox change" in card_buttons(card_of(connector))

    answer = invoke(public, "mailbox.menu")
    assert "Forward my mail" in buttons_of(answer)


def test_with_no_mailbox_request_type_on_offer_the_bot_says_it_is_not_available(public, connector, db_session, ann):
    say(public, "set up a mailbox change")
    assert "not available" in last_text(connector) and "IT Support" in last_text(connector)
    assert the_tickets(db_session) == []
    say(public, "help")
    kind, _ = replies(connector)[-1]
    assert kind == "text"  # the welcome is plain words, with no button
    assert invoke(public, "mailbox.menu")["type"] == "application/vnd.microsoft.activity.message"


def test_a_bare_word_that_could_be_a_problem_report_is_an_ordinary_message_while_it_is_not_on_offer(public, connector, db_session, ann):
    say(public, "forward")
    [ticket] = the_tickets(db_session)
    assert ticket.source == TicketSource.TEAMS and ticket.subject == "forward"


def test_with_the_executor_off_it_is_not_available(public, connector, db_session, world):
    set_executor(None)
    say(public, "mailbox change")
    assert "not available" in last_text(connector)
    assert the_tickets(db_session) == []
    assert invoke(public, "mailbox.start", {"k": "forwarding", "w": "mine"})["type"] == "application/vnd.microsoft.activity.message"


def test_someone_elses_mailbox_is_offered_only_when_a_type_has_an_approval_group(public, connector, db_session, world):
    world.forwarding.approval_group_id = None
    world.access.approval_group_id = None
    db_session.add(world.forwarding)
    db_session.add(world.access)
    db_session.commit()
    say(public, "mailbox")
    assert list(card_buttons(card_of(connector))) == ["Forward my mail", "Give someone access to my mailbox"]
    assert invoke(public, "mailbox.start", {"k": "other"})["type"] == "application/vnd.microsoft.activity.message"
    assert invoke(public, "mailbox.start", {"k": "forwarding", "w": "other"})["type"] == "application/vnd.microsoft.activity.message"


def test_someone_elses_mailbox_asks_which_kind(public, db_session, world):
    answer = invoke(public, "mailbox.start", {"k": "other"})
    assert list(buttons_of(answer)) == ["Forward their mail", "Give access to their mailbox", "Back"]
    assert buttons_of(answer)["Forward their mail"]["data"] == {"k": "forwarding", "w": "other"}


# ---- The form -----------------------------------------------------------------------------------------------


def test_the_forwarding_form_has_the_portals_fields_and_the_people_picker(public, db_session, world):
    answer = invoke(public, "mailbox.start", {"k": "forwarding", "w": "mine"})
    card = answer["value"]

    assert card["version"] == "1.5"
    people = input_of(answer, "people")
    assert people["isMultiSelect"] is True and people["choices.data"] == {"type": "Data.Query", "dataset": "graph.microsoft.com/users"}
    assert [input_of(answer, i)["type"] for i in ("start_mode", "start_date", "start_time", "end_date", "end_time")] == [
        "Input.ChoiceSet", "Input.Date", "Input.ChoiceSet", "Input.Date", "Input.ChoiceSet",
    ]
    assert len(input_of(answer, "start_time")["choices"]) == 96 and input_of(answer, "what") is None and input_of(answer, "owner") is None
    assert "UTC" in card_text(answer) and "at most 365 days" in card_text(answer)
    assert buttons_of(answer)["Set it up"]["data"] == {"k": "forwarding", "w": "mine"}


def test_the_access_form_asks_what_they_can_do_and_someone_elses_asks_whose_mailbox(public, db_session, world):
    mine = invoke(public, "mailbox.start", {"k": "access", "w": "mine"})
    other = invoke(public, "mailbox.start", {"k": "access", "w": "other"})
    assert [c["value"] for c in input_of(mine, "what")["choices"]] == ["full_access", "send_as", "both"]
    assert input_of(mine, "owner") is None and input_of(other, "owner")["isMultiSelect"] is False
    assert "Continue" in buttons_of(mine)


# ---- Forwarding my own mail ---------------------------------------------------------------------------------


def test_forwarding_my_mail_raises_what_the_portal_raises(public, db_session, world):
    answer = submit(public)

    [ticket] = the_tickets(db_session)
    [change] = changes(db_session)
    assert ticket.source == TicketSource.TEAMS and ticket.requester_email == "ann@example.com"
    assert ticket.request_type_id == world.forwarding.id and ticket.subject == "Forward my mail to Jane Friend"
    assert (change.kind, change.owner_address, change.target_address, change.state) == ("forwarding", "ann@example.com", "jane@example.com", "scheduled")
    # the portal's own path, for the same input, makes the same request
    other = make_user(db_session, "carl@example.com", "ffffffff-0000-0000-0000-000000000006", "Carl Cole")
    portal_rows = rows_for(
        world.forwarding, [(JANE_OID, "")], start_mode="now", end_date=form_data()["end_date"], end_time=form_data()["end_time"], start_time="09:00",
    )
    portal_ticket = submit_rows(db_session, other, world.forwarding, portal_rows)[0]
    db_session.commit()
    [_, portal_change] = changes(db_session)
    assert (portal_ticket.subject, portal_ticket.status, portal_ticket.type) == (ticket.subject, ticket.status, ticket.type)
    assert (portal_change.kind, portal_change.state, portal_change.keep_copy) == (change.kind, change.state, change.keep_copy)
    assert abs((portal_change.ends_at - change.ends_at).total_seconds()) < 5
    # the answer
    assert answer["type"] == "application/vnd.microsoft.card.adaptive"
    text = card_text(answer)
    assert ticket.reference in text and "Forwarded to" in text and "Jane Friend" in text and "This will start at" in text
    assert "Cancel this request" not in buttons_of(answer) and "Stop now" not in buttons_of(answer)  # Now: it starts at the next run, as in the portal
    later_answer = submit(public, people=BEE_OID, **later_start())
    assert "Cancel this request" in buttons_of(later_answer) and "Stop now" not in buttons_of(later_answer)


def test_the_request_is_a_teams_one_audited_and_counted(public, db_session, world):
    submit(public)
    [ticket] = the_tickets(db_session)
    assert ticket.source == TicketSource.TEAMS
    first = db_session.exec(select(Message).where(Message.ticket_id == ticket.id).order_by(Message.id)).first()
    assert first.channel == "teams"
    audits = db_session.exec(select(AuditLog).where(AuditLog.action == "raised")).all()
    assert [(a.actor_email, a.detail) for a in audits] == [("ann@example.com", "teams")]
    [claim] = db_session.exec(select(TeamsIntake)).all()
    assert (claim.outcome, claim.ticket_id) == ("ticket_created", ticket.id)


def test_several_people_make_one_request_with_a_change_for_each(public, db_session, world):
    submit(public, people=f"{JANE_OID},{BEE_OID}")
    [ticket] = the_tickets(db_session)
    assert sorted(c.target_address for c in changes(db_session)) == [BEE, "jane@example.com"]


# ---- Refusals come back on the same card ----------------------------------------------------------------------


def test_a_refusal_comes_back_on_the_form_with_what_was_typed_kept(public, db_session, world):
    answer = submit(public, start_mode="later", start_date="2020-01-01", start_time="10:15")

    assert answer["type"] == "application/vnd.microsoft.card.adaptive"
    assert "already passed" in card_text(answer)
    assert input_of(answer, "start_mode")["value"] == "later" and input_of(answer, "start_date")["value"] == "2020-01-01"
    assert input_of(answer, "start_time")["value"] == "10:15"
    people = input_of(answer, "people")
    assert people["value"] == JANE_OID and people["choices"] == [{"title": "Jane Friend", "value": JANE_OID}]
    assert the_tickets(db_session) == [] and changes(db_session) == []


def test_an_end_beyond_the_cap_a_missing_end_and_an_odd_time_are_refused(public, db_session, world):
    set_setting(db_session, MAILBOX_CHANGE_MAX_DAYS, "1")
    db_session.commit()
    assert "at most 1 days" in card_text(submit(public))
    assert "end date" in card_text(submit(public, end_date=""))
    assert "15" in card_text(submit(public, end_time="10:07"))
    assert the_tickets(db_session) == []


def test_a_person_the_portal_refuses_is_refused_and_forgotten(public, db_session, world):
    guest = User(email="guest@partner.example", display_name="Gus Guest", entra_object_id=GUEST_OID, is_active=False)
    db_session.add(guest)
    db_session.commit()

    answer = submit(public, people=GUEST_OID)
    assert "switched off" in card_text(answer) and input_of(answer, "people")["choices"][0]["value"] == "none"

    answer = submit(public, people="not-a-person")
    assert "could not be found" in card_text(answer)
    answer = submit(public, people="")
    assert "Choose who" in card_text(answer)
    assert the_tickets(db_session) == []


def test_yourself_is_refused_and_a_refused_person_among_several_is_forgotten(public, db_session, world):
    assert "yourself" in card_text(submit(public, people=OID))

    answer = submit(public, people=f"{JANE_OID},{OID}")
    assert "Person 2" in card_text(answer)
    assert input_of(answer, "people")["value"] == JANE_OID  # Jane is kept, the refused row is not


def test_too_many_people_are_refused(public, db_session, world):
    people = ",".join(f"00000000-0000-0000-0000-{i:012d}" for i in range(12))
    assert "at most 10 people" in card_text(submit(public, people=people))


def test_an_overlap_and_a_loop_are_refused_like_the_portal(public, db_session, world):
    submit(public)
    assert "already being forwarded" in card_text(submit(public))
    # Jane forwarding Ann's mail back to Ann would loop
    answer = submit(public, oid=JANE_OID, people=OID)
    assert "loop" in card_text(answer)
    assert len(changes(db_session)) == 1


def test_a_form_for_a_kind_that_is_not_offered_does_nothing(public, db_session, world):
    answer = invoke(public, "mailbox.submit", form_data("nonsense"))
    assert answer["type"] == "application/vnd.microsoft.activity.message"
    assert the_tickets(db_session) == []


# ---- Full access and Send As: the warning ----------------------------------------------------------------------


def test_access_gives_the_warning_card_and_raises_nothing(public, db_session, world):
    answer = submit(public, "access", what="both")

    text = card_text(answer)
    assert "Jane Friend will be able to read all mail already in your mailbox." in text
    assert "send email that appears to come from you" in text
    toggle = input_of(answer, "understand")
    assert toggle["title"] == "I understand" and toggle["isRequired"] is True
    assert set(buttons_of(answer)) == {"Confirm", "Change something"}
    assert the_tickets(db_session) == [] and changes(db_session) == []


def test_confirm_without_the_tick_is_refused_by_the_server(public, db_session, world):
    for value in ("0", "", "on", "true"):
        answer = confirm(public, understand=value)
        assert "Tick" in card_text(answer) and "Confirm" in buttons_of(answer)
    answer = invoke(public, "mailbox.confirm", form_data("access"))  # no tick field at all
    assert "Tick" in card_text(answer)
    assert the_tickets(db_session) == [] and changes(db_session) == []


def test_confirm_with_the_tick_raises_the_request(public, db_session, world):
    answer = confirm(public, what="full_access")

    [ticket] = the_tickets(db_session)
    [change] = changes(db_session)
    assert ticket.request_type_id == world.access.id and ticket.source == TicketSource.TEAMS
    assert (change.kind, change.owner_address, change.target_address) == ("full_access", "ann@example.com", "jane@example.com")
    assert ticket.reference in card_text(answer) and "Cancel this request" not in buttons_of(answer)  # it starts now: nothing to cancel


def test_both_kinds_make_two_changes_on_one_request(public, db_session, world):
    confirm(public, what="both")
    assert len(the_tickets(db_session)) == 1
    assert sorted(c.kind for c in changes(db_session)) == ["full_access", "send_as"]


def test_the_submit_press_never_confirms_even_with_the_tick_in_it(public, db_session, world):
    answer = submit(public, "access", understand="1")
    assert "Confirm" in buttons_of(answer) and the_tickets(db_session) == []


def test_changing_something_returns_to_the_form_as_typed(public, db_session, world):
    warning = submit(public, "access", what="send_as")
    back = invoke(public, "mailbox.back", buttons_of(warning)["Change something"]["data"])
    assert input_of(back, "what")["value"] == "send_as" and input_of(back, "people")["value"] == JANE_OID
    assert the_tickets(db_session) == []


def test_a_refusal_for_another_reason_comes_before_the_warning(public, db_session, world):
    answer = submit(public, "access", start_mode="later", start_date="2020-01-01")
    assert "already passed" in card_text(answer) and "Confirm" not in buttons_of(answer)


# ---- Someone else's mailbox -----------------------------------------------------------------------------------


def test_someone_elses_mailbox_waits_for_approval_like_the_portal(public, db_session, world):
    answer = submit(public, "forwarding", "other", owner=BEE_OID, people="")

    [ticket] = the_tickets(db_session)
    [change] = changes(db_session)
    assert ticket.status == TicketStatus.AWAITING_APPROVAL and ticket.source == TicketSource.TEAMS
    assert (change.owner_address, change.target_address) == (BEE, "ann@example.com")  # no person picked: the requester gets it
    text = card_text(answer)
    assert "Waiting for approval" in text and "Bee Owner" in text
    assert db_session.exec(select(TicketApproval).where(TicketApproval.ticket_id == ticket.id)).one() is not None
    assert "Cancel this request" not in buttons_of(answer)  # waiting for approval: withdraw it in the portal


def test_someone_elses_access_asks_for_the_warning_with_the_owners_name(public, db_session, world):
    answer = submit(public, "access", "other", owner=BEE_OID, people="")
    assert "You will be able to read all mail already in Bee Owner's mailbox" in card_text(answer)
    assert the_tickets(db_session) == []
    confirm(public, "access", "other", owner=BEE_OID, people="")
    assert [c.kind for c in changes(db_session)] == ["full_access"]


def test_the_owner_placeholder_is_no_owner(public, db_session, world):
    assert "Choose whose mailbox" in card_text(submit(public, "forwarding", "other", owner="none", people=""))


def test_the_owner_must_be_chosen_and_must_not_be_the_person_it_goes_to(public, db_session, world):
    assert "Choose whose mailbox" in card_text(submit(public, "forwarding", "other", owner="", people=""))
    answer = submit(public, "forwarding", "other", owner=BEE_OID, people=BEE_OID)
    assert "cannot go to the person whose mailbox it is" in card_text(answer)
    answer = submit(public, "forwarding", "other", owner="not-a-person", people="")
    assert input_of(answer, "owner")["choices"][0]["value"] == "none"  # a refused owner is forgotten


# ---- Cancel ----------------------------------------------------------------------------------------------------


def later_start(hours=3):
    moment = (datetime.now(timezone.utc) + timedelta(hours=hours)).replace(second=0, microsecond=0)
    moment += timedelta(minutes=(15 - moment.minute % 15) % 15)
    return {"start_mode": "later", "start_date": f"{moment:%Y-%m-%d}", "start_time": f"{moment:%H:%M}"}


def test_cancel_before_the_start_cancels_the_request_and_replaces_the_card(public, db_session, world):
    answer = submit(public, **later_start())
    press = buttons_of(answer)["Cancel this request"]
    assert press["data"] == {"t": the_tickets(db_session)[0].number}

    result = invoke(public, press["verb"], press["data"])

    assert "Cancelled" in card_text(result) and "Cancel this request" not in buttons_of(result)
    assert [c.state for c in changes(db_session)] == ["cancelled"]
    assert the_tickets(db_session)[0].status == TicketStatus.RESOLVED


def test_a_second_cancel_press_changes_nothing_and_says_so(public, db_session, world):
    press = buttons_of(submit(public, **later_start()))["Cancel this request"]
    invoke(public, press["verb"], press["data"])
    again = invoke(public, press["verb"], press["data"])
    assert "already started or ended" in card_text(again) and "Cancel this request" not in buttons_of(again)
    assert [c.state for c in changes(db_session)] == ["cancelled"]


def test_cancel_once_the_change_is_on_says_it_has_started_and_offers_stop(public, db_session, world):
    press = buttons_of(submit(public, **later_start()))["Cancel this request"]
    run_worker(db_session, datetime.now(timezone.utc) + timedelta(hours=4))
    assert [c.state for c in changes(db_session)] == ["active"]

    answer = invoke(public, press["verb"], press["data"])

    assert "already started" in card_text(answer) and "Stop now" in buttons_of(answer) and "Cancel this request" not in buttons_of(answer)
    assert [c.state for c in changes(db_session)] == ["active"]


def test_cancel_and_stop_are_refused_for_anyone_but_the_requester(public, db_session, world):
    press = buttons_of(submit(public, **later_start()))["Cancel this request"]
    stranger = invoke(public, press["verb"], press["data"], oid=JANE_OID)
    assert stranger["type"] == "application/vnd.microsoft.activity.message" and "not one of yours" in stranger["value"]
    stop = invoke(public, "mailbox.stop", press["data"], oid=BEE_OID)
    assert "not one of yours" in stop["value"]
    assert [c.state for c in changes(db_session)] == ["scheduled"]


def test_a_forged_ticket_number_does_nothing(public, db_session, world):
    submit(public, **later_start())
    for number in (999999, 0, -1, "1", None, True):
        answer = invoke(public, "mailbox.cancel", {"t": number})
        assert answer["type"] == "application/vnd.microsoft.activity.message"
    # a ticket that is the person's but has no mailbox change
    say(public, "new: My printer is jammed")
    plain = the_tickets(db_session)[-1]
    assert "not one of yours" in invoke(public, "mailbox.cancel", {"t": plain.number})["value"]
    assert [c.state for c in changes(db_session)] == ["scheduled"]


# ---- Stop now -------------------------------------------------------------------------------------------------


def started(public, db_session, **over):
    """A change that is on: raised from Teams, then the worker's run."""
    submit(public, **over)
    run_worker(db_session, datetime.now(timezone.utc) + timedelta(minutes=1))
    return the_tickets(db_session)[0]


def test_stop_now_ends_it_and_the_worker_removes_it(public, db_session, world):
    ticket = started(public, db_session)
    assert [c.state for c in changes(db_session)] == ["active"]

    result = invoke(public, "mailbox.stop", {"t": ticket.number})

    assert "Stopping now" in card_text(result) and not buttons_of(result)
    [change] = changes(db_session)
    assert change.ends_at <= datetime.now(timezone.utc).replace(tzinfo=change.ends_at.tzinfo)
    run_worker(db_session, datetime.now(timezone.utc) + timedelta(minutes=2))
    assert [c.state for c in changes(db_session)] == ["ended"]


def test_a_second_stop_press_says_it_is_already_being_stopped(public, db_session, world):
    ticket = started(public, db_session)
    invoke(public, "mailbox.stop", {"t": ticket.number})
    again = invoke(public, "mailbox.stop", {"t": ticket.number})
    assert "already being stopped" in card_text(again) and not buttons_of(again)
    assert len(db_session.exec(select(AuditLog).where(AuditLog.action == "stop_now")).all()) == 1


def test_stop_before_the_start_and_after_the_end_is_refused_and_the_card_updated(public, db_session, world):
    answer = submit(public, **later_start())
    ticket = the_tickets(db_session)[0]
    early = invoke(public, "mailbox.stop", {"t": ticket.number})
    assert "has not started yet" in card_text(early) and "Cancel this request" in buttons_of(early)

    run_worker(db_session, datetime.now(timezone.utc) + timedelta(hours=40))  # well past the end
    late = invoke(public, "mailbox.stop", {"t": ticket.number})
    assert "ended" in card_text(late) and "Stop now" not in buttons_of(late)


# ---- The notice in Teams ---------------------------------------------------------------------------------------


def test_the_started_notice_reaches_teams_with_stop_now_while_it_is_on(public, connector, db_session, world, monkeypatch):
    monkeypatch.setattr(settings, "public_base_url", "https://tickets.example.org")
    say(public, "mailbox")  # their chat with the bot
    ticket = started(public, db_session)
    change = changes(db_session)[0]
    assert change.started_message_id is not None

    sent = []
    teams.deliver_pending(db_session, send=lambda p: pytest.fail("channel"), bot_send=sent.append)
    db_session.commit()

    cards = [d for d in sent if d.card is not None]
    assert len(cards) == 1 and d_text(cards[0]).count("Stop now") == 1
    buttons = card_buttons(cards[0].card)
    assert buttons["Stop now"]["verb"] == "mailbox.stop" and buttons["Stop now"]["data"] == {"t": ticket.number}
    assert ticket.reference in d_text(cards[0])
    # pressing it stops it
    assert "Stopping now" in card_text(invoke(public, "mailbox.stop", buttons["Stop now"]["data"]))


def d_text(delivery):
    return json.dumps(delivery.card)


def test_after_it_has_stopped_the_notice_goes_as_plain_text(public, connector, db_session, world):
    say(public, "mailbox")
    started(public, db_session)
    run_worker(db_session, datetime.now(timezone.utc) + timedelta(hours=40))  # on and off before the post is sent
    sent = []
    teams.deliver_pending(db_session, send=lambda p: pytest.fail("channel"), bot_send=sent.append)
    notices = [d for d in sent if d.card is None and d.text]
    assert notices and all("Stop now" not in (d.text or "") for d in notices)
    assert not [d for d in sent if d.card is not None]


def test_the_notices_of_a_teams_request_go_to_teams_not_only_email(public, connector, db_session, world):
    say(public, "mailbox")
    submit(public, **later_start())
    ticket = the_tickets(db_session)[0]
    assert ticket.source == TicketSource.TEAMS
    from app.reply_channel import requester_channel

    assert requester_channel(ticket) == "teams"
    assert db_session.exec(select(TeamsPost).where(TeamsPost.kind == "requester_message")).all() == []  # nothing yet: waiting for the start
    run_worker(db_session, datetime.now(timezone.utc) + timedelta(hours=4))
    assert len(db_session.exec(select(TeamsPost).where(TeamsPost.kind == "requester_message", TeamsPost.ticket_id == ticket.id)).all()) >= 1


# ---- Safety ----------------------------------------------------------------------------------------------------


def test_the_same_press_sent_again_raises_nothing_twice(public, db_session, world):
    first = invoke(public, "mailbox.submit", form_data(), id="press-1")
    second = invoke(public, "mailbox.submit", form_data(), id="press-1")
    assert first["type"] == "application/vnd.microsoft.card.adaptive"
    assert second["type"] == "application/vnd.microsoft.activity.message" and "already" in second["value"]
    assert len(the_tickets(db_session)) == 1 and len(changes(db_session)) == 1


def test_the_person_is_the_one_teams_signed_never_the_card(public, db_session, world):
    # a card cannot say whose mailbox it is: the data below tries to
    data = form_data(oid="x", requester="jane@example.com", owner_address="bee@example.com", email="bee@example.com", user_id=world.bee.id)
    invoke(public, "mailbox.submit", data)
    [change] = changes(db_session)
    assert change.owner_address == "ann@example.com" and the_tickets(db_session)[0].requester_email == "ann@example.com"
    # whose mailbox "other" is chosen is checked against the request type and the directory, not trusted
    answer = invoke(public, "mailbox.submit", form_data("forwarding", "other", owner="nobody-here", people=""))
    assert "could not be found" in card_text(answer)


def test_someone_who_is_not_matched_or_not_active_cannot_press(public, db_session, world):
    stranger = invoke(public, "mailbox.menu", oid="99999999-0000-0000-0000-000000000009")
    assert "could not match" in stranger["value"]
    jane = db_session.get(User, world.jane.id)
    jane.is_active = False
    db_session.add(jane)
    db_session.commit()
    assert "not active" in invoke(public, "mailbox.menu", oid=JANE_OID)["value"]


def test_a_card_press_in_another_tenant_is_refused_before_anything(public, db_session, world):
    body = activity("invoke", tenant="other-tenant", oid=OID, id="x", name="adaptiveCard/action", value={"action": {"verb": "mailbox.menu", "data": {}}})
    assert post(public, body, token()).status_code == 403


def test_the_hourly_cap_counts_what_is_set_up_from_teams(public, db_session, world):
    set_setting(db_session, TEAMS_MAX_PER_PERSON_HOUR, "1")
    db_session.commit()
    submit(public)
    over = submit(public, people=BEE_OID)
    assert over["type"] == "application/vnd.microsoft.activity.message" and "lot of messages" in over["value"]
    assert len(the_tickets(db_session)) == 1


def test_a_burst_of_presses_is_slowed_down(public, db_session, world, monkeypatch):
    monkeypatch.setattr(settings, "rate_limit_teams_person_per_minute", 3)
    answers = [invoke(public, "mailbox.menu") for _ in range(4)]
    assert answers[-1]["type"] == "application/vnd.microsoft.activity.message" and "lot of messages" in answers[-1]["value"]
