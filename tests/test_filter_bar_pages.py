"""#431: Job runs, Outbound mail, Team activity and Settings (and Users' Clear label) use the shared `filter_bar` like the other list pages:
the change in any field applies with htmx and swaps only the results partial; without scripts the <noscript> button applies it; the
Clear link is a plain link to the page, in the results, only while a filter is set. What each filter does is unchanged."""

import re
from datetime import datetime, timedelta, timezone

import pytest

from app.models import OutboundEmail, ScheduledJobRun, UserRole
from app.settings_store import GROUPS
from app.templating import templates
from tests.conftest import login_as, set_role
from tests.test_raising import desk, raise_it

NOW = datetime.now(timezone.utc)


def hx(target: str, **extra) -> dict:
    return {"HX-Request": "true", "HX-Target": target, **extra}


def admin(client, db_session):
    set_role(db_session, login_as(client, "admin@example.com"), UserRole.SUPER_ADMIN)


def form_of(page: str, form_id: str) -> str:
    match = re.search(rf'<form[^>]*id="{form_id}".*?</form>', page, re.S)
    assert match, form_id
    return match.group(0)


def assert_a_filter_bar(page: str, form_id: str, action: str, target: str, trigger: str = "change"):
    """The form is the shared bar: a plain GET form that is also live, with its no-script button and no other submit button."""
    form = form_of(page, form_id)
    assert 'method="get"' in form and f'action="{action}"' in form and 'role="search"' in form
    assert f'hx-get="{action}"' in form and f'hx-trigger="{trigger}"' in form and f'hx-target="#{target}"' in form
    assert 'hx-push-url="true"' in form and "<noscript>" in form
    outside = re.sub(r"<noscript>.*?</noscript>", "", form, flags=re.S)
    assert "<button" not in outside and 'type="submit"' not in outside  # no Filter or Find button except the no-script one
    assert f'id="{target}"' in page and page.index(form) < page.index(f'id="{target}"')


def seed_runs(db_session):
    for i, (job, outcome) in enumerate((("chase", "did_work"), ("auto-close", "nothing_to_do"), ("chase", "failed"), ("email-reactions", "did_work"))):
        db_session.add(ScheduledJobRun(
            job_name=job, started_at=NOW - timedelta(hours=i), finished_at=NOW - timedelta(hours=i), duration_ms=100 + i,
            outcome=outcome, summary_counts={}, error="boom" if outcome == "failed" else None,
        ))
    db_session.commit()


def seed_mail(db_session):
    for to, attempts, sent in (("w@example.com", 0, None), ("r@example.com", 1, None), ("s@example.com", 1, NOW)):
        db_session.add(OutboundEmail(kind="acknowledgement", to_address=to, subject="s", body="b", attempts=attempts, sent_at=sent, created_at=NOW))
    db_session.commit()


# ---- The macro -------------------------------------------------------------------------------------------------------


def test_filter_bar_takes_the_trigger_as_a_parameter():
    source = '{% from "_list_macros.html" import filter_bar %}{% call filter_bar("/a", "r", "L", trigger="input changed delay:300ms, search") %}{% endcall %}'
    assert 'hx-trigger="input changed delay:300ms, search"' in templates.env.from_string(source).render()


# ---- Job runs --------------------------------------------------------------------------------------------------------


def test_job_runs_page_is_on_the_filter_bar_with_the_results_in_their_own_partial(client, db_session):
    admin(client, db_session)
    seed_runs(db_session)
    page = client.get("/admin/job-runs", params={"job": "chase", "outcome": "did_work"}).text
    assert_a_filter_bar(page, "job-runs-filters", "/admin/job-runs", "job-runs-results")
    assert "<h1>Job runs</h1>" in page and page.count("<tr>") == 2  # the head and the one run that matches
    assert 'class="btn" href="/admin/job-runs">Clear</a>' in page and "Clear filters" not in page
    assert 'selected' in form_of(page, "job-runs-filters")  # the chosen job and outcome stay chosen

    partial = client.get("/admin/job-runs", params={"job": "chase", "outcome": "did_work"}, headers=hx("job-runs-results")).text
    assert "<h1>" not in partial and "<form" not in partial and "<html" not in partial.lower()
    assert partial.count("<tr>") == 2 and ">Clear</a>" in partial


