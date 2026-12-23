"""The End user box's Entra details and Call user (issue #250), with a simulated Graph. All people and numbers are invented."""

import logging
from datetime import datetime, timedelta, timezone

import httpx
import pytest
from sqlmodel import SQLModel, select

from app import graph_client as graph_module
from app import requester_profile
from app.config import settings
from app.messages import requester_visible_messages
from app.models import AuditLog, LinkedIdentity, TicketEvent, TicketFollower, TicketStatus, User, UserRole
from app.requester_profile import EVENT_PHONE_CALL, EVENT_TEAMS_CALL
from app.team_activity import AGENT_ONLY_EVENTS
from tests.conftest import create_team, login_as, set_role
from tests.test_triage import agent, events, new_ticket

EMAIL = "rowan.vale@example.com"
OID = "0f000000-0000-0000-0000-000000000250"
UPN = "rowan.vale+work@example.com"
LANDLINE = "+44 (0)20 7946 0123"
MOBILE = "07700 900456"
# Whole numbers, never a short run of digits: that turns up by chance in a stored timestamp.
SECRETS = ("Invented Pensions Clerk", "Imaginary Finance", "Nowhere House", "7946 0123", "442079460123", "07700 900456")


@pytest.fixture(autouse=True)
def fresh_cache():
    requester_profile.clear_cache()
    yield
    requester_profile.clear_cache()


class FakeGraph:
    """The two Graph calls the lookup makes, counted, over a directory of invented people."""

    def __init__(self):
        self.people = {OID: graph_user()}
        self.searches: list[tuple[str, float]] = []
        self.profiles: list[tuple[str, float]] = []
        self.fail: Exception | None = None

    def search_users(self, text, limit=25, timeout=15):
        self.searches.append((text, timeout))
        if self.fail:
            raise self.fail
        return [dict(p) for p in self.people.values() if text.lower() in (p["mail"] or "").lower()]

    def user_profile(self, object_id, timeout):
        self.profiles.append((object_id, timeout))
        if self.fail:
            raise self.fail
        found = self.people.get(object_id)
        return dict(found) if found else None

    @property
    def calls(self):
        return len(self.searches) + len(self.profiles)


def graph_user(**changes):
    user = {
        "id": OID, "displayName": "Rowan Vale", "mail": EMAIL, "userPrincipalName": UPN, "jobTitle": "Invented Pensions Clerk",
        "department": "Imaginary Finance", "officeLocation": "Nowhere House", "businessPhones": [LANDLINE], "mobilePhone": MOBILE,
        "accountEnabled": True, "userType": "Member",
    }
    user.update(changes)
    return user


@pytest.fixture
def graph(monkeypatch):
    fake = FakeGraph()
    for name, value in (("graph_tenant_id", "t"), ("graph_client_id", "c"), ("graph_client_secret", "s")):
        monkeypatch.setattr(settings, name, value)
    monkeypatch.setattr(graph_module.graph_client, "search_users", fake.search_users)
    monkeypatch.setattr(graph_module.graph_client, "user_profile", fake.user_profile)
    return fake


@pytest.fixture
def desk(client, db_session):
    team = create_team(db_session, "Service Desk")
    agent(client, db_session, member_of=[team])
    return team


def worked(db_session, team, requester=EMAIL):
    ticket = new_ticket(db_session, team, requester=requester)
    ticket.triaged_at, ticket.status, ticket.priority = datetime.now(timezone.utc), TicketStatus.OPEN, "p3"
    db_session.add(ticket)
    db_session.commit()
    db_session.refresh(ticket)
    return ticket


def details(client, ticket):
    response = client.get(f"/tickets/{ticket.number}/enduser", headers={"HX-Request": "true"})
    assert response.status_code == 200, response.text
    return response.text


def account(db_session, email=EMAIL, oid=OID, **fields):
    user = User(email=email, display_name="Rowan Vale", entra_object_id=oid, **fields)
    db_session.add(user)
    db_session.commit()
    return user


def calls(db_session, ticket):
    return events(db_session, ticket, EVENT_TEAMS_CALL) + events(db_session, ticket, EVENT_PHONE_CALL)


# ---- What is shown -------------------------------------------------------------------------------------------


