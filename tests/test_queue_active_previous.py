"""The agent queue's Active / Previous switch (#483): finished tickets are hidden by default, the tabs work inside the chosen
side, and a search covers both sides. Who sees what is still decided in app/visibility.py."""

import re
from datetime import datetime, timedelta, timezone

from app import pagination
from app.models import FINISHED_STATUSES, TicketStatus
from app.routers import tickets as tickets_router
from tests.conftest import create_category, create_team
from tests.test_queue_page import figures, triaged
from tests.test_triage import agent, new_ticket

NOW = datetime.now(timezone.utc)


def subjects(page: str) -> list[str]:
    return re.findall(r'<a class="subj" href="[^"]*">([^<]*)</a>', page)


def desk_agent(client, db_session):
    desk = create_team(db_session, "Desk")
    category = create_category(db_session, desk, "Hardware")
    agent_id = agent(client, db_session, member_of=[desk])
    return desk, category, agent_id


def mixed(db_session, desk, category, me):
    """Active: Open, In progress, Awaiting user (mine) and an untriaged one; finished: two Resolved, one Closed."""
    triaged(db_session, desk, category, "A-open", status=TicketStatus.OPEN)
    triaged(db_session, desk, category, "A-mine", status=TicketStatus.IN_PROGRESS, assigned_agent_id=me)
    triaged(db_session, desk, category, "A-waiting", status=TicketStatus.AWAITING_USER)
    fresh = new_ticket(db_session, desk)
    fresh.subject = "A-untriaged"
    db_session.add(fresh)
    triaged(db_session, desk, category, "P-old", status=TicketStatus.RESOLVED, resolved_at=NOW - timedelta(days=9))
    triaged(db_session, desk, category, "P-mine", status=TicketStatus.RESOLVED, resolved_at=NOW - timedelta(days=5), assigned_agent_id=me)
    # Closed after being resolved: the later of the two moments counts, so this is the most recent.
    triaged(db_session, desk, category, "P-closed", status=TicketStatus.CLOSED, resolved_at=NOW - timedelta(days=7), closed_at=NOW - timedelta(days=1))
    db_session.commit()


ACTIVE = {"A-open", "A-mine", "A-waiting", "A-untriaged"}


def test_active_is_the_default_and_hides_finished_tickets(client, db_session):
    desk, category, me = desk_agent(client, db_session)
    mixed(db_session, desk, category, me)

    for params in ({}, {"view": ""}, {"view": "active"}):
        assert set(subjects(client.get("/tickets", params=params).text)) == ACTIVE


def test_previous_lists_only_finished_most_recently_finished_first(client, db_session):
    desk, category, me = desk_agent(client, db_session)
    mixed(db_session, desk, category, me)

    page = client.get("/tickets", params={"view": "previous"}).text
    assert subjects(page) == ["P-closed", "P-mine", "P-old"]
    assert "Showing 3 of 3" in page


def test_the_header_sorts_work_on_previous(client, db_session):
    desk, category, me = desk_agent(client, db_session)
    mixed(db_session, desk, category, me)

    page = client.get("/tickets", params={"view": "previous", "sort": "number", "dir": "asc"}).text
    assert subjects(page) == ["P-old", "P-mine", "P-closed"]


def test_mine_works_inside_the_side_and_untriaged_is_not_offered_on_previous(client, db_session):
    desk, category, me = desk_agent(client, db_session)
    mixed(db_session, desk, category, me)

    assert subjects(client.get("/tickets", params={"mine": "true"}).text) == ["A-mine"]
    previous = client.get("/tickets", params={"mine": "true", "view": "previous"}).text
    assert subjects(previous) == ["P-mine"]
    assert "Untriaged" not in re.sub(r"<[^>]+>", " ", previous.split('aria-label="Queue views"')[1].split("</nav>")[0])
    active_tabs = client.get("/tickets").text.split('aria-label="Queue views"')[1].split("</nav>")[0]
    assert "Untriaged" in active_tabs


