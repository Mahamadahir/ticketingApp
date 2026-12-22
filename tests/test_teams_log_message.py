"""#533: More actions > Log as ticket on a Teams message. Invokes are signed by the test key set of test_teams_bot.py and posted
to the real endpoint; the payload shapes follow Microsoft Learn ("Create and send dialogs", "Respond to the dialog submit
action"). The Bot Connector is the fake of test_teams_bot.py. Nothing here touches the network."""

import json

import pytest
from sqlmodel import select

from app import rate_limit, teams_conversations
from app.config import settings
from app.models import AuditLog, Message, MessageDirection, OutboundEmail, TeamsIntake, Ticket, TicketEvent, TicketSource, TicketStatus, TicketFollower, User, UserRole
from app.never_follow import add_listed
from app.settings_store import TEAMS_MAX_PER_PERSON_HOUR, set_setting
from app.teams_log_message import EVENT_LOGGED, plain_text
from tests.test_teams_bot import OID, SERVICE, activity, bot, connector, make_user, metadata, post, public, token  # noqa: F401  (fixtures)

AGENT_OID = "cccccccc-0000-0000-0000-000000000003"
AUTHOR_OID = OID  # Ann, the person who wrote the message
_ids = iter(range(1, 10_000))


@pytest.fixture(autouse=True)
def isolate(monkeypatch):
    monkeypatch.setattr(settings, "teams_new_ticket_enabled", False)
    monkeypatch.setattr(settings, "graph_shared_mailbox", "itsupport@example.com")
    monkeypatch.setattr(settings, "mail_sending", "dev")
    rate_limit.TEAMS_PERSON.reset()


@pytest.fixture
def ann(db_session):
    return make_user(db_session)


@pytest.fixture
def agent(db_session):
    return make_user(db_session, email="agent@example.com", oid=AGENT_OID, name="Alex Agent", role=UserRole.AGENT)


def payload(*, id="1611060744833", html="<div><div>Printer on 3 is jammed</div>\n<div>It prints grey lines.</div></div>", user=None, **fields):
    """A `messagePayload` as in Microsoft Learn's example: the message, who wrote it, its mentions and attachments."""
    user = {"userIdentityType": "aadUser", "id": AUTHOR_OID, "displayName": "Ann Able"} if user is None else user
    body = {
        "linkToMessage": "https://teams.microsoft.com/l/message/x/1", "id": id, "replyToId": None, "deleted": False,
        "body": {"contentType": "html", "content": html},
        "from": {"device": None, "conversation": None, "user": user or None, "application": None},
        "reactions": [], "mentions": [], "attachments": [],
    }
    return body | fields


def invoke(public, name, *, oid=AGENT_OID, message=None, data=None, conversation_type="channel", conversation_id="19:chan@thread.skype", command="logAsTicket"):
    value = {"commandId": command, "commandContext": "message", "context": {"theme": "default"}, "messagePayload": message if message is not None else payload()}
    if data is not None:
        value["data"] = data
    body = activity("invoke", oid=oid, id=f"f:{next(_ids)}", name=name, value=value, conversation_type=conversation_type)
    body["conversation"]["id"] = conversation_id
    response = post(public, body, token())
    assert response.status_code == 200
    return response.json() if response.content else None


def fetch(public, **kw):
    return invoke(public, "composeExtension/fetchTask", **kw)


def submit(public, subject="Printer on 3 is jammed", note="", **kw):
    return invoke(public, "composeExtension/submitAction", data={"verb": "log", "subject": subject, "note": note}, **kw)


def tickets(db_session):
    db_session.expire_all()
    return db_session.exec(select(Ticket).order_by(Ticket.id)).all()


def card_texts(answer):
    card = answer["task"]["value"]["card"]["content"]
    return [b["text"] for b in card["body"] if b["type"] == "TextBlock"], card


def refusal(answer):
    assert answer["task"]["type"] == "message"
    return answer["task"]["value"]


# ---- The dialog (fetchTask) -----------------------------------------------------------------------------


def test_an_agents_fetch_returns_the_dialog_with_the_author_and_the_text(public, agent, ann):
    answer = fetch(public)

    assert answer["task"]["type"] == "continue" and answer["task"]["value"]["card"]["contentType"] == "application/vnd.microsoft.card.adaptive"
    texts, card = card_texts(answer)
    assert "From: Ann Able" in texts and "Printer on 3 is jammed\nIt prints grey lines\\." in texts
    inputs = {b["id"]: b for b in card["body"] if b["type"] == "Input.Text"}
    assert inputs["subject"]["value"] == "Printer on 3 is jammed" and "note" in inputs
    assert [a["title"] for a in card["actions"]] == ["Log it", "Cancel"]
    assert any("attachments are not copied" in t for t in texts)