def test_job_runs_clear_shows_only_while_a_filter_is_set(client, db_session):
    admin(client, db_session)
    seed_runs(db_session)
    assert ">Clear</a>" not in client.get("/admin/job-runs").text
    assert ">Clear</a>" not in client.get("/admin/job-runs", params={"job": "", "outcome": ""}, headers=hx("job-runs-results")).text
    for params in ({"job": "chase"}, {"outcome": "failed"}, {"run_now_only": "true"}, {"date_from": "2020-01-01"}):
        assert ">Clear</a>" in client.get("/admin/job-runs", params=params, headers=hx("job-runs-results")).text, params


def test_job_runs_existing_addresses_return_the_same_rows(client, db_session):
    admin(client, db_session)
    seed_runs(db_session)
    assert client.get("/admin/job-runs", params={"job": "chase"}).text.count("<tr>") == 3  # head and two runs
    assert client.get("/admin/job-runs", params={"outcome": "failed"}).text.count("<tr>") == 2
    assert client.get("/admin/job-runs").text.count("<tr>") == 5
    today = NOW.date().isoformat()
    assert client.get("/admin/job-runs", params={"date_from": today, "date_to": today, "job": "auto-close"}).text.count("<tr>") in (1, 2)


def test_job_runs_paging_swaps_the_results_and_keeps_the_filters(client, db_session):
    admin(client, db_session)
    for i in range(60):
        db_session.add(ScheduledJobRun(job_name="chase", started_at=NOW - timedelta(minutes=i), outcome="did_work", summary_counts={}))
    db_session.commit()
    partial = client.get("/admin/job-runs", params={"job": "chase"}, headers=hx("job-runs-results")).text
    assert 'hx-get="/admin/job-runs?job=chase&amp;page=2"' in partial and 'hx-target="#job-runs-results"' in partial


def test_job_runs_dates_the_wrong_way_round_are_refused_and_a_live_filter_shows_why(client, db_session):
    admin(client, db_session)
    params = {"date_from": "2026-02-01", "date_to": "2026-01-01"}
    assert client.get("/admin/job-runs", params=params).status_code == 400
    live = client.get("/admin/job-runs", params=params, headers=hx("job-runs-results"))
    assert live.status_code == 400 and live.headers["HX-Retarget"] == "#job-runs-results"
    assert "&#39;To&#39; date is before the &#39;From&#39; date" in live.text and "<h1>" not in live.text


# ---- Outbound mail ---------------------------------------------------------------------------------------------------


def test_outbound_mail_page_is_on_the_filter_bar_with_the_results_in_their_own_partial(client, db_session):
    admin(client, db_session)
    seed_mail(db_session)
    page = client.get("/admin/outbound-mail", params={"waiting": "true"}).text
    assert_a_filter_bar(page, "outbound-filters", "/admin/outbound-mail", "outbound-results")
    assert "<h1>Outbound mail</h1>" in page and "w@example.com" in page and "s@example.com" not in page
    assert 'href="/admin/outbound-mail">Clear</a>' in page and "Clear filters" not in page

    partial = client.get("/admin/outbound-mail", params={"waiting": "true"}, headers=hx("outbound-results")).text
    assert "<h1>" not in partial and "<form" not in partial and "<html" not in partial.lower() and "Sending is" not in partial
    assert "w@example.com" in partial and "s@example.com" not in partial and ">Clear</a>" in partial


def test_outbound_mail_clear_shows_only_while_the_filter_is_set_and_everything_shows_without_it(client, db_session):
    admin(client, db_session)
    seed_mail(db_session)
    full = client.get("/admin/outbound-mail").text
    assert ">Clear</a>" not in full and all(a in full for a in ("w@example.com", "r@example.com", "s@example.com"))
    assert ">Clear</a>" not in client.get("/admin/outbound-mail", headers=hx("outbound-results")).text


# ---- Team activity ---------------------------------------------------------------------------------------------------


def activity_world(client, db_session):
    team, category, agent_id = desk(client, db_session, "Super Sam", "admin@example.com")
    set_role(db_session, agent_id, UserRole.SUPER_ADMIN)
    assert raise_it(client, subject="Printer jam", for_email="walkin@example.com", category_id=category.id, impact="low", urgency="low").status_code == 204
    return team


