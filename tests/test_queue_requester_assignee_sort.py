"""The queue's Requester and Assignee header sorts, and the sort arrow staying on the header's line (#393)."""

import re
from pathlib import Path

from app import pagination
from app.models import User, UserRole
from app.routers import tickets as tickets_router
from tests.conftest import create_category, create_team
from tests.test_queue_page import triaged
from tests.test_queue_status_sort import desk_agent, subjects


def person(db_session, email, name):
    user = User(email=email, display_name=name, role=UserRole.AGENT)
    db_session.add(user)
    db_session.commit()
    return user


def test_requester_sorts_a_to_z_and_back_ignoring_case_and_leading_spaces(client, db_session):
    desk, category, _ = desk_agent(client, db_session)
    for subject, who in (("one", "  Zed@example.com"), ("two", "amy@example.com"), ("three", "Bob@example.com"), ("four", "bob@example.com")):
        triaged(db_session, desk, category, subject, requester_email=who)
    assert subjects(client.get("/tickets", params={"sort": "requester"}).text) == ["two", "three", "four", "one"]
    # Equal addresses (Bob and bob) tie-break on id in the same direction.
    assert subjects(client.get("/tickets", params={"sort": "requester", "dir": "desc"}).text) == ["one", "four", "three", "two"]


def test_assignee_sorts_by_name_with_unassigned_last_both_ways(client, db_session):
    desk, category, me = desk_agent(client, db_session)
    ann, bea = person(db_session, "ann@example.com", "ann Adams"), person(db_session, "bea@example.com", "Bea Brown")
    nameless = person(db_session, "carl@example.com", "")
    triaged(db_session, desk, category, "bea", assigned_agent_id=bea.id)
    triaged(db_session, desk, category, "none")
    triaged(db_session, desk, category, "ann", assigned_agent_id=ann.id)
    triaged(db_session, desk, category, "carl", assigned_agent_id=nameless.id)  # no name: the email stands in
    assert subjects(client.get("/tickets", params={"sort": "assignee"}).text) == ["ann", "bea", "carl", "none"]
    assert subjects(client.get("/tickets", params={"sort": "assignee", "dir": "desc"}).text) == ["carl", "bea", "ann", "none"]


def test_assignee_sort_is_stable_across_two_pages(client, db_session, monkeypatch):
    real = pagination.paginate

    def two_to_a_page(*args):
        page = real(*args)
        page.size = 2
        return page

    monkeypatch.setattr(pagination, "PAGE_SIZE", 2)
    monkeypatch.setattr(tickets_router, "paginate", two_to_a_page)
    desk, category, _ = desk_agent(client, db_session)
    ann = person(db_session, "ann@example.com", "Ann")
    for n in range(5):
        triaged(db_session, desk, category, f"T{n}", assigned_agent_id=ann.id if n % 2 else None, requester_email="same@example.com")
    for sort in ("assignee", "requester"):
        seen = []
        for page in (1, 2, 3):
            seen += subjects(client.get("/tickets", params={"sort": sort, "page": page}).text)
        assert sorted(seen) == [f"T{n}" for n in range(5)], sort


def test_the_assignee_sort_shows_the_same_tickets_as_the_unsorted_queue(client, db_session):
    desk, category, me = desk_agent(client, db_session)
    other = create_team(db_session, "Other")
    other_category = create_category(db_session, other, "Network")
    ann = person(db_session, "ann@example.com", "Ann")
    for n in range(3):
        triaged(db_session, desk, category, f"mine{n}", assigned_agent_id=ann.id)
    triaged(db_session, desk, category, "loose")
    triaged(db_session, other, other_category, "hidden", assigned_agent_id=ann.id)  # another team's: not visible to me
    plain = client.get("/tickets").text
    assert len(subjects(plain)) == 4
    for params in ({"sort": "assignee"}, {"sort": "assignee", "dir": "desc"}, {"sort": "requester"}):
        sorted_page = client.get("/tickets", params=params).text
        assert sorted(subjects(sorted_page)) == sorted(subjects(plain))
        assert "hidden" not in subjects(sorted_page) and "Showing 4 of 4" in sorted_page


def test_both_headers_carry_aria_sort_and_keep_the_filters_and_the_arrow_stays_on_the_line(client, db_session):
    desk, category, _ = desk_agent(client, db_session)
    triaged(db_session, desk, category, "x")
    for key, label in (("requester", "Requester"), ("assignee", "Assignee")):
        page = client.get("/tickets", params={"sort": key, "status": "open", "q": "x"}).text
        assert page.count("aria-sort=") == 1
        assert re.search(rf'<th scope="col" aria-sort="ascending">\s*<a class="th-sort" href="[^"]*sort={key}[^"]*dir=desc[^>]*>{label}', page)
        other = "assignee" if key == "requester" else "requester"
        link = re.search(rf'<a class="th-sort" href="([^"]*sort={other}[^"]*)"', page).group(1).replace("&amp;", "&")
        assert "status=open" in link and "q=x" in link
        assert f'value="{key}"' in page
    assert "Sorted by requester, A to Z." in client.get("/tickets", params={"sort": "requester"}).text
    assert "Sorted by assignee, Z to A, unassigned tickets last." in client.get("/tickets", params={"sort": "assignee", "dir": "desc"}).text
    assert client.get("/tickets", params={"sort": "owner"}).status_code == 422
    # Label and arrow share the one nowrap link (the look itself is checked in a browser).
    css = (Path(__file__).parent.parent / "app" / "static" / "styles.css").read_text(encoding="utf-8")
    assert re.search(r"\.th-sort\s*\{[^}]*white-space:\s*nowrap", css)
