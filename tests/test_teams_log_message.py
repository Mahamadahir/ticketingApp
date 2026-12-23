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


def test_an_inactive_agent_is_refused_like_a_non_agent(public, agent, ann, db_session):
    agent.is_active = False
    db_session.add(agent)
    db_session.commit()

    assert "Only IT agents" in refusal(fetch(public))
    assert "Only IT agents" in refusal(submit(public))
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


# ---- Add to an existing ticket (#563) ------------------------------------------------------------------


def make_ticket(db_session, requester="ann@example.com", subject="Existing problem", status=TicketStatus.IN_PROGRESS, triaged=True, team=None, split_from=None):
    from datetime import datetime, timezone

    from app.models import Team, TeamMembership
    from app.ticket_service import create_ticket

    if team is None:  # the agent's own team, where they work tickets
        team = db_session.exec(select(Team).where(Team.name == "Support")).first()
        if team is None:
            team = Team(name="Support")
            db_session.add(team)
            db_session.commit()
            agent = db_session.exec(select(User).where(User.email == "agent@example.com")).first()
            if agent is not None:
                db_session.add(TeamMembership(user_id=agent.id, team_id=team.id))
                db_session.commit()
    ticket = create_ticket(db_session, subject=subject, requester_email=requester, source=TicketSource.EMAIL, actor_email=None)
    ticket.status = status
    ticket.team_id = team.id
    ticket.triaged_at = datetime.now(timezone.utc) if triaged else None
    ticket.split_from_id = split_from.id if split_from else None
    db_session.add(ticket)
    db_session.commit()
    return ticket


def other_team(db_session):
    from app.models import Team

    team = Team(name="Network")
    db_session.add(team)
    db_session.commit()
    return team


def add(public, number, *, note="", message=None, **extra):
    data = {"verb": "log", "mode": "add", "number": str(number), "note": note, "subject": "ignored"} | extra
    return invoke(public, "composeExtension/submitAction", data=data, message=message, **{k: v for k, v in data.items() if k == "oid"})


def add_by_list(public, number, **kw):
    return invoke(public, "composeExtension/submitAction", data={"verb": "log", "mode": "add", "ticket": str(number), "number": "", "note": "", "subject": "x"}, **kw)


def messages_of(db_session, ticket):
    db_session.expire_all()
    return db_session.exec(select(Message).where(Message.ticket_id == ticket.id).order_by(Message.id)).all()


def unescaped(answer):
    """The card's text blocks without the markdown escapes (`\\.`) the dialog puts in them."""
    return [t.replace("\\", "") for t in card_texts(answer)[0]]


def offered_refs(answer):
    _, card = card_texts(answer)
    for block in card["body"]:
        if block.get("id") == "ticket":
            return [c["title"].split(":")[0] for c in block["choices"]]
    return []


def test_the_dialog_offers_new_or_existing_with_the_number_box(public, agent, ann):
    _, card = card_texts(fetch(public))
    by_id = {b.get("id"): b for b in card["body"]}
    assert [c["value"] for c in by_id["mode"]["choices"]] == ["new", "add"] and by_id["mode"]["value"] == "new"
    assert {"subject", "number", "note"} <= set(by_id) and "ticket" not in by_id  # nothing to list yet


def test_the_dialog_lists_recent_logged_tickets_and_the_authors_open_tickets(public, agent, ann, db_session):
    submit(public, message=payload(id="first"))  # the agent logs one
    [logged] = tickets(db_session)
    theirs = make_ticket(db_session, subject="Ann's laptop")
    finished = make_ticket(db_session, subject="Done", status=TicketStatus.RESOLVED)
    part = make_ticket(db_session, subject="A split part", split_from=theirs)
    hidden = make_ticket(db_session, subject="Network only", team=other_team(db_session))
    refs = offered_refs(fetch(public, message=payload(id="second")))
    assert refs == [logged.reference, theirs.reference]  # recent first; no finished, split part or ticket the agent cannot work
    assert finished.reference not in refs and part.reference not in refs and hidden.reference not in refs