def test_the_page_renders_first_and_loads_the_details_after(client, db_session, desk, graph):
    ticket = worked(db_session, desk)
    page = client.get(f"/tickets/{ticket.number}").text
    assert f'hx-get="/tickets/{ticket.number}/enduser"' in page and 'hx-trigger="load"' in page
    assert "Invented Pensions Clerk" not in page
    assert graph.calls == 0


def test_the_fields_and_call_user_render(client, db_session, desk, graph):
    body = details(client, worked(db_session, desk))
    for text in ("Invented Pensions Clerk", "Imaginary Finance", "Nowhere House", LANDLINE, 'href="tel:+442079460123"', "Call user"):
        assert text in body
    assert 'href="https://teams.microsoft.com/l/call/0/0?users=rowan.vale%2Bwork%40example.com" target="_blank"' in body
    assert "could not be loaded" not in body


def test_a_mobile_number_is_neither_asked_for_nor_shown(client, db_session, desk, graph):
    body = details(client, worked(db_session, desk))
    assert "900456" not in body and "Mobile" not in body
    assert "mobile" not in graph_module.PROFILE_SELECT.lower()


def test_the_real_graph_request_asks_for_the_profile_fields_only_with_the_short_timeout(monkeypatch):
    seen = {}

    def get(url, params=None, headers=None, timeout=None):
        seen.update(url=url, params=params, timeout=timeout)
        return httpx.Response(200, json={"id": OID}, request=httpx.Request("GET", url))

    monkeypatch.setattr(graph_module.httpx, "get", get)
    monkeypatch.setattr(graph_module.GraphClient, "_directory_headers", lambda self: {})
    graph_module.GraphClient().user_profile(OID, 4)
    assert seen["url"].endswith(f"/users/{OID}") and seen["timeout"] == 4
    assert seen["params"] == {"$select": graph_module.PROFILE_SELECT}
    assert set(seen["params"]["$select"].split(",")) >= {"jobTitle", "department", "officeLocation", "businessPhones"}
    assert "mobilePhone" not in seen["params"]["$select"]


def test_blank_fields_are_left_out(client, db_session, desk, graph):
    graph.people[OID] = graph_user(jobTitle=None, department=" ", officeLocation="", businessPhones=[])
    body = details(client, worked(db_session, desk))
    for label in ("Job title", "Department", "Office", "Work phone", "<dl"):
        assert label not in body
    assert "Call user" in body and "could not be loaded" not in body


@pytest.mark.parametrize("change", [{}, {"userType": "Guest"}])
def test_an_outside_sender_and_a_guest_show_nothing_more(client, db_session, desk, graph, change):
    ticket = worked(db_session, desk, requester=EMAIL if change else "someone@outside.example")
    graph.people[OID] = graph_user(**change)
    body = details(client, ticket)
    assert "Call user" not in body and "Invented" not in body and "could not be loaded" not in body
    assert graph.profiles == []


def test_a_guest_known_by_object_id_shows_nothing_more(client, db_session, desk, graph):
    account(db_session)
    graph.people[OID] = graph_user(userType="Guest")
    body = details(client, worked(db_session, desk))
    assert "Call user" not in body and "Invented" not in body


def test_an_anonymised_requester_is_not_asked_about(client, db_session, desk, graph):
    ticket = worked(db_session, desk, requester="anonymised-7@invalid")
    assert "/enduser" not in client.get(f"/tickets/{ticket.number}").text
    body = details(client, ticket)
    assert "could not be loaded" not in body and graph.calls == 0


@pytest.mark.parametrize("failure", [
    httpx.ReadTimeout("slow https://graph.example/users/x"), httpx.ConnectError("down"), ValueError("odd"),
])
@pytest.mark.parametrize("known_id", [True, False])
def test_graph_failing_or_timing_out_falls_back(client, db_session, desk, graph, failure, known_id):
    if known_id:
        account(db_session)
    ticket = worked(db_session, desk)
    graph.fail = failure
    assert client.get(f"/tickets/{ticket.number}").status_code == 200
    body = details(client, ticket)
    assert "The Entra details could not be loaded." in body and "Call user" not in body
    assert [t for _, t in graph.searches + graph.profiles] == [requester_profile.LOOKUP_TIMEOUT]
    graph.fail = None
    assert "Invented Pensions Clerk" in details(client, ticket)  # a failure is not cached


