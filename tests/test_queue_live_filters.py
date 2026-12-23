"""The queue's live filters, header sorts and results-only swap (#389). Visibility stays in app/visibility.py; these
tests check that ordering and the partial never widen it."""

import re
from datetime import datetime, timedelta, timezone

import pytest

from app import pagination
from app.routers import tickets as tickets_router
from tests.conftest import create_category, create_team
from tests.test_queue_page import triaged
from tests.test_queue_status_sort import desk_agent, subjects
from tests.test_triage import new_ticket

NOW = datetime.now(timezone.utc)
HX_RESULTS = {"HX-Request": "true", "HX-Target": "queue-results"}


def seed(db_session, desk, category):
    """A: oldest number, P3, updated last, reported newest. B: P1, reported oldest. C: P2. U: untriaged (no priority)."""
    a = triaged(db_session, desk, category, "A", priority="p3", updated_at=NOW - timedelta(days=1), reported_at=NOW - timedelta(hours=1))
    b = triaged(db_session, desk, category, "B", priority="p1", updated_at=NOW - timedelta(days=3), reported_at=NOW - timedelta(days=9))
    c = triaged(db_session, desk, category, "C", priority="p2", updated_at=NOW - timedelta(days=2), reported_at=NOW - timedelta(days=4))
    u = new_ticket(db_session, desk)
    u.subject, u.updated_at, u.reported_at = "U", NOW - timedelta(days=4), NOW - timedelta(days=2)
    db_session.add(u)
    db_session.commit()
    return a, b, c, u


@pytest.mark.parametrize(
    "params, expected",
    [
        ({"sort": "number"}, ["U", "C", "B", "A"]),  # newest number first by default
        ({"sort": "number", "dir": "asc"}, ["A", "B", "C", "U"]),
        ({"sort": "priority"}, ["B", "C", "A", "U"]),  # P1 first, untriaged last
        ({"sort": "priority", "dir": "desc"}, ["A", "C", "B", "U"]),  # untriaged still last
        ({"sort": "updated"}, ["A", "C", "B", "U"]),
        ({"sort": "updated", "dir": "asc"}, ["U", "B", "C", "A"]),
        ({"sort": "reported"}, ["A", "U", "C", "B"]),  # newest reported first
        ({"sort": "reported", "dir": "asc"}, ["B", "C", "U", "A"]),
    ],
)
def test_each_sort_and_direction_orders_the_list(client, db_session, params, expected):
    desk, category, _ = desk_agent(client, db_session)
    seed(db_session, desk, category)
    assert subjects(client.get("/tickets", params=params).text) == expected


def test_breach_sort_flips_with_dir(client, db_session):
    desk, category, _ = desk_agent(client, db_session)
    for name, days in (("S", 1), ("M", 3), ("L", 6)):
        triaged(db_session, desk, category, name, resolution_due_at=NOW + timedelta(days=days), first_responded_at=NOW, created_at=NOW - timedelta(days=9))
    assert subjects(client.get("/tickets", params={"sort": "breach"}).text) == ["S", "M", "L"]
    assert subjects(client.get("/tickets", params={"sort": "breach", "dir": "desc"}).text) == ["L", "M", "S"]


def test_a_blank_sort_stays_the_queue_order_and_unknown_values_are_422(client, db_session):
    desk_agent(client, db_session)
    assert client.get("/tickets", params={"sort": "", "dir": ""}).status_code == 200
    assert client.get("/tickets", params={"sort": "number", "dir": "sideways"}).status_code == 422
    assert client.get("/tickets", params={"sort": "owner"}).status_code == 422