def test_team_activity_page_is_on_the_filter_bar_with_the_results_in_their_own_partial(client, db_session):
    team = activity_world(client, db_session)
    page = client.get("/tickets/activity", params={"team_id": team.id}).text
    assert_a_filter_bar(page, "activity-filters", "/tickets/activity", "activity-results")
    assert "<h1>Team activity</h1>" in page and "Printer jam" in page and 'class="act-tab"' in page
    assert 'href="/tickets/activity">Clear</a>' in page

    partial = client.get("/tickets/activity", params={"team_id": team.id}, headers=hx("activity-results")).text
    assert "<h1>" not in partial and "<form" not in partial and "<html" not in partial.lower()
    assert "Printer jam" in partial and ">Clear</a>" in partial


def test_team_activity_filters_still_filter_and_a_nothing_matches_answer_says_so(client, db_session):
    team = activity_world(client, db_session)
    assert "Printer jam" in client.get("/tickets/activity", params={"kind": "events"}).text
    assert "Printer jam" not in client.get("/tickets/activity", params={"kind": "notes"}).text
    assert "No steps match." in client.get("/tickets/activity", params={"kind": "notes"}, headers=hx("activity-results")).text
    assert client.get("/tickets/activity", params={"team_id": team.id + 99}).text.count("act-card") == 0


def test_team_activity_clear_shows_only_while_a_filter_is_set_and_keeps_the_tab(client, db_session):
    activity_world(client, db_session)
    assert ">Clear</a>" not in client.get("/tickets/activity").text
    assert ">Clear</a>" not in client.get("/tickets/activity", params={"tab": "mine"}).text  # the tab is not a filter
    mine = client.get("/tickets/activity", params={"tab": "mine", "kind": "events"}, headers=hx("activity-results")).text
    assert 'href="/tickets/activity?tab=mine">Clear</a>' in mine
    assert 'href="/tickets/activity">Clear</a>' in client.get("/tickets/activity", params={"kind": "events"}, headers=hx("activity-results")).text


def test_team_activity_live_filter_sends_the_tabs_again_with_the_new_filters(client, db_session):
    activity_world(client, db_session)
    partial = client.get("/tickets/activity", params={"kind": "events"}, headers=hx("activity-results")).text
    assert 'id="act-tabs" hx-swap-oob="true"' in partial and "tab=mine" in partial and "kind=events" in partial
    full = client.get("/tickets/activity", params={"kind": "events"}).text
    assert full.count('id="act-tabs"') == 1 and "hx-swap-oob" not in full


def test_team_activity_boosted_and_history_requests_get_the_full_page(client, db_session):
    activity_world(client, db_session)
    for extra in ({"HX-Boosted": "true"}, {"HX-History-Restore-Request": "true"}):
        assert "<h1>Team activity</h1>" in client.get("/tickets/activity", headers=hx("activity-results", **extra)).text


# ---- Settings --------------------------------------------------------------------------------------------------------


def test_settings_search_applies_as_it_is_typed_and_swaps_only_the_layout(client, db_session):
    admin(client, db_session)
    page = client.get("/admin/settings", params={"q": "chase"}).text
    assert_a_filter_bar(page, "settings-search", "/admin/settings", "settings-results", trigger="input changed delay:300ms, search, submit")
    assert 'class="filter-bar settings-search"' in page and "<h1>Settings</h1>" in page and "Settings matching" in page
    assert ">Find</button>" not in page and 'href="/admin/settings?group=' in page and ">Clear</a>" in page

    partial = client.get("/admin/settings", params={"q": "chase"}, headers=hx("settings-results")).text
    assert "<h1>" not in partial and 'class="settings-layout"' in partial and "Settings matching" in partial and ">Clear</a>" in partial
    assert "settings-search" not in partial