def test_a_non_agent_gets_the_refusal_and_nothing_is_made(public, ann, db_session):
    other = make_user(db_session, email="bob@example.com", oid="dddddddd-0000-0000-0000-000000000004", name="Bob")
    assert "Only IT agents" in refusal(fetch(public, oid=other.entra_object_id))
    assert "Only IT agents" in refusal(submit(public, oid=other.entra_object_id))
    assert "Only IT agents" in refusal(fetch(public, oid="eeeeeeee-0000-0000-0000-000000000005"))  # nobody we know
    assert tickets(db_session) == []


def test_markdown_in_the_message_is_shown_as_typed(public, agent, ann):
    answer = fetch(public, message=payload(html="<div>[click](https://evil.example)</div>"))
    texts, _ = card_texts(answer)
    assert "\\[click\\]\\(https://evil\\.example\\)" in texts


def test_the_dialog_says_when_the_message_has_attachments(public, agent, ann):
    answer = fetch(public, message=payload(attachments=[{"id": "a"}, {"id": "b"}]))
    assert any("2 attachments" in t for t in card_texts(answer)[0])


def test_a_message_logged_already_shows_the_ticket_instead_of_the_form(public, agent, ann, db_session):
    submit(public)
    answer = fetch(public)
    [ticket] = tickets(db_session)
    texts, card = card_texts(answer)
    assert f"Already logged as {ticket.reference}" in texts and "Input.Text" not in json.dumps(card)


# ---- The ticket (submitAction) -------------------------------------------------------------------------


def test_submit_makes_a_ticket_for_the_author_with_the_agent_following(public, agent, ann, db_session, connector):
    answer = submit(public, subject="  Printer   jammed ", note="She says it is the third time")

    [ticket] = tickets(db_session)
    assert (ticket.source, ticket.status, ticket.requester_email, ticket.subject) == (TicketSource.TEAMS, TicketStatus.NEW, "ann@example.com", "Printer jammed")
    assert ticket.triaged_at is None and ticket.last_requester_channel is None  # the author did not write to us
    first, note = db_session.exec(select(Message).where(Message.ticket_id == ticket.id).order_by(Message.id)).all()
    assert (first.sender, first.author_user_id, first.channel, first.direction) == ("ann@example.com", ann.id, "teams", MessageDirection.INBOUND)
    assert first.body == "Printer on 3 is jammed\nIt prints grey lines."
    assert (note.direction, note.author_user_id, note.body) == (MessageDirection.INTERNAL, agent.id, "She says it is the third time")
    event = db_session.exec(select(TicketEvent).where(TicketEvent.event_type == EVENT_LOGGED)).one()
    assert (event.actor_email, event.detail) == ("agent@example.com", "Logged from a Teams message by Alex Agent")
    follower = db_session.exec(select(TicketFollower).where(TicketFollower.ticket_id == ticket.id)).one()
    assert (follower.email, follower.is_internal, follower.user_id) == ("agent@example.com", True, agent.id)
    assert db_session.exec(select(AuditLog).where(AuditLog.action == "logged_from_teams_message")).one().entity_id == ticket.id
    assert db_session.exec(select(TeamsIntake)).one().ticket_id == ticket.id
    assert answer["task"]["type"] == "continue"
    assert f"Logged as {ticket.reference}" in card_texts(answer)[0]


def test_an_empty_subject_falls_back_to_the_first_line_and_no_note_adds_none(public, agent, ann, db_session):
    submit(public, subject="  ")
    [ticket] = tickets(db_session)
    assert ticket.subject == "Printer on 3 is jammed"
    assert len(db_session.exec(select(Message).where(Message.ticket_id == ticket.id)).all()) == 1


def test_cancel_closes_the_dialog_and_makes_nothing(public, agent, ann, db_session):
    assert invoke(public, "composeExtension/submitAction", data={"verb": "cancel"}) is None
    assert tickets(db_session) == []


def test_the_same_message_twice_makes_one_ticket(public, agent, ann, db_session):
    first = submit(public)
    second = submit(public)
    [ticket] = tickets(db_session)
    assert f"Logged as {ticket.reference}" in card_texts(first)[0] and f"Already logged as {ticket.reference}" in card_texts(second)[0]
    assert len(db_session.exec(select(TeamsIntake)).all()) == 1