def test_a_sort_is_stable_across_two_pages(client, db_session, monkeypatch):
    real = pagination.paginate

    def two_to_a_page(*args):
        page = real(*args)
        page.size = 2
        return page

    monkeypatch.setattr(pagination, "PAGE_SIZE", 2)
    monkeypatch.setattr(tickets_router, "paginate", two_to_a_page)
    desk, category, _ = desk_agent(client, db_session)
    same = NOW - timedelta(days=1)
    for n in range(5):  # every sort value ties, so only the id tie-break keeps the pages from repeating or skipping
        triaged(db_session, desk, category, f"T{n}", priority="p2", updated_at=same, reported_at=same)
    for sort in ("priority", "updated", "reported", "number"):
        seen = []
        for page in (1, 2, 3):
            seen += subjects(client.get("/tickets", params={"sort": sort, "page": page}).text)
        assert sorted(seen) == [f"T{n}" for n in range(5)], sort


def test_headers_carry_aria_sort_and_links_keep_the_filters(client, db_session):
    desk, category, _ = desk_agent(client, db_session)
    seed(db_session, desk, category)
    page = client.get("/tickets", params={"sort": "priority", "status": "open", "q": "A"}).text
    assert page.count("aria-sort=") == 1
    assert re.search(r'<th scope="col" aria-sort="ascending">\s*<a class="th-sort" href="[^"]*dir=desc', page)
    link = re.search(r'<a class="th-sort" href="([^"]*sort=number[^"]*)"', page).group(1).replace("&amp;", "&")
    assert "status=open" in link and "q=A" in link and "dir=desc" in link and "page" not in link
    # One click on the current column flips it; the new column starts at its own default.
    flipped = client.get("/tickets", params={"sort": "reported"}).text
    assert 'aria-sort="descending"' in flipped and "sort=reported&amp;dir=asc" in flipped


def test_the_reported_column_shows_reported_at_not_created_at(client, db_session):
    desk, category, _ = desk_agent(client, db_session)
    ticket = triaged(db_session, desk, category, "Backdated", reported_at=datetime(2026, 3, 4, 9, 30, tzinfo=timezone.utc), created_at=NOW)
    page = client.get("/tickets").text
    assert "Reported" in page
    assert re.search(r"0?4 Mar[^<]*09:30", page) and ticket.reported_at.year == 2026
    assert '<option value="reported">Reported</option>' in page


def test_the_sort_select_lists_the_same_choices_as_the_headers(client, db_session):
    desk_agent(client, db_session)
    page = client.get("/tickets", params={"sort": "number"}).text
    for key, label in (("number", "Ticket number"), ("priority", "Priority"), ("updated", "Last updated"), ("breach", "Time to breach"), ("reported", "Reported"), ("requester", "Requester"), ("assignee", "Assignee")):
        assert f'value="{key}"' in page and label in page
    assert "Sorted by ticket number, newest first." in page


# ---- The results-only response -------------------------------------------------------------------------------


def test_an_htmx_request_for_the_results_gets_only_the_results(client, db_session):
    desk, category, _ = desk_agent(client, db_session)
    seed(db_session, desk, category)
    params = {"sort": "priority", "status": "open"}
    full = client.get("/tickets", params=params).text
    partial = client.get("/tickets", params=params, headers=HX_RESULTS).text
    assert "<h1>Queue</h1>" not in partial and "<nav" not in partial and "<html" not in partial.lower()
    assert "Showing" in partial and 'id="queue-intro"' in partial
    assert subjects(partial) == subjects(full) and subjects(partial)
    assert "breached</span>" not in partial  # the header figures are not redrawn


def test_the_sort_select_is_redrawn_for_a_header_click_but_not_for_the_select(client, db_session):
    desk_agent(client, db_session)
    header = client.get("/tickets", params={"sort": "reported"}, headers=HX_RESULTS).text
    assert 'id="queue-sort-field" hx-swap-oob="true"' in header
    select = client.get("/tickets", params={"sort": "reported"}, headers={**HX_RESULTS, "HX-Trigger": "queue-filters"}).text
    assert "queue-sort-field" not in select and 'id="queue-intro" hx-swap-oob="true"' in select


