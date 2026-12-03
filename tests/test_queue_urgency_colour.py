"""Queue urgency colour (#422): a dated target goes amber by lead days and reads "Due today" on its Due day, the queue row
carries a stripe in its chip's tone, and priority chips are neutral so colour means time only."""

import re
from datetime import date, datetime, timedelta, timezone

from jinja2 import Environment

from app.models import RequestType, Ticket, TicketSource, TicketStatus, TicketType, User
from app.sla import dated_rule, queue_sla, sla_view
from app.settings_store import REQUIRED_BY_LEAD_DAYS, count_setting
from app.templating import templates
from app.time_zones import end_of_day_utc
from tests.conftest import create_category, create_team
from tests.test_queue_page import figures, triaged
from tests.test_triage import agent

DUE = date(2026, 12, 4)
LONDON = "Europe/London"


def dated_ticket(zone=LONDON, **fields) -> Ticket:
    base = dict(
        subject="x", requester_email="r@example.com", source=TicketSource.EMAIL, status=TicketStatus.OPEN, type=TicketType.SERVICE_REQUEST,
        triaged_at=datetime(2026, 11, 20, tzinfo=timezone.utc), created_at=datetime(2026, 11, 20, tzinfo=timezone.utc),
        first_responded_at=datetime(2026, 11, 20, tzinfo=timezone.utc), due_on=DUE, resolution_due_at=end_of_day_utc(DUE, zone),
    )
    return Ticket(**{**base, **fields})


def chip(ticket, now, lead, zone=LONDON):
    view = sla_view(ticket, now, 25, lambda t: (lead, zone))
    cell = queue_sla(ticket, view, now)
    return cell.tone, cell.text


def at(day: date, hour=9) -> datetime:
    return datetime(day.year, day.month, day.day, hour, tzinfo=timezone.utc)


def test_green_until_the_lead_day_then_amber_then_due_today_then_red():
    ticket = dated_ticket()
    assert chip(ticket, at(date(2026, 12, 1)), 1)[0] == "green"  # 3 days out, lead 1
    assert chip(ticket, at(date(2026, 12, 2), 23), 1)[0] == "green"  # still the day before the lead day
    assert chip(ticket, at(date(2026, 12, 3), 0), 1)[0] == "amber"  # the start of the day 1 day before
    tone, text = chip(ticket, at(date(2026, 12, 3)), 1)
    assert (tone, text) == ("amber", "Due Fri 4 Dec")
    assert chip(ticket, at(DUE), 1) == ("amber", "Due today")
    assert chip(ticket, at(DUE + timedelta(days=1)), 1)[0] == "red"


def test_lead_zero_is_amber_only_on_the_due_day():
    ticket = dated_ticket()
    assert chip(ticket, at(date(2026, 12, 3), 23), 0)[0] == "green"
    assert chip(ticket, at(DUE), 0) == ("amber", "Due today")


def test_due_today_keeps_the_required_by_wording():
    ticket = dated_ticket(required_by=DUE)
    assert chip(ticket, at(DUE), 1) == ("amber", "Due today")  # the required by wording is only in the hover
    now = at(date(2026, 12, 1))
    cell = queue_sla(ticket, sla_view(ticket, now, 25, lambda t: (1, LONDON)), now)
    assert cell.title.startswith("Due 2026-12-04, required by 2026-12-04, ") and cell.title.endswith(" left")
    assert queue_sla(ticket, sla_view(ticket, at(DUE + timedelta(days=1)), 25, lambda t: (1, LONDON)), at(DUE + timedelta(days=1))).title == ""


def test_the_year_is_shown_only_when_it_is_not_this_year():
    ticket = dated_ticket(due_on=date(2027, 1, 8), resolution_due_at=end_of_day_utc(date(2027, 1, 8), LONDON))
    assert chip(ticket, at(date(2026, 12, 20)), 1)[1] == "Due Fri 8 Jan 2027"