def test_the_same_message_id_in_another_conversation_is_another_ticket(public, agent, ann, db_session):
    submit(public, conversation_id="19:one@thread.skype")
    submit(public, conversation_id="19:two@thread.skype")
    assert len(tickets(db_session)) == 2


def test_the_body_is_converted_from_teams_html_to_text(public, agent, ann, db_session):
    html = '<div><p>Hi <at id="0">IT Support</at></p><ul><li>one</li><li>two &amp; three</li></ul><img src="x"><attachment id="9"></attachment></div>'
    submit(public, message=payload(html=html))
    body = db_session.exec(select(Message)).first().body
    assert body == "Hi IT Support\none\ntwo & three\n[image]"
    assert plain_text("a &lt;b&gt;\n\n\n\nc", "text") == "a &lt;b&gt;\n\nc"  # a plain-text body is what was typed


@pytest.mark.parametrize("conversation_type, conversation_id", [("personal", "a:chat-1"), ("groupChat", "19:grp@thread.v2"), ("channel", "19:chan@thread.skype;messageid=161106")])
def test_it_works_from_a_personal_chat_a_group_chat_and_a_channel(public, agent, ann, db_session, conversation_type, conversation_id):
    assert fetch(public, conversation_type=conversation_type, conversation_id=conversation_id)["task"]["type"] == "continue"
    submit(public, conversation_type=conversation_type, conversation_id=conversation_id)
    assert len(tickets(db_session)) == 1


@pytest.fixture
def graph(monkeypatch):
    """Graph switched on, with a directory of one answer set by the test (None: no such user; an exception: Graph is down)."""
    monkeypatch.setattr(settings, "graph_tenant_id", "t")
    monkeypatch.setattr(settings, "graph_client_id", "c")
    monkeypatch.setattr(settings, "graph_client_secret", "s")
    answer = {"value": None, "asked": []}

    def get_user(object_id):
        answer["asked"].append(object_id)
        if isinstance(answer["value"], Exception):
            raise answer["value"]
        return answer["value"]

    monkeypatch.setattr("app.graph_client.graph_client.get_user", get_user)
    return answer


def entry(**fields):
    return {"id": AUTHOR_OID, "displayName": "New Person", "mail": "new.person@example.com", "accountEnabled": True, "userType": "Member"} | fields


def test_an_author_who_never_signed_in_is_found_in_the_directory_by_object_id(public, agent, db_session, graph, connector):
    graph["value"] = entry()

    submit(public, conversation_id="19:grp@thread.v2", conversation_type="groupChat")

    [ticket] = tickets(db_session)
    author = db_session.exec(select(User).where(User.email == "new.person@example.com")).one()
    assert (ticket.requester_email, author.entra_object_id, author.display_name) == ("new.person@example.com", AUTHOR_OID, "New Person")
    assert graph["asked"] == [AUTHOR_OID]
    assert db_session.exec(select(AuditLog).where(AuditLog.action == "created_from_directory")).one().actor_email == "agent@example.com"
    # nothing about the agent's chat is stored, and the bot was never asked about that chat's members
    assert db_session.exec(select(teams_conversations.TeamsConversation)).all() == []
    assert [r for r in connector.requests if r.method == "GET"] == []


def test_an_author_who_is_not_in_the_directory_is_refused(public, agent, db_session, graph):
    graph["value"] = None
    assert "could not match the author" in refusal(submit(public))
    assert tickets(db_session) == []


def test_without_graph_an_unknown_author_is_refused(public, agent, db_session):
    assert "could not match the author" in refusal(submit(public))
    assert tickets(db_session) == []


@pytest.mark.parametrize("fields", [{"accountEnabled": False}, {"userType": "Guest"}, {"mail": None}])
def test_a_disabled_guest_or_addressless_directory_entry_is_refused(public, agent, db_session, graph, fields):
    graph["value"] = entry(**fields)
    assert "could not match the author" in refusal(submit(public))
    assert tickets(db_session) == []


def test_a_graph_failure_asks_the_agent_to_try_again(public, agent, db_session, graph):
    graph["value"] = RuntimeError("throttled")
    assert "try again in a minute" in refusal(submit(public))
    assert tickets(db_session) == []