def test_graph_off_falls_back(client, db_session, desk):
    ticket = worked(db_session, desk)
    assert client.get(f"/tickets/{ticket.number}").status_code == 200
    assert "The Entra details could not be loaded." in details(client, ticket)


@pytest.mark.parametrize("number, href", [
    ("+44 (0)20 7946 0123", "tel:+442079460123"), ("(+44) (0)20 7946 0123", "tel:+442079460123"),
    ("0044 (0)20 7946 0123", "tel:+442079460123"), ("020 7946 0123", "tel:02079460123"), ("(020) 7946 0123", "tel:02079460123"),
    ("+44 20 7946 0123 ext. 45", "tel:+442079460123"), ("ask reception", ""),
])
def test_the_phone_link_dials_the_number(number, href):
    assert requester_profile._tel(number) == href


def test_the_browser_keeps_no_copy_of_a_page_showing_details(client, db_session, desk, graph):
    assert 'hx-history="false"' in details(client, worked(db_session, desk))
    assert "hx-history" not in details(client, worked(db_session, desk, requester="someone@outside.example"))


# ---- How the person is found, and the cache -------------------------------------------------------------------


def test_a_known_object_id_is_used_directly(client, db_session, desk, graph):
    account(db_session, email="rowan.old@example.com")  # the address the directory knows nothing of
    ticket = worked(db_session, desk, requester="rowan.old@example.com")
    assert "Invented Pensions Clerk" in details(client, ticket)
    assert graph.searches == [] and graph.profiles == [(OID, requester_profile.LOOKUP_TIMEOUT)]


def test_a_linked_address_is_the_main_person(client, db_session, desk, graph):
    main = account(db_session)
    db_session.add(LinkedIdentity(main_user_id=main.id, email="rowan.home@example.net", method="admin", status="active"))
    db_session.commit()
    assert "Invented Pensions Clerk" in details(client, worked(db_session, desk, requester="rowan.home@example.net"))


def test_two_opens_within_the_cache_time_ask_graph_once(client, db_session, desk, graph, monkeypatch):
    account(db_session)
    ticket = worked(db_session, desk)
    clock = [1000.0]
    monkeypatch.setattr(requester_profile.time, "monotonic", lambda: clock[0])
    details(client, ticket)
    clock[0] += requester_profile.CACHE_SECONDS - 1
    assert "Invented Pensions Clerk" in details(client, ticket)
    assert graph.calls == 1
    clock[0] += 2
    details(client, ticket)
    assert graph.calls == 2


def test_the_address_path_is_cached_too(client, db_session, desk, graph):
    ticket = worked(db_session, desk)
    details(client, ticket)
    details(client, ticket)
    assert (len(graph.searches), len(graph.profiles)) == (1, 1)


def test_the_cache_is_bounded(monkeypatch):
    monkeypatch.setattr(requester_profile, "CACHE_SIZE", 3)
    for n in range(10):
        requester_profile._remember(("oid", str(n)), None)
    assert list(requester_profile._cache) == [("oid", "7"), ("oid", "8"), ("oid", "9")]


def test_nothing_from_the_profile_is_stored_or_logged(client, db_session, desk, graph, caplog):
    account(db_session, job_title=None)
    ticket = worked(db_session, desk)
    with caplog.at_level(logging.DEBUG):
        details(client, ticket)
        assert client.post(f"/tickets/{ticket.number}/call/phone").status_code == 204
        requester_profile.clear_cache()
        graph.fail = httpx.ReadTimeout(f"https://graph.example/users/{OID}")
        details(client, ticket)
    db_session.expire_all()
    stored = " ".join(str(dict(row._mapping)) for table in SQLModel.metadata.sorted_tables for row in db_session.execute(table.select()))
    logged = " ".join(r.getMessage() for r in caplog.records)
    for secret in SECRETS + (UPN,):
        assert secret not in stored and secret not in logged
    assert OID not in logged.replace("testserver", "")


# ---- Call user ------------------------------------------------------------------------------------------------