def test_the_list_is_at_most_ten(public, agent, ann, db_session):
    for i in range(12):
        make_ticket(db_session, subject=f"Open {i}")
    assert len(offered_refs(fetch(public))) == 10


def test_a_ticket_the_agent_works_is_offered_and_one_they_cannot_is_not(public, agent, ann, db_session):
    from app.models import TeamMembership

    team = other_team(db_session)
    mine = make_ticket(db_session, team=team)
    db_session.add(TeamMembership(user_id=agent.id, team_id=team.id))
    db_session.commit()
    assert offered_refs(fetch(public)) == [mine.reference]


def test_a_hidden_number_and_a_missing_number_get_the_same_answer(public, agent, ann, db_session):
    hidden = make_ticket(db_session, subject="Secret subject", team=other_team(db_session))
    a = add(public, hidden.number, message=payload(id="1"))
    b = add(public, 987654, message=payload(id="2"))
    texts_a, texts_b = card_texts(a)[0], card_texts(b)[0]
    assert texts_a == texts_b and any("could not find a ticket you can add" in t for t in texts_a)
    assert hidden.subject not in json.dumps(a) and hidden.subject not in json.dumps(b)
    assert messages_of(db_session, hidden) == [] and db_session.exec(select(TeamsIntake)).all() == []


def test_nothing_chosen_keeps_the_form_and_records_nothing(public, agent, ann, db_session):
    answer = invoke(public, "composeExtension/submitAction", data={"verb": "log", "mode": "add", "ticket": "", "number": "", "note": "keep me", "subject": "s"})
    texts, card = card_texts(answer)
    assert any("Choose a ticket" in t for t in texts)
    assert {b["id"]: b.get("value") for b in card["body"] if b.get("id") in ("note", "mode")} == {"note": "keep me", "mode": "add"}
    assert db_session.exec(select(TeamsIntake)).all() == [] and db_session.exec(select(TicketEvent).where(TicketEvent.event_type == "added_from_teams_message")).all() == []


def test_the_requesters_message_is_a_requester_message_and_awaiting_user_moves_back(public, agent, ann, db_session, connector):
    ticket = make_ticket(db_session, status=TicketStatus.AWAITING_USER)
    answer = add(public, f"INC-{ticket.number}", message=payload(id="m1", html="<div>Still broken</div>", createdDateTime="2026-12-22T10:03:00.000Z"))

    db_session.expire_all()
    ticket = db_session.get(Ticket, ticket.id)
    assert ticket.status == TicketStatus.IN_PROGRESS and ticket.last_requester_channel is None
    added = messages_of(db_session, ticket)[-1]
    assert (added.sender, added.author_user_id, added.channel, added.direction, added.body) == ("ann@example.com", ann.id, "teams", MessageDirection.INBOUND, "Still broken")
    assert f"Added to {ticket.reference}" in card_texts(answer)[0]
    event = db_session.exec(select(TicketEvent).where(TicketEvent.event_type == "added_from_teams_message")).one()
    assert (event.actor_email, event.to_value) == ("agent@example.com", "ann@example.com")
    assert event.detail == "Added a Teams message from Ann Able (written in Teams at 2026-12-22 10:03 UTC)"
    row = db_session.exec(select(TeamsIntake)).one()
    assert (row.outcome, row.ticket_id, row.message_id) == ("message_added", ticket.id, added.id)
    assert db_session.exec(select(OutboundEmail)).all() == []  # nothing is sent to the author


def test_an_agents_own_message_is_an_internal_note(public, agent, ann, db_session):
    colleague = make_user(db_session, email="bea@example.com", oid="dddddddd-0000-0000-0000-000000000004", name="Bea Agent", role=UserRole.AGENT)
    ticket = make_ticket(db_session)
    add(public, ticket.number, message=payload(id="n1", html="<div>I checked the cable</div>", user={"userIdentityType": "aadUser", "id": colleague.entra_object_id, "displayName": "Bea Agent"}))

    note = messages_of(db_session, ticket)[-1]
    assert note.direction == MessageDirection.INTERNAL and note.body.startswith("From a Teams message by Bea Agent:") and "I checked the cable" in note.body
    assert db_session.exec(select(TicketFollower).where(TicketFollower.ticket_id == ticket.id)).all() == []


