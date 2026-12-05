"""#441 (item 5 of #412): the ticket page's Service level box is one grid. Each target is one row (its label with the due time under
it, then the chip), the old "SLA: ..." sentence is gone, and Status, Required by, Due, Scheduled for and Resolved sit on the same
`dl.tp-sla` as the rows. Wording that moved is checked here; the routes and forms are covered by the other ticket page tests."""

import re
from datetime import date, datetime, timedelta, timezone

from app.models import TicketStatus
from app.ticket_service import set_status
from tests.test_outbound_mail import dev_mail  # noqa: F401  (a fixture)
from tests.test_sla import triaged_ticket
from tests.test_ticket_page_fragments import service_request


def box(client, ticket, qs=""):
    page = client.get(f"/tickets/{ticket.number}{qs}").text
    start = page.index('id="box-sla"')
    return page[start:page.index("</section>", start)]


def save(db_session, ticket, **fields):
    for name, value in fields.items():
        setattr(ticket, name, value)
    db_session.add(ticket)
    db_session.commit()
    db_session.refresh(ticket)


def labels(html):
    """The grid's labels in order, without their second lines."""
    grid = html[html.index('<dl class="dl tp-dl tp-sla">'):html.index("</dl>")]
    return [re.sub(r"<small.*?</small>", "", dt).strip() for dt in re.findall(r"<dt>(.*?)</dt>", grid, re.S)]


def test_each_running_target_is_one_row_with_its_due_time_under_the_label(client, db_session, dev_mail):
    ticket, _ = triaged_ticket(client, db_session)

    html = box(client, ticket)

    assert labels(html) == ["First response", "Resolution", "Status"]  # one grid: the targets and the status share it
    assert html.count("<dl") == 1 and "tp-rows" not in html and "SLA: " not in html
    assert len(re.findall(r'<small class="tp-sla-sub">due [^<]+</small>', html)) == 2
    assert re.search(r'<dt>First response</dt>\s*<dd><span class="chip t-[a-z]+">[^<]* left</span><small class="tp-sla-sub">due [^<]+</small></dd>', html)
    assert 'class="sla ' not in html


def test_a_breached_target_keeps_its_deadline_as_the_second_line(client, db_session, dev_mail):
    ticket, _ = triaged_ticket(client, db_session)
    past = datetime.now(timezone.utc) - timedelta(hours=2)
    save(db_session, ticket, first_response_due_at=past, resolution_due_at=past)

    html = box(client, ticket)

    assert re.search(r'<dt>First response</dt>\s*<dd[^>]*><span class="chip t-red">Breached 2h \d+m ago</span><small class="tp-sla-sub">due [^<]+</small>', html)


def test_a_paused_clock_has_no_due_line(client, db_session, dev_mail):
    ticket, _ = triaged_ticket(client, db_session)
    set_status(db_session, ticket, TicketStatus.AWAITING_USER, None)
    db_session.commit()

    html = box(client, ticket)

    assert re.search(r'<span class="chip t-blue" title="Paused · waiting on requester">Paused</span>', html) and "tp-sla-sub" not in html
    assert labels(html) == ["First response", "Resolution", "Status"]


def test_a_service_request_says_the_due_day_rule_once_on_the_due_row(client, db_session, dev_mail):
    ticket = service_request(client, db_session)
    save(db_session, ticket, due_on=date(2026, 12, 20))

    html = box(client, ticket)

    assert html.count("end of the Due day in") == 1 and "end of day" not in html
    assert "SLA: " not in html
    assert labels(html)[-3:] == ["Status", "Required by", "Due"]
    assert re.search(r"<dt>Due<small class=\"tp-sla-sub\">SLA target: end of the Due day in [^<]+</small></dt>\s*<dd class=\"tp-val\"><span>2026-12-20</span>", html)


def test_a_scheduled_incident_keeps_its_row_on_the_grid(client, db_session, dev_mail):
    ticket, _ = triaged_ticket(client, db_session)
    save(db_session, ticket, status=TicketStatus.SCHEDULED, scheduled_for=date(2026, 12, 15), scheduled_reason="User on leave",
         sla_paused_at=datetime.now(timezone.utc))

    html = box(client, ticket)

    assert labels(html)[-2:] == ["Status", "Scheduled for"]
    assert re.search(r"<dt>Scheduled for</dt><dd>2026-12-15: User on leave</dd>", html)


def test_a_ticket_with_no_clock_keeps_the_no_sla_line_and_the_status_row(client, db_session, dev_mail):
    ticket, _ = triaged_ticket(client, db_session)
    save(db_session, ticket, is_backdated=True)

    html = box(client, ticket)

    assert '<p class="muted">' in html and labels(html) == ["Status"]


def test_the_status_editor_and_the_hold_form_are_unchanged(client, db_session, dev_mail):
    ticket, _ = triaged_ticket(client, db_session)

    html = box(client, ticket, "?edit=status")
    assert 'class="tp-status-buttons"' in html and "Resolve is an action above" in html and labels(html)[0] == "First response"

    client.post(f"/tickets/{ticket.number}/assign")  # only the assigned agent may hold
    assert "Hold (keep out of the MSP handoff)" in box(client, ticket)
    save(db_session, ticket, msp_hold=True)
    assert "Release the hold" in box(client, ticket)
