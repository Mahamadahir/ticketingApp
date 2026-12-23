"""The shared list macros (app/templates/_list_macros.html), the route helpers (app/list_views.py) and the pages moved onto
them (#390): live filters that swap only the results, header sort where a page has one, and the same rows in the full page
and the partial. The queue's own behaviour is in test_queue_live_filters.py."""

import re
from datetime import datetime, timedelta, timezone

import pytest
from fastapi import HTTPException
from starlette.requests import Request

from app import list_views
from app.audit import log_action
from app.models import UserRole
from app.templating import templates
from tests.conftest import login_as, set_role
from tests.test_feedback_views import desk_with_feedback  # noqa: F401  (a fixture)

NOW = datetime.now(timezone.utc)


def render(source: str, **context) -> str:
    return templates.env.from_string('{% from "_list_macros.html" import filter_bar, sort_header, status_chip, priority_chip, results %}' + source).render(**context)


def link(key, direction):
    return f"/x?status=open&sort={key}&dir={direction}"


# ---- The macros ---------------------------------------------------------------------------------------------------


def test_sort_header_marks_only_the_current_column_and_flips_it():
    current = render('{{ sort_header("Time", "time", "time", "asc", link, "res", "desc") }}', link=link)
    assert 'aria-sort="ascending"' in current and "&uarr;" in current
    assert 'href="/x?status=open&amp;sort=time&amp;dir=desc"' in current  # one click on the current column flips it
    assert 'hx-target="#res"' in current and 'hx-push-url="true"' in current and 'hx-get="/x?status=open&amp;sort=time&amp;dir=desc"' in current
    other = render('{{ sort_header("Rating", "rating", "time", "asc", link, "res", "desc") }}', link=link)
    assert "aria-sort" not in other and "&uarr;" not in other and "&darr;" not in other
    assert "sort=rating&amp;dir=desc" in other and "status=open" in other  # another column starts at its default, filters kept
    assert 'aria-sort="descending"' in render('{{ sort_header("Time", "time", "time", "desc", link, "res") }}', link=link)


def test_filter_bar_is_a_live_get_form_with_the_pages_fields_inside():
    html = render('{% call filter_bar("/admin/feedback", "feedback-results", "Filter feedback") %}<input name="q" />{% endcall %}')
    assert 'class="filter-bar" method="get" action="/admin/feedback"' in html and 'role="search"' in html and 'aria-label="Filter feedback"' in html
    assert 'hx-get="/admin/feedback"' in html and 'hx-trigger="change"' in html and 'hx-target="#feedback-results"' in html and 'hx-push-url="true"' in html
    assert '<input name="q" />' in html and "<noscript>" in html
    custom = render('{% call filter_bar("/a", "r", "L", cls="queue-filters", id="f") %}{% endcall %}')
    assert 'class="queue-filters"' in custom and 'id="f"' in custom


def test_chips_use_the_one_status_and_priority_markup():
    class T:
        status, priority, triaged_at, merged_into_id = "awaiting_user", "p1", NOW, None

    assert 'class="chip t-amber">Awaiting user</span>' in render("{{ status_chip(t) }}", t=T)
    assert 'class="chip t-gray chip-strong">P1</span>' in render("{{ priority_chip(t) }}", t=T)  # neutral, P1 bold (#422)
    T.priority = "p2"
    assert 'class="chip t-gray">P2</span>' in render("{{ priority_chip(t) }}", t=T)
    T.priority, T.triaged_at = None, None
    assert ">Untriaged</span>" in render("{{ priority_chip(t) }}", t=T)
    T.triaged_at = NOW
    assert ">–</span>" in render("{{ priority_chip(t) }}", t=T)  # a dash: a service request has no priority (#423)
    T.merged_into_id = 7
    assert "Merged into INC-7" in render("{{ status_chip(t, refs) }}", t=T, refs={7: "INC-7"})
    assert "Awaiting user" in render("{{ status_chip(t) }}", t=T)  # a page without the references shows the status