def test_a_colleagues_message_adds_them_as_a_follower_once_the_dialog_has_said_so(public, agent, ann, db_session):
    bob = make_user(db_session, email="bob@example.com", oid="dddddddd-0000-0000-0000-000000000005", name="Bob Other")
    ticket = make_ticket(db_session)
    bobs = payload(id="b1", html="<div>Mine too</div>", user={"userIdentityType": "aadUser", "id": bob.entra_object_id, "displayName": "Bob Other"})

    first = add(public, ticket.number, message=bobs)
    texts, card = card_texts(first)
    assert any("Bob Other is not the requester and will be added as a follower" in t for t in texts)
    assert card["actions"][0]["data"]["confirm"] == f"follower:{ticket.number}"
    assert len(messages_of(db_session, ticket)) == 0 and db_session.exec(select(TeamsIntake)).all() == []  # nothing yet

    add(public, ticket.number, message=bobs, confirm=f"follower:{ticket.number}")
    added = messages_of(db_session, ticket)[-1]
    assert (added.sender, added.direction, added.channel, added.author_user_id) == ("bob@example.com", MessageDirection.INBOUND, "teams", bob.id)
    assert db_session.exec(select(TicketFollower).where(TicketFollower.ticket_id == ticket.id, TicketFollower.email == "bob@example.com")).one().is_internal is False


def test_a_never_follow_colleague_is_refused_and_nothing_is_added(public, agent, ann, db_session):
    bob = make_user(db_session, email="bob@example.com", oid="dddddddd-0000-0000-0000-000000000005", name="Bob Other")
    add_listed(db_session, "bob@example.com", "test", "admin@example.com")
    db_session.commit()
    ticket = make_ticket(db_session)
    answer = add(public, ticket.number, message=payload(id="b1", user={"userIdentityType": "aadUser", "id": bob.entra_object_id, "displayName": "Bob Other"}), confirm=f"follower:{ticket.number}")
    assert "never-follow" in refusal(answer)
    assert len(messages_of(db_session, ticket)) == 0
    assert db_session.exec(select(TicketFollower).where(TicketFollower.ticket_id == ticket.id)).all() == []
    assert db_session.exec(select(TeamsIntake)).all() == []


def test_a_finished_ticket_is_refused(public, agent, ann, db_session):
    ticket = make_ticket(db_session, status=TicketStatus.RESOLVED)
    answer = add(public, ticket.number)
    assert f"{ticket.reference} is finished, so the message was not added. Reopen it first, or log a new ticket." in unescaped(answer)
    assert len(messages_of(db_session, ticket)) == 0


def test_a_split_part_is_refused(public, agent, ann, db_session):
    original = make_ticket(db_session)
    part = make_ticket(db_session, split_from=original)
    assert any("split request or an automatic sub-request" in t for t in unescaped(add(public, part.number)))
    assert len(messages_of(db_session, part)) == 0


def test_the_same_message_twice_is_recorded_once(public, agent, ann, db_session):
    ticket = make_ticket(db_session)
    add(public, ticket.number, message=payload(id="m"))
    second = add(public, ticket.number, message=payload(id="m"))
    assert f"Already on {ticket.reference}" in card_texts(second)[0]
    assert f"Already on {ticket.reference}" in card_texts(fetch(public, message=payload(id="m")))[0]  # and the dialog says so too
    assert len(messages_of(db_session, ticket)) == 1 and len(db_session.exec(select(TeamsIntake)).all()) == 1


def test_a_message_already_added_names_no_ticket_the_agent_cannot_see(public, agent, ann, db_session):
    ticket = make_ticket(db_session)
    add(public, ticket.number, message=payload(id="m"))
    ticket.team_id = other_team(db_session).id
    db_session.add(ticket)
    db_session.commit()
    answer = fetch(public, message=payload(id="m"))
    assert refusal(answer) == "This message has already been added to a ticket."