@pytest.fixture
def identity_directory(monkeypatch):
    """The public app as it is on staging: no Graph secret, directory reads by the managed identity (#547). The Graph call is mocked."""
    for name, value in (("graph_tenant_id", ""), ("graph_client_id", ""), ("graph_client_secret", ""),
                        ("graph_directory_identity", "managedIdentity"), ("azure_client_id", "public-client-id")):
        monkeypatch.setattr(settings, name, value)
    answer = {"value": None, "asked": []}

    def get_user(object_id):
        answer["asked"].append(object_id)
        if isinstance(answer["value"], Exception):
            raise answer["value"]
        return answer["value"]

    monkeypatch.setattr("app.graph_client.graph_client.get_user", get_user)
    return answer


def test_in_the_managed_identity_mode_an_author_with_no_account_is_looked_up_and_logged(public, agent, db_session, identity_directory):
    identity_directory["value"] = entry()
    submit(public)
    [ticket] = tickets(db_session)
    assert ticket.requester_email == "new.person@example.com"
    assert identity_directory["asked"] == [AUTHOR_OID]


def test_a_graph_403_in_the_managed_identity_mode_says_the_directory_is_down_not_unknown_author(public, agent, db_session, identity_directory):
    import httpx

    request = httpx.Request("GET", "https://graph.microsoft.com/v1.0/users/x")
    identity_directory["value"] = httpx.HTTPStatusError("403", request=request, response=httpx.Response(403, request=request))
    assert "try again in a minute" in refusal(submit(public))
    assert tickets(db_session) == []


def test_outside_development_with_no_directory_access_says_the_directory_is_down_not_unknown_author(public, agent, db_session, monkeypatch):
    monkeypatch.setattr(settings, "env", "production")
    assert "try again in a minute" in refusal(submit(public))
    assert tickets(db_session) == []


def test_a_directory_address_held_by_another_object_id_is_refused_and_nothing_is_made(public, agent, db_session, graph):
    make_user(db_session, email="new.person@example.com", oid="ffffffff-0000-0000-0000-000000000006", name="Someone Else")
    graph["value"] = entry()
    assert "different directory account" in refusal(submit(public))
    assert tickets(db_session) == []


# ---- Refusals ----------------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    "user, expected",
    [
        ({"userIdentityType": "anonymousGuest", "id": AUTHOR_OID, "displayName": "Guest"}, "written by a guest"),
        ({"userIdentityType": "federatedUser", "id": AUTHOR_OID, "displayName": "Other Org"}, "written by a guest"),
        ({"userIdentityType": "aadUser", "id": "", "displayName": "No id"}, "written by a guest"),
    ],
)
def test_a_guest_or_other_tenant_author_is_refused(public, agent, ann, db_session, user, expected):
    assert expected in refusal(fetch(public, message=payload(user=user)))
    assert expected in refusal(submit(public, message=payload(user=user)))
    assert tickets(db_session) == []


def test_an_app_or_bot_author_is_refused(public, agent, ann, db_session):
    message = payload()
    message["from"] = {"device": None, "conversation": None, "user": None, "application": {"applicationIdentityType": "bot", "id": "x", "displayName": "A bot"}}
    assert "written by a guest" in refusal(fetch(public, message=message))
    assert "written by a guest" in refusal(submit(public, message=message))
    assert tickets(db_session) == []


def test_a_never_follow_author_is_refused_and_audited(public, agent, ann, db_session):
    add_listed(db_session, "ann@example.com", "a list", "admin@example.com")
    db_session.commit()
    assert "never-follow" in refusal(fetch(public))
    assert "never-follow" in refusal(submit(public))
    assert tickets(db_session) == []
    assert db_session.exec(select(AuditLog).where(AuditLog.action == "mail_ignored")).first() is not None


def test_the_agents_own_message_is_logged_with_the_agent_as_requester_and_not_a_follower(public, agent, db_session, connector):
    own = payload(user={"userIdentityType": "aadUser", "id": AGENT_OID, "displayName": "Alex Agent"})
    assert "Printer on 3 is jammed" in str(fetch(public, message=own))
    answer = submit(public, message=own)
    [ticket] = tickets(db_session)
    assert (ticket.source, ticket.requester_email) == (TicketSource.TEAMS, "agent@example.com")
    assert db_session.exec(select(TicketFollower).where(TicketFollower.ticket_id == ticket.id)).all() == []
    event = db_session.exec(select(TicketEvent).where(TicketEvent.event_type == EVENT_LOGGED)).one()
    assert event.detail == "Logged from a Teams message by Alex Agent"
    assert db_session.exec(select(AuditLog).where(AuditLog.action == "logged_from_teams_message")).one().entity_id == ticket.id
    assert f"Logged as {ticket.reference}" in card_texts(answer)[0]
    again = submit(public, message=own)
    assert f"Already logged as {ticket.reference}" in card_texts(again)[0]
    assert len(tickets(db_session)) == 1