def test_the_day_is_the_requesters_not_utc():
    zone = "Pacific/Auckland"  # UTC+13 in December
    ticket = dated_ticket(zone=zone)
    now = datetime(2026, 12, 3, 12, 0, tzinfo=timezone.utc)  # already 4 Dec 01:00 in Auckland
    assert chip(ticket, now, 1, zone) == ("amber", "Due today")
    assert chip(dated_ticket(), now, 1, LONDON)[1] != "Due today"  # still 3 Dec in London


def test_without_a_due_date_the_percent_rule_stays():
    ticket = dated_ticket(due_on=None, type=TicketType.INCIDENT, priority="p3", created_at=at(date(2026, 12, 3), 0),
                          resolution_due_at=at(date(2026, 12, 3), 12))
    for now, tone in ((at(date(2026, 12, 3), 1), "green"), (at(date(2026, 12, 3), 10), "amber")):
        view = sla_view(ticket, now, 25, lambda t: (30, LONDON))
        assert queue_sla(ticket, view, now).tone == tone


def test_the_rule_reads_the_request_types_lead_else_the_setting(db_session):
    kind = RequestType(name="Laptop", queue_lead_days=5)
    other = RequestType(name="Access")
    db_session.add(kind)
    db_session.add(other)
    db_session.commit()
    rule = dated_rule(db_session)
    with_type = dated_ticket(request_type_id=kind.id)
    without = dated_ticket(request_type_id=other.id)
    assert rule(with_type)[0] == 5
    assert rule(without)[0] == count_setting(db_session, REQUIRED_BY_LEAD_DAYS)
    assert rule(with_type)[1] == rule(without)[1]  # one zone for one requester


def test_the_rule_uses_the_requesters_own_zone(client, db_session):
    agent(client, db_session)
    user = db_session.query(User).filter(User.email == "agent@example.com").one()
    user.time_zone = "Pacific/Auckland"
    db_session.add(user)
    db_session.commit()
    assert dated_rule(db_session)(dated_ticket(requester_email="agent@example.com"))[1] == "Pacific/Auckland"


def test_the_at_risk_figure_agrees_with_the_chip(client, db_session):
    desk = create_team(db_session, "Desk")
    category = create_category(db_session, desk, "Hardware")
    agent(client, db_session, member_of=[desk])
    today = datetime.now(timezone.utc).date()
    for name, days_out in (("Far", 20), ("Soon", 1), ("Today", 0)):
        triaged(
            db_session, desk, category, name, type=TicketType.SERVICE_REQUEST, priority=None, due_on=today + timedelta(days=days_out),
            resolution_due_at=end_of_day_utc(today + timedelta(days=days_out), "UTC"), first_responded_at=datetime.now(timezone.utc),
            created_at=datetime.now(timezone.utc) - timedelta(days=1),
        )
    page = client.get("/tickets").text
    assert figures(page)["at risk"] == page.count("stripe-amber") == 2  # the default lead (1): today and tomorrow, not the far one
    assert "Due today" in page


def test_a_row_has_the_stripe_of_its_chip_and_gray_has_none(client, db_session):
    desk = create_team(db_session, "Desk")
    category = create_category(db_session, desk, "Hardware")
    agent(client, db_session, member_of=[desk])
    now = datetime.now(timezone.utc)
    triaged(db_session, desk, category, "Late", resolution_due_at=now - timedelta(hours=2), first_responded_at=now)
    triaged(db_session, desk, category, "Fine", resolution_due_at=now + timedelta(days=9), first_responded_at=now, created_at=now)
    triaged(db_session, desk, category, "Nothing", priority=None)
    rows = re.findall(r'<tr class="([^"]*)">\s*<td><input type="checkbox"', client.get("/tickets").text)
    assert sorted(r.strip() for r in rows) == ["", "stripe-green", "stripe-red"]


def test_priority_chips_are_neutral_and_p1_is_bold():
    env: Environment = templates.env
    macro = env.from_string('{% from "_list_macros.html" import priority_chip %}{{ priority_chip(t) }}')

    class T:
        triaged_at = datetime(2026, 11, 1)

    for priority in ("p1", "p2", "p3", "p4"):
        T.priority = priority
        html = macro.render(t=T)
        assert "t-red" not in html and "t-amber" not in html and "t-gray" in html
        assert ("chip-strong" in html) == (priority == "p1")