@pytest.mark.parametrize("kind, event_type, words", [
    ("teams", EVENT_TEAMS_CALL, "Started a Teams call to the requester"),
    ("phone", EVENT_PHONE_CALL, "Started a phone call to the requester"),
])
def test_a_click_records_one_event_by_the_agent(client, db_session, desk, graph, kind, event_type, words):
    ticket = worked(db_session, desk)
    body = details(client, ticket)
    assert f'data-call-log="/tickets/{ticket.number}/call/{kind}"' in body
    assert calls(db_session, ticket) == []  # opening the box records nothing
    for _ in range(2):  # a double click
        assert client.post(f"/tickets/{ticket.number}/call/{kind}").status_code == 204
    [event] = calls(db_session, ticket)
    assert (event.event_type, event.actor_email) == (event_type, "agent@example.com")
    assert (event.from_value, event.to_value, event.detail) == (None, None, None)
    assert words in client.get(f"/tickets/{ticket.number}").text
    assert words in client.get("/tickets/activity").text


def test_a_later_click_is_another_call(client, db_session, desk, graph):
    ticket = worked(db_session, desk)
    client.post(f"/tickets/{ticket.number}/call/teams")
    [first] = calls(db_session, ticket)
    first.created_at = datetime.now(timezone.utc) - timedelta(seconds=requester_profile.DOUBLE_CLICK_SECONDS + 5)
    db_session.add(first)
    db_session.commit()
    client.post(f"/tickets/{ticket.number}/call/teams")
    assert len(calls(db_session, ticket)) == 2


def test_call_user_is_absent_for_a_disabled_person(client, db_session, desk, graph):
    account(db_session)
    graph.people[OID] = graph_user(accountEnabled=False)
    body = details(client, worked(db_session, desk))
    assert "Invented Pensions Clerk" in body and "Call user" not in body


def test_someone_who_only_reads_the_ticket_sees_details_but_cannot_call(client, db_session, desk, graph):
    other = create_team(db_session, "Other team")
    ticket = new_ticket(db_session, other, requester=EMAIL)  # untriaged: any agent reads it, only its team works it
    body = details(client, ticket)
    assert "Invented Pensions Clerk" in body and LANDLINE in body
    assert "Call user" not in body and "tel:" not in body
    for kind in ("teams", "phone"):
        assert client.post(f"/tickets/{ticket.number}/call/{kind}").status_code == 403
    assert calls(db_session, ticket) == []


def test_an_agent_without_access_reaches_neither(client, db_session, desk, graph):
    ticket = worked(db_session, create_team(db_session, "Other team"))
    assert client.get(f"/tickets/{ticket.number}/enduser").status_code == 403
    assert client.post(f"/tickets/{ticket.number}/call/teams").status_code == 403
    assert graph.calls == 0 and calls(db_session, ticket) == []


@pytest.mark.parametrize("who", [EMAIL, "follower@example.com"])
def test_the_requester_and_followers_never_reach_or_see_any_of_it(client, db_session, desk, graph, who):
    ticket = worked(db_session, desk)
    db_session.add(TicketFollower(ticket_id=ticket.id, email="follower@example.com", added_by_email="agent@example.com"))
    db_session.commit()
    client.post(f"/tickets/{ticket.number}/call/teams")
    set_role(db_session, login_as(client, who), UserRole.END_USER)
    assert client.get(f"/tickets/{ticket.number}/enduser").status_code == 403
    assert client.post(f"/tickets/{ticket.number}/call/phone").status_code == 403
    page = client.get(f"/portal/{ticket.number}")
    assert page.status_code == 200, page.text
    assert "Teams call" not in page.text and "Started a" not in page.text
    assert requester_visible_messages(db_session, ticket) == []
    assert graph.calls == 0 and len(calls(db_session, ticket)) == 1


def test_the_call_events_are_agent_work_in_team_activity():
    assert {EVENT_TEAMS_CALL, EVENT_PHONE_CALL} <= set(AGENT_ONLY_EVENTS)


def test_nothing_is_written_to_the_audit_log_by_opening(client, db_session, desk, graph):
    ticket = worked(db_session, desk)
    before = len(db_session.exec(select(AuditLog)).all()), len(db_session.exec(select(TicketEvent)).all())
    details(client, ticket)
    db_session.expire_all()
    assert (len(db_session.exec(select(AuditLog)).all()), len(db_session.exec(select(TicketEvent)).all())) == before