def test_a_deleted_or_empty_message_or_a_missing_payload_is_refused(public, agent, ann, db_session):
    assert "deleted" in refusal(fetch(public, message=payload(deleted=True)))
    assert "no text" in refusal(submit(public, message=payload(html="<div><attachment id='1'></attachment></div>")))
    assert "no text" in refusal(submit(public, message=payload(html='<div><img src="x"></div>')))  # a picture only
    assert "did not send" in refusal(submit(public, message={"id": ""}))
    assert tickets(db_session) == []


def test_another_command_is_ignored(public, agent, ann, db_session):
    assert invoke(public, "composeExtension/fetchTask", command="somethingElse") is None
    assert tickets(db_session) == []


def test_the_hourly_limit_applies_to_the_invoking_agent(public, agent, ann, db_session):
    set_setting(db_session, TEAMS_MAX_PER_PERSON_HOUR, "2")
    db_session.commit()
    submit(public, message=payload(id="1"))
    submit(public, message=payload(id="2"))
    assert "logged a lot of tickets" in refusal(submit(public, message=payload(id="3")))
    assert "logged a lot of tickets" in refusal(fetch(public, message=payload(id="4")))  # no form to fill in only to be refused
    assert len(tickets(db_session)) == 2


# ---- The author is told --------------------------------------------------------------------------------


def test_the_author_is_told_in_teams_when_they_have_the_app(public, agent, ann, db_session, connector):
    teams_conversations.save_reference(db_session, AUTHOR_OID, SERVICE, "a:ann-chat", "29:ann")
    db_session.commit()

    submit(public)

    [ticket] = tickets(db_session)
    [sent] = [r for r in connector.requests if r.method == "POST"]
    assert "a%3Aann-chat" in str(sent.url)
    assert json.loads(sent.content)["text"] == f"This issue has been logged as {ticket.reference} with IT. We'll be in touch."
    assert db_session.exec(select(OutboundEmail)).all() == []


def test_the_author_is_emailed_when_they_have_no_chat_with_the_bot(public, agent, ann, db_session, connector):
    submit(public)

    [ticket] = tickets(db_session)
    [mail] = db_session.exec(select(OutboundEmail)).all()
    assert (mail.kind, mail.ticket_id, mail.to_address) == ("acknowledgement", ticket.id, "ann@example.com")
    assert [r for r in connector.requests if r.method == "POST"] == []


def test_a_failed_send_in_teams_falls_back_to_the_email(public, agent, ann, db_session, connector):
    teams_conversations.save_reference(db_session, AUTHOR_OID, SERVICE, "a:ann-chat", "29:ann")
    db_session.commit()
    connector.script[:] = [403, 403, 403, 403, 403]

    submit(public)

    [mail] = db_session.exec(select(OutboundEmail)).all()
    assert mail.kind == "acknowledgement"


def test_cancel_closes_the_dialog_even_for_a_non_agent(public, ann, db_session):
    assert invoke(public, "composeExtension/submitAction", oid="eeeeeeee-0000-0000-0000-000000000005", data={"verb": "cancel"}) is None


def test_an_agent_who_may_not_see_the_ticket_is_not_shown_it(public, agent, ann, db_session):
    from app.models import Team, TeamMembership, MembershipLevel

    other_agent = make_user(db_session, email="agent2@example.com", oid="dddddddd-0000-0000-0000-000000000009", name="Agent Two", role=UserRole.AGENT)
    submit(public)
    [ticket] = tickets(db_session)
    team = Team(name="Network")
    db_session.add(team)
    db_session.commit()
    ticket.team_id = team.id
    ticket.triaged_at = ticket.created_at
    db_session.add(ticket)
    db_session.commit()
    assert "already been logged" in refusal(fetch(public, oid=other_agent.entra_object_id))
    db_session.add(TeamMembership(team_id=team.id, user_id=agent.id, level=MembershipLevel.MEMBER))
    db_session.commit()
    assert f"Already logged as {ticket.reference}" in card_texts(fetch(public))[0]