def test_settings_search_keeps_the_group_so_clearing_it_comes_back(client, db_session):
    admin(client, db_session)
    key = GROUPS[-1][0]
    page = client.get("/admin/settings", params={"group": key}).text
    assert f'<input type="hidden" name="group" value="{key}" />' in form_of(page, "settings-search")
    cleared = client.get("/admin/settings", params={"q": "", "group": key}, headers=hx("settings-results")).text
    assert f'aria-current="page"' in cleared and f'href="/admin/settings?group={key}" aria-current="page"' in cleared
    found = client.get("/admin/settings", params={"q": "chase", "group": key}, headers=hx("settings-results")).text
    assert f'href="/admin/settings?group={key}">Clear</a>' in found


def test_settings_without_a_search_shows_the_group_form_and_no_clear(client, db_session):
    admin(client, db_session)
    page = client.get("/admin/settings").text
    assert 'class="card settings-panel"' in page and ">Clear</a>" not in page and 'aria-current="page"' in page
    partial = client.get("/admin/settings", params={"q": ""}, headers=hx("settings-results")).text
    assert 'action="/admin/settings/group"' in partial and "<h1>" not in partial and ">Clear</a>" not in partial
    assert "No setting matches that." in client.get("/admin/settings", params={"q": "zzzzqqqq"}, headers=hx("settings-results")).text


def test_settings_group_pages_and_saving_still_work(client, db_session):
    admin(client, db_session)
    assert "<h1>Settings</h1>" in client.get("/admin/settings", params={"group": GROUPS[-1][0]}).text
    assert "<h1>Settings</h1>" in client.get("/admin/settings", params={"saved": "2"}, headers=hx("settings-results", **{"HX-Boosted": "true"})).text


# ---- Users -----------------------------------------------------------------------------------------------------------


def test_users_clear_link_says_clear(client, db_session):
    admin(client, db_session)
    page = client.get("/admin/users", params={"role": "agent"}).text
    assert 'href="/admin/users">Clear</a>' in page and "Clear filters" not in page


@pytest.mark.parametrize("path,target", [("/admin/job-runs", "job-runs-results"), ("/admin/outbound-mail", "outbound-results"), ("/admin/settings", "settings-results")])
def test_the_results_partials_are_refused_to_someone_who_cannot_open_the_page(client, db_session, path, target):
    set_role(db_session, login_as(client, "agent@example.com"), UserRole.AGENT)
    assert client.get(path, headers=hx(target)).status_code == 403


# ---- Clear sits in the filter row and follows the filters -----------------------------------------------------------


def slot(html: str, slot_id: str) -> str:
    match = re.search(rf'<span id="{slot_id}"[^>]*>.*?</span>', html, re.S)
    assert match, slot_id
    return match.group(0)


@pytest.mark.parametrize("path,params,form_id,slot_id,target,href", [
    ("/admin/job-runs", {"job": "chase"}, "job-runs-filters", "job-runs-clear", "job-runs-results", "/admin/job-runs"),
    ("/admin/outbound-mail", {"waiting": "true"}, "outbound-filters", "outbound-clear", "outbound-results", "/admin/outbound-mail"),
    ("/tickets/activity", {"kind": "events"}, "activity-filters", "activity-clear", "activity-results", "/tickets/activity"),
    ("/admin/settings", {"q": "chase", "group": GROUPS[0][0]}, "settings-search", "settings-clear", "settings-results", f"/admin/settings?group={GROUPS[0][0]}"),
])
def test_clear_is_in_the_filter_row_and_comes_back_out_of_band(client, db_session, path, params, form_id, slot_id, target, href):
    activity_world(client, db_session)
    link = f'<a class="btn" href="{href}">Clear</a>'
    page = client.get(path, params=params).text
    inside = slot(form_of(page, form_id), slot_id)  # in the form's row, on the same line as the fields
    assert link in inside and "hx-swap-oob" not in inside
    assert link not in page.split(f'id="{target}"', 1)[1]  # and not a row of its own in the results

    partial = client.get(path, params=params, headers=hx(target)).text
    assert f'<span id="{slot_id}" hx-swap-oob="true">{link}</span>' in partial

    blank = {k: ("" if k != "group" else v) for k, v in params.items() if k != "waiting"}  # an unchecked box sends nothing
    again = client.get(path, params=blank, headers=hx(target)).text
    assert f'<span id="{slot_id}" hx-swap-oob="true"></span>' in again  # no filter: the slot is emptied