def test_results_wraps_its_body_in_the_swapped_element():
    assert render('{% call results("r") %}body{% endcall %}') == '<div id="r">body</div>'


# ---- The route helpers --------------------------------------------------------------------------------------------


def fake_request(headers: dict) -> Request:
    return Request({"type": "http", "headers": [(k.lower().encode(), v.encode()) for k, v in headers.items()], "query_string": b"", "method": "GET", "path": "/"})


def test_wants_results_only_needs_htmx_aimed_at_the_wrapper_and_not_boosted_or_restored():
    ok = {"HX-Request": "true", "HX-Target": "res"}
    assert list_views.wants_results_only(fake_request(ok), "res")
    assert not list_views.wants_results_only(fake_request({"HX-Request": "true", "HX-Target": "other"}), "res")
    assert not list_views.wants_results_only(fake_request({"HX-Target": "res"}), "res")
    assert not list_views.wants_results_only(fake_request({**ok, "HX-Boosted": "true"}), "res")
    assert not list_views.wants_results_only(fake_request({**ok, "HX-History-Restore-Request": "true"}), "res")


def test_checked_sort_fills_the_default_direction_and_refuses_unknown_values():
    sorts = {"time": ("Time", "desc"), "rating": ("Rating", "asc")}
    assert list_views.checked_sort("", "", sorts) == ("", "")
    assert list_views.checked_sort(None, None, sorts) == ("", "")
    assert list_views.checked_sort("time", "", sorts) == ("time", "desc")
    assert list_views.checked_sort("", "", sorts, "time") == ("time", "desc")  # the page's own order is a column
    assert list_views.checked_sort("rating", "", sorts, "time") == ("rating", "asc")
    assert list_views.checked_sort("rating", "desc", sorts) == ("rating", "desc")
    for bad in (("nope", ""), ("time", "sideways")):
        with pytest.raises(HTTPException) as refused:
            list_views.checked_sort(*bad, sorts)
        assert refused.value.status_code == 422


def test_sort_link_keeps_the_filters_and_drops_the_page():
    build = list_views.sort_link("/p", {"status": "open", "empty": "", "page": "3", "sort": "a", "dir": "asc", "sorted_by": "a"})
    assert build("b", "desc") == "/p?status=open&sort=b&dir=desc"


# ---- Helpers shared by the page tests -----------------------------------------------------------------------------


def admin(client, db_session, email="boss@example.com"):
    set_role(db_session, login_as(client, email), UserRole.SUPER_ADMIN)


def order(html: str, markers: list[str]) -> list[str]:
    """The markers that appear in the page, in the order they appear."""
    return sorted((m for m in markers if m in html), key=html.index)


def hx(target: str, **extra) -> dict:
    return {"HX-Request": "true", "HX-Target": target, **extra}


def assert_default_marked(page: str, aria: str, first_click: str):
    """With no sort chosen the page's own order is a column: its header shows the arrow, and the first click flips it."""
    assert page.count("aria-sort=") == 1 and f'aria-sort="{aria}"' in page and first_click in page


def test_the_sort_inputs_travel_with_the_results_so_a_header_click_cannot_leave_them_stale(client, db_session):
    admin(client, db_session)
    seed_audit(db_session)
    partial = client.get("/admin/audit-log", params={"sort": "time", "dir": "asc"}, headers=hx("audit-results")).text
    assert 'form="audit-filters" name="sort" value="time"' in partial and 'form="audit-filters" name="dir" value="asc"' in partial
    full = client.get("/admin/audit-log", params={"sort": "time", "dir": "asc"}).text
    assert 'id="audit-filters"' in full and full.index('id="audit-results"') < full.index('form="audit-filters" name="sort"')


def assert_a_partial(partial: str):
    assert "<html" not in partial.lower() and "<h1>" not in partial and "<nav class=\"tabs\"" not in partial


# ---- Audit log ----------------------------------------------------------------------------------------------------