def test_additions_count_towards_the_hourly_limit(public, agent, ann, db_session):
    set_setting(db_session, TEAMS_MAX_PER_PERSON_HOUR, "2")
    db_session.commit()
    ticket = make_ticket(db_session)
    submit(public, message=payload(id="1"))
    add(public, ticket.number, message=payload(id="2"))
    assert "logged a lot of tickets" in refusal(add(public, ticket.number, message=payload(id="3")))
    assert "logged a lot of tickets" in refusal(submit(public, message=payload(id="4")))
    assert len(messages_of(db_session, ticket)) == 1


def test_the_note_becomes_an_internal_note_and_the_event_is_recorded(public, agent, ann, db_session):
    ticket = make_ticket(db_session)
    add(public, ticket.number, note="Second time this week", message=payload(id="m"))
    body_message, note = messages_of(db_session, ticket)[-2:]
    assert body_message.direction == MessageDirection.INBOUND
    assert (note.direction, note.body, note.author_user_id) == (MessageDirection.INTERNAL, "Second time this week", agent.id)
    assert db_session.exec(select(TicketEvent).where(TicketEvent.event_type == "added_from_teams_message")).one().detail == "Added a Teams message from Ann Able"


def test_log_the_first_message_then_add_the_next_to_that_ticket(public, agent, ann, db_session):
    submit(public, message=payload(id="1"))
    [ticket] = tickets(db_session)
    assert ticket.triaged_at is None  # untriaged: the agent reads it but has not claimed it
    answer = add_by_list(public, ticket.number, message=payload(id="2", html="<div>And the second line</div>"))
    assert f"Added to {ticket.reference}" in card_texts(answer)[0]
    assert [m.body for m in messages_of(db_session, ticket)] == ["Printer on 3 is jammed\nIt prints grey lines.", "And the second line"]
    assert len(tickets(db_session)) == 1


def test_a_typed_number_wins_over_the_list(public, agent, ann, db_session):
    one, two = make_ticket(db_session, subject="One"), make_ticket(db_session, subject="Two")
    invoke(public, "composeExtension/submitAction", data={"verb": "log", "mode": "add", "ticket": str(one.number), "number": f"#{two.number}", "note": "", "subject": "s"})
    assert len(messages_of(db_session, one)) == 0 and len(messages_of(db_session, two)) == 1


def test_the_new_ticket_mode_is_unchanged_when_the_mode_is_new(public, agent, ann, db_session):
    answer = invoke(public, "composeExtension/submitAction", data={"verb": "log", "mode": "new", "subject": "S", "note": "", "ticket": "", "number": ""})
    assert "Logged as" in card_texts(answer)[0][0] and len(tickets(db_session)) == 1


def test_the_confirmation_is_for_the_ticket_the_warning_named(public, agent, ann, db_session):
    bob = make_user(db_session, email="bob@example.com", oid="dddddddd-0000-0000-0000-000000000005", name="Bob Other")
    one, two = make_ticket(db_session, subject="One"), make_ticket(db_session, subject="Two")
    bobs = payload(id="b1", user={"userIdentityType": "aadUser", "id": bob.entra_object_id, "displayName": "Bob Other"})
    answer = add(public, two.number, message=bobs, confirm=f"follower:{one.number}")  # confirmed for another ticket: warned again
    assert any("will be added as a follower of " + two.reference in t for t in unescaped(answer))
    assert messages_of(db_session, two) == [] and db_session.exec(select(TicketFollower)).all() == []


def test_an_untriaged_ticket_the_agent_did_not_make_is_not_theirs_to_add_to(public, agent, ann, db_session):
    others = make_ticket(db_session, subject="Someone else's, untriaged", triaged=False, team=other_team(db_session))
    assert offered_refs(fetch(public)) == []
    answer = add(public, others.number)
    assert any("could not find a ticket you can add" in t for t in card_texts(answer)[0])
    assert messages_of(db_session, others) == []