def test_the_tab_counts_follow_the_side_and_the_switch_shows_the_active_count(client, db_session):
    desk, category, me = desk_agent(client, db_session)
    mixed(db_session, desk, category, me)

    active = client.get("/tickets").text
    assert figures(active)["All I can see"] == 4 and figures(active)["My queue"] == 1 and figures(active)["Untriaged"] == 1
    assert figures(active)["breached"] == 0 and figures(active)["untriaged"] == 1
    assert re.search(r'<a class="on" aria-current="true" href="[^"]*">Active <span class="chip t-gray">4</span></a>', active)
    previous = client.get("/tickets", params={"view": "previous"}).text
    assert figures(previous)["All I can see"] == 3 and figures(previous)["My queue"] == 1 and "Untriaged <" not in previous.split("</nav>")[0]
    # Active keeps its count on the switch while Previous is the side shown; Previous itself shows none.
    assert re.search(r'<a href="[^"]*">Active <span class="chip t-gray">4</span></a>', previous)
    assert re.search(r'<a class="on" aria-current="true" href="[^"]*">Previous</a>', previous)
    assert figures(previous)["untriaged"] == 1  # the header figures still count unfinished tickets


def test_the_switch_links_are_two_links_and_active_has_no_parameter(client, db_session):
    desk, category, me = desk_agent(client, db_session)
    mixed(db_session, desk, category, me)

    page = client.get("/tickets", params={"mine": "true", "view": "previous"}).text
    switch = page.split('aria-label="Active or previous tickets"')[1].split("</nav>")[0]
    hrefs = re.findall(r'href="([^"]*)"', switch)
    assert hrefs == ["/tickets?mine=true", "/tickets?view=previous&amp;mine=true"] or hrefs == ["/tickets?mine=true", "/tickets?mine=true&amp;view=previous"]
    # the tabs on Previous keep the side
    tabs = page.split('aria-label="Queue views"')[1].split("</nav>")[0]
    assert all("view=previous" in href for href in re.findall(r'href="([^"]*)"', tabs))


def test_a_search_covers_both_sides_active_matches_first(client, db_session):
    desk, category, me = desk_agent(client, db_session)
    triaged(db_session, desk, category, "printer old fault", status=TicketStatus.RESOLVED, resolved_at=NOW - timedelta(days=3))
    triaged(db_session, desk, category, "printer closed fault", status=TicketStatus.CLOSED, closed_at=NOW - timedelta(days=1))
    triaged(db_session, desk, category, "printer new fault", status=TicketStatus.OPEN)
    triaged(db_session, desk, category, "scanner fault", status=TicketStatus.OPEN)

    for side in ({}, {"view": "previous"}):
        page = client.get("/tickets", params={"q": "printer", **side}).text
        assert subjects(page) == ["printer new fault", "printer closed fault", "printer old fault"]
        assert "Showing 3 of 3, including finished tickets" in page
    # without a search the line does not say it
    assert "including finished" not in client.get("/tickets").text


def test_a_search_for_a_resolved_tickets_number_finds_it_from_active(client, db_session):
    desk, category, me = desk_agent(client, db_session)
    done = triaged(db_session, desk, category, "Quiet one", status=TicketStatus.RESOLVED, resolved_at=NOW)
    page = client.get("/tickets", params={"q": str(done.number)}).text
    assert subjects(page) == ["Quiet one"] and "including finished tickets" in page


def test_an_explicit_status_still_applies_to_a_search(client, db_session):
    desk, category, me = desk_agent(client, db_session)
    triaged(db_session, desk, category, "printer open", status=TicketStatus.OPEN)
    triaged(db_session, desk, category, "printer done", status=TicketStatus.RESOLVED, resolved_at=NOW)

    assert subjects(client.get("/tickets", params={"q": "printer", "status": "open"}).text) == ["printer open"]
    page = client.get("/tickets", params={"q": "printer", "status": "resolved"}).text
    assert subjects(page) == ["printer done"] and "including finished tickets" in page
    assert "including finished" not in client.get("/tickets", params={"q": "printer", "status": "open"}).text


def test_the_status_filter_follows_the_side(client, db_session):
    desk_agent(client, db_session)

    previous = client.get("/tickets", params={"view": "previous"}).text.split('name="status"')[1].split("</select>")[0]
    assert re.findall(r'<option value="([^"]*)"', previous) == ["", "resolved", "closed"]
    active = client.get("/tickets").text.split('name="status"')[1].split("</select>")[0]
    values = re.findall(r'<option value="([^"]*)"', active)
    assert "awaiting_user_acknowledged" in values and not {"resolved", "closed", "active"} & set(values)