def seed_audit(db_session):
    for n, (entity, actor) in enumerate((("ticket", "a@example.com"), ("team", "b@example.com"), ("ticket", "b@example.com"))):
        log_action(db_session, actor, entity, n + 1, "created", f"detail-{n}")
    db_session.commit()
    from app.models import AuditLog
    from sqlmodel import select

    for n, row in enumerate(db_session.exec(select(AuditLog).where(AuditLog.detail.like("detail-%")).order_by(AuditLog.id)).all()):
        row.created_at = NOW - timedelta(days=3 - n)  # detail-0 is the oldest
        db_session.add(row)
    db_session.commit()


DETAILS = ["detail-0", "detail-1", "detail-2"]


def test_audit_log_partial_has_the_same_rows_as_the_full_page(client, db_session):
    admin(client, db_session)
    seed_audit(db_session)
    for params in ({}, {"entity_type": "ticket"}, {"actor": "b@example.com"}, {"sort": "time", "dir": "asc", "entity_type": "ticket"}):
        full = client.get("/admin/audit-log", params=params).text
        partial = client.get("/admin/audit-log", params=params, headers=hx("audit-results")).text
        assert_a_partial(partial)
        assert order(full, DETAILS) == order(partial, DETAILS) and order(full, DETAILS), params
        assert 'id="audit-results"' in full and 'hx-target="#audit-results"' in full


def test_audit_log_time_header_sorts_both_ways_and_keeps_the_filters(client, db_session):
    admin(client, db_session)
    seed_audit(db_session)
    assert order(client.get("/admin/audit-log").text, DETAILS) == ["detail-2", "detail-1", "detail-0"]  # newest first, as before
    asc = client.get("/admin/audit-log", params={"sort": "time", "dir": "asc", "entity_type": "ticket"}).text
    assert order(asc, DETAILS) == ["detail-0", "detail-2"] and asc.count("aria-sort=") == 1
    assert re.search(r'aria-sort="ascending">\s*<a class="th-sort" href="[^"]*entity_type=ticket[^"]*dir=desc', asc)
    desc = client.get("/admin/audit-log", params={"sort": "time", "dir": "desc"}).text
    assert order(desc, DETAILS) == ["detail-2", "detail-1", "detail-0"] and 'aria-sort="descending"' in desc
    assert_default_marked(client.get("/admin/audit-log").text, "descending", "sort=time&amp;dir=asc")
    assert 'name="sort" value="time"' in asc and 'name="dir" value="asc"' in asc  # a filter change keeps the sort


def test_audit_log_unknown_sort_is_422_and_a_boosted_request_gets_the_full_frame(client, db_session):
    admin(client, db_session)
    assert client.get("/admin/audit-log", params={"sort": "actor"}).status_code == 422
    assert client.get("/admin/audit-log", params={"sort": "time", "dir": "up"}, headers=hx("audit-results")).status_code == 422
    assert "<h1>Audit log</h1>" in client.get("/admin/audit-log", headers=hx("audit-results", **{"HX-Boosted": "true"})).text
    assert "<h1>Audit log</h1>" in client.get("/admin/audit-log", headers=hx("audit-results", **{"HX-History-Restore-Request": "true"})).text


def test_audit_log_partial_is_refused_to_someone_who_cannot_open_the_page(client, db_session):
    set_role(db_session, login_as(client, "agent@example.com"), UserRole.AGENT)
    assert client.get("/admin/audit-log", headers=hx("audit-results")).status_code == 403
    client.post("/auth/logout")
    assert client.get("/admin/audit-log", headers=hx("audit-results"), follow_redirects=False).status_code in (303, 307, 401, 403)


# ---- Activity log -------------------------------------------------------------------------------------------------

ACTS = ["act-0", "act-1", "act-2"]


def seed_activity(db_session):
    from app.models import ActivityLog

    for n, (event, who, status) in enumerate((("login_failed", "a@example.com", 401), ("request", "b@example.com", 200), ("request", "b@example.com", 500))):
        db_session.add(ActivityLog(created_at=NOW - timedelta(days=3 - n), event_type=event, actor_email=who, status_code=status, detail=f"act-{n}"))
    db_session.commit()