def test_a_direction_survives_a_filter_change_but_not_a_new_column(client, db_session):
    desk, category, _ = desk_agent(client, db_session)
    seed(db_session, desk, category)
    page = client.get("/tickets", params={"sort": "reported", "dir": "asc"}).text
    assert '<input type="hidden" name="sorted_by" value="reported" /><input type="hidden" name="dir" value="asc" />' in page
    # The form sends sorted_by and dir with the filters: the same column keeps its direction ...
    kept = client.get("/tickets", params={"sort": "reported", "dir": "asc", "sorted_by": "reported", "status": ""}, headers=HX_RESULTS).text
    assert subjects(kept) == ["B", "C", "U", "A"]
    # ... and a Sort select change to another column starts at that column's default.
    moved = client.get("/tickets", params={"sort": "number", "dir": "asc", "sorted_by": "reported"}, headers=HX_RESULTS).text
    assert subjects(moved) == ["U", "C", "B", "A"]


def test_a_boosted_or_other_target_request_gets_the_full_page(client, db_session):
    desk_agent(client, db_session)
    boosted = client.get("/tickets", headers={**HX_RESULTS, "HX-Boosted": "true"}).text
    assert "<h1>Queue</h1>" in boosted
    assert "<h1>Queue</h1>" in client.get("/tickets", headers={"HX-Request": "true", "HX-Target": "other"}).text
    restore = client.get("/tickets", headers={**HX_RESULTS, "HX-History-Restore-Request": "true"}).text
    assert "<h1>Queue</h1>" in restore and "<html" in restore.lower()


def test_the_plain_form_still_filters_and_the_form_is_live(client, db_session):
    desk, category, _ = desk_agent(client, db_session)
    seed(db_session, desk, category)
    page = client.get("/tickets", params={"team_id": str(desk.id), "source": "", "status": "", "sort": "number", "dir": "asc"}).text
    assert subjects(page) == ["A", "B", "C", "U"]
    assert 'method="get" action="/tickets"' in page and 'hx-get="/tickets"' in page and 'hx-trigger="change"' in page
    assert 'hx-target="#queue-results"' in page and 'hx-push-url="true"' in page
    assert '<div id="queue-results">' in page


def test_a_sorted_filtered_htmx_request_never_shows_another_teams_ticket(client, db_session):
    desk, category, _ = desk_agent(client, db_session)
    other = create_team(db_session, "Networks")
    other_category = create_category(db_session, other, "Wi-Fi")
    triaged(db_session, desk, category, "Mine")
    triaged(db_session, other, other_category, "Not mine")
    for sort in ("number", "priority", "updated", "reported", "breach"):
        for direction in ("asc", "desc"):
            for extra in ({}, {"team_id": str(other.id)}, {"q": "mine"}):
                body = client.get("/tickets", params={"sort": sort, "dir": direction, **extra}, headers=HX_RESULTS).text
                assert "Not mine" not in body


def test_pagination_links_carry_hx_get_and_keep_sort_and_filters(client, db_session, monkeypatch):
    real = pagination.paginate

    def two_to_a_page(*args):
        page = real(*args)
        page.size = 2
        return page

    monkeypatch.setattr(pagination, "PAGE_SIZE", 2)
    monkeypatch.setattr(tickets_router, "paginate", two_to_a_page)
    desk, category, _ = desk_agent(client, db_session)
    for n in range(5):
        triaged(db_session, desk, category, f"P{n}")
    page = client.get("/tickets", params={"sort": "number", "dir": "asc", "status": "open"}).text
    nxt = re.search(r'<a href="([^"]*)" hx-get="/tickets([^"]*)" hx-target="#queue-results"[^>]*>Next', page)
    assert nxt and nxt.group(1) == nxt.group(2)
    assert "sort=number" in nxt.group(1) and "dir=asc" in nxt.group(1) and "status=open" in nxt.group(1) and "page=2" in nxt.group(1)