def test_the_old_not_finished_link_means_the_active_side(client, db_session):
    desk, category, me = desk_agent(client, db_session)
    mixed(db_session, desk, category, me)

    page = client.get("/tickets", params={"status": "active"}).text
    assert set(subjects(page)) == ACTIVE
    assert '<option value="" selected>' in page or '<option value="">Any status</option>' in page
    assert re.search(r'<a class="on" aria-current="true" href="[^"]*">Active', page)


def test_an_unknown_view_is_a_422(client, db_session):
    desk_agent(client, db_session)
    assert client.get("/tickets", params={"view": "archive"}).status_code == 422


def test_visibility_is_unchanged_by_the_side(client, db_session):
    desk, category, me = desk_agent(client, db_session)
    other = create_team(db_session, "Networks")
    other_category = create_category(db_session, other, "Wi-Fi")
    triaged(db_session, desk, category, "Mine done", status=TicketStatus.CLOSED, closed_at=NOW)
    triaged(db_session, other, other_category, "Not mine done", status=TicketStatus.CLOSED, closed_at=NOW)
    assert subjects(client.get("/tickets", params={"view": "previous"}).text) == ["Mine done"]
    assert subjects(client.get("/tickets", params={"q": "done"}).text) == ["Mine done"]


def test_the_side_survives_a_live_filter_swap_paging_and_sorting(client, db_session, monkeypatch):
    real = pagination.paginate

    def two_to_a_page(*args):
        page = real(*args)
        page.size = 2
        return page

    monkeypatch.setattr(pagination, "PAGE_SIZE", 2)
    monkeypatch.setattr(tickets_router, "paginate", two_to_a_page)
    desk, category, me = desk_agent(client, db_session)
    for n in range(5):
        triaged(db_session, desk, category, f"P-{n}", status=TicketStatus.RESOLVED, resolved_at=NOW - timedelta(days=n))
    triaged(db_session, desk, category, "A-one", status=TicketStatus.OPEN)

    page = client.get("/tickets", params={"view": "previous"}).text
    assert subjects(page) == ["P-0", "P-1"]
    # the filter form carries the side, so a live-filter swap stays on it
    form = page.split('id="queue-filters"')[1].split("</form>")[0]
    assert '<input type="hidden" name="view" value="previous" />' in form
    link = re.search(r'<a href="([^"]*)"[^>]*>Next', page).group(1).replace("&amp;", "&")
    assert "view=previous" in link and subjects(client.get("/tickets" + link).text) == ["P-2", "P-3"]
    header = re.search(r'href="([^"]*)"[^>]*>\s*Ticket', page).group(1).replace("&amp;", "&")
    assert "view=previous" in header
    swap = client.get(
        "/tickets", params={"view": "previous", "status": "resolved"},
        headers={"HX-Request": "true", "HX-Target": "queue-results", "HX-Trigger": "queue-filters"},
    ).text
    assert "<html" not in swap and "A-one" not in swap and subjects(swap) == ["P-0", "P-1"]


def test_the_wording_is_defined_once():
    from app.status_display import VIEW_ACTIVE_LABEL, VIEW_PREVIOUS_LABEL

    assert (VIEW_ACTIVE_LABEL, VIEW_PREVIOUS_LABEL) == ("Active", "Previous")
    assert not any(s in FINISHED_STATUSES for s in (TicketStatus.OPEN, TicketStatus.IN_PROGRESS))


def test_an_explicit_status_moves_the_page_to_its_side(client, db_session):
    desk, category, me = desk_agent(client, db_session)
    mixed(db_session, desk, category, me)

    # an old `?status=resolved` link (no view) lands on Previous, not on an empty Active list
    page = client.get("/tickets", params={"status": "resolved"}).text
    assert set(subjects(page)) == {"P-old", "P-mine"} and re.search(r'<a class="on" aria-current="true" href="[^"]*">Previous', page)
    # an Active-only status beats a stale view=previous
    assert subjects(client.get("/tickets", params={"status": "awaiting_user", "view": "previous"}).text) == ["A-waiting"]
    assert subjects(client.get("/tickets", params={"status": "awaiting_user_acknowledged", "view": "previous"}).text) == []


def test_untriaged_is_ignored_on_previous(client, db_session):
    desk, category, me = desk_agent(client, db_session)
    mixed(db_session, desk, category, me)
    assert subjects(client.get("/tickets", params={"untriaged": "true", "view": "previous"}).text) == ["P-closed", "P-mine", "P-old"]