def test_activity_log_partial_has_the_same_rows_as_the_full_page(client, db_session):
    admin(client, db_session)
    seed_activity(db_session)
    for params in ({}, {"event_type": "request"}, {"actor": "b@"}, {"problems": "true"}, {"sort": "when", "dir": "asc", "event_type": "request"}):
        full = client.get("/admin/activity-log", params=params).text
        partial = client.get("/admin/activity-log", params=params, headers=hx("activity-results")).text
        assert_a_partial(partial)
        assert order(full, ACTS) == order(partial, ACTS) and order(full, ACTS), params
    assert order(client.get("/admin/activity-log", params={"problems": "true"}).text, ACTS) == ["act-2", "act-0"]


def test_activity_log_when_header_sorts_and_keeps_the_filters(client, db_session):
    admin(client, db_session)
    seed_activity(db_session)
    assert order(client.get("/admin/activity-log", params={"event_type": "request"}).text, ACTS) == ["act-2", "act-1"]
    asc = client.get("/admin/activity-log", params={"event_type": "request", "sort": "when", "dir": "asc"}).text
    assert order(asc, ACTS) == ["act-1", "act-2"] and asc.count("aria-sort=") == 1
    assert re.search(r'aria-sort="ascending">\s*<a class="th-sort" href="[^"]*event_type=request[^"]*dir=desc', asc)
    assert_default_marked(client.get("/admin/activity-log").text, "descending", "sort=when&amp;dir=asc")


def test_activity_log_unknown_sort_is_422_boosted_gets_the_frame_and_the_partial_needs_the_permission(client, db_session):
    admin(client, db_session)
    assert client.get("/admin/activity-log", params={"sort": "path"}).status_code == 422
    assert client.get("/admin/activity-log", params={"dir": "up"}).status_code == 422
    assert "<h1>Activity log</h1>" in client.get("/admin/activity-log", headers=hx("activity-results", **{"HX-Boosted": "true"})).text
    client.post("/auth/logout")
    set_role(db_session, login_as(client, "agent@example.com"), UserRole.AGENT)
    assert client.get("/admin/activity-log", headers=hx("activity-results")).status_code == 403


# ---- Users --------------------------------------------------------------------------------------------------------

PEOPLE = ["ann@lp.example", "bob@lp.example", "cat@lp.example"]


def seed_people(db_session):
    from app.models import User

    for email, role in zip(PEOPLE, (UserRole.AGENT, UserRole.END_USER, UserRole.AGENT)):
        db_session.add(User(email=email, display_name=email.split("@")[0], role=role))
    db_session.commit()


def test_users_partial_has_the_same_rows_as_the_full_page(client, db_session):
    admin(client, db_session)
    seed_people(db_session)
    for params in ({}, {"role": "agent"}, {"q": "lp.example"}, {"sort": "person", "dir": "desc", "q": "lp.example"}):
        full = client.get("/admin/users", params=params).text
        partial = client.get("/admin/users", params=params, headers=hx("users-results")).text
        assert_a_partial(partial)
        assert order(full, PEOPLE) == order(partial, PEOPLE) and order(full, PEOPLE), params
    assert order(client.get("/admin/users", params={"role": "agent", "q": "lp.example"}).text, PEOPLE) == ["ann@lp.example", "cat@lp.example"]


def test_users_person_header_sorts_both_ways_and_keeps_the_filters(client, db_session):
    admin(client, db_session)
    seed_people(db_session)
    assert order(client.get("/admin/users", params={"q": "lp.example"}).text, PEOPLE) == PEOPLE  # by email, as before
    first = client.get("/admin/users", params={"q": "lp.example", "sort": "person"}).text
    assert order(first, PEOPLE) == PEOPLE and 'aria-sort="ascending"' in first and first.count("aria-sort=") == 1
    assert re.search(r'aria-sort="ascending">\s*<a class="th-sort" href="[^"]*q=lp.example[^"]*dir=desc', first)
    flipped = client.get("/admin/users", params={"q": "lp.example", "sort": "person", "dir": "desc"}).text
    assert order(flipped, PEOPLE) == PEOPLE[::-1] and 'aria-sort="descending"' in flipped
    assert_default_marked(client.get("/admin/users").text, "ascending", "sort=person&amp;dir=desc")
    stranded = client.get("/admin/users", params={"inactive": "open_tickets", "sort": "person"}).text
    assert 'name="inactive" value="open_tickets"' in stranded and 'name="sort" value="person"' in stranded


def test_users_unknown_sort_is_422_boosted_gets_the_frame_and_the_partial_needs_the_permission(client, db_session):
    admin(client, db_session)
    assert client.get("/admin/users", params={"sort": "role"}).status_code == 422
    assert client.get("/admin/users", params={"sort": "person", "dir": "up"}, headers=hx("users-results")).status_code == 422
    assert "<h1>" in client.get("/admin/users", headers=hx("users-results", **{"HX-Boosted": "true"})).text
    client.post("/auth/logout")
    set_role(db_session, login_as(client, "agent@example.com"), UserRole.AGENT)
    assert client.get("/admin/users", headers=hx("users-results")).status_code == 403


# ---- Feedback -----------------------------------------------------------------------------------------------------

COMMENTS = ["Ann was brilliant", "Bob was slow", "Nobody answered the robot"]  # ratings 5, 2, 1, given in that order


def test_feedback_partial_has_the_same_rows_as_the_full_page(client, db_session, desk_with_feedback):
    for params in ({}, {"rating": "2"}, {"sort": "rating"}, {"sort": "time", "dir": "asc"}):
        full = client.get("/admin/feedback", params=params).text
        partial = client.get("/admin/feedback", params=params, headers=hx("feedback-results")).text
        assert_a_partial(partial)
        assert order(full, COMMENTS) == order(partial, COMMENTS) and order(full, COMMENTS), params
    assert order(client.get("/admin/feedback", params={"rating": "2"}).text, COMMENTS) == ["Bob was slow"]


def test_feedback_headers_sort_by_time_and_rating(client, db_session, desk_with_feedback):
    assert order(client.get("/admin/feedback").text, COMMENTS) == COMMENTS[::-1]  # newest first, as before
    by_time_asc = client.get("/admin/feedback", params={"sort": "time", "dir": "asc"}).text
    assert order(by_time_asc, COMMENTS) == COMMENTS and by_time_asc.count("aria-sort=") == 1
    lowest = client.get("/admin/feedback", params={"sort": "rating"}).text  # a first click on Rating: lowest first
    assert order(lowest, COMMENTS) == ["Nobody answered the robot", "Bob was slow", "Ann was brilliant"] and 'aria-sort="ascending"' in lowest
    highest = client.get("/admin/feedback", params={"sort": "rating", "dir": "desc"}).text
    assert order(highest, COMMENTS) == COMMENTS and 'aria-sort="descending"' in highest
    assert re.search(r'aria-sort="ascending">\s*<a class="th-sort" href="[^"]*dir=desc', lowest)
    assert_default_marked(client.get("/admin/feedback").text, "descending", "sort=time&amp;dir=asc")


def test_feedback_unknown_sort_is_422_boosted_gets_the_frame_and_the_partial_needs_the_permission(client, db_session, desk_with_feedback):
    assert client.get("/admin/feedback", params={"sort": "comment"}).status_code == 422
    assert client.get("/admin/feedback", params={"sort": "rating", "dir": "x"}, headers=hx("feedback-results")).status_code == 422
    assert "<h1>Feedback</h1>" in client.get("/admin/feedback", headers=hx("feedback-results", **{"HX-Boosted": "true"})).text
    client.post("/auth/logout")
    login_as(client, "bob@example.com")  # an agent: Admin > Feedback is not his page, only My feedback is
    assert client.get("/admin/feedback", headers=hx("feedback-results")).status_code == 403
