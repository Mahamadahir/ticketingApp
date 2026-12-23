"""A ticket with sub-tickets is measured through them (#405): an agent's split is its first response, and it has no
resolution clock of its own, on the ticket page, the queue, the MSP handoff and the SLA report."""

from datetime import datetime, timedelta, timezone

from sqlmodel import select

from app.models import Ticket, TicketStatus, TicketType
from app.msp import _eligible, hand_off_due_tickets
from app.sla import (
    MEASURED_ON_PARTS, ON_ITS_PARTS, breach_order, header_sla, queue_order, queue_sla, sla_rows, sla_view,
)
from app.splitting import split_original_ids, sub_requests_only_sql
from tests.conftest import create_category, create_team, login_as
from tests.test_agent_mailbox import fake_exchange, world as mailbox_world  # noqa: F401  (fixtures)
from tests.test_agent_mailbox_multi import confirm_rows, give_the_ticket_a_category, parts_of, row
from tests.test_msp import NOW as MSP_NOW
from tests.test_msp import START, THURSDAY_MORNING, at_risk, included_team, mail_on, set_msp  # noqa: F401  (mail_on is a fixture)
from tests.test_queue_page import figures
from tests.test_reports import admin_user, make_event, make_ticket, notes, run, table
from tests.test_resolution import dev_mail  # noqa: F401  (a fixture)
from tests.test_sla import triaged_ticket
from tests.test_splitting import split, subs_of
from tests.test_subrequests import raise_starter, starter, subs_of as sub_requests_of, template
from tests.test_triage import agent, new_ticket, triage

SPLIT_NOTE = "Left out: split tickets (measured on their parts)"
SUB_REQUEST_NOTE = "Left out of first response too: split only into automatic sub-requests"


def now():
    return datetime.now(timezone.utc)


def triaged_ticket_elsewhere(client, db):
    """A triaged incident in a team of its own, its agent signed in (the request type fixtures have their own teams)."""
    team = create_team(db, "Second desk")
    category = create_category(db, team, "Printers")
    ticket = new_ticket(db, team, requester="other@example.com")
    agent(client, db, member_of=[team], email="second@example.com")
    assert triage(client, ticket, category).status_code == 200
    db.refresh(ticket)
    return ticket, team


def make_parts(db, original, team, count=1, **fields):
    """Sub-tickets written straight to the database, for tests about what is measured."""
    return [
        make_ticket(db, team, now(), split_from_id=original.id, subject=f"part {i}", **fields)
        for i in range(count)
    ]


def overdue(**extra):
    past = now() - timedelta(hours=5)
    return dict(first_response_due_at=past, resolution_due_at=past, **extra)


# ---- A split is the first response --------------------------------------------------------------


def test_an_agents_split_is_the_first_response(client, db_session):
    original, _ = triaged_ticket(client, db_session)
    assert original.first_responded_at is None
    before = now()

    split(client, original, ("One", ""), ("Two", ""))

    db_session.refresh(original)
    responded = original.first_responded_at
    assert responded is not None and before <= responded.replace(tzinfo=timezone.utc) <= now()
    for part in subs_of(db_session, original):
        assert part.first_responded_at is None  # each part is still to be answered


def test_a_split_keeps_an_earlier_first_response(client, db_session):
    original, _ = triaged_ticket(client, db_session)
    earlier = now() - timedelta(days=2)
    original.first_responded_at = earlier
    db_session.add(original)
    db_session.commit()

    split(client, original, ("One", ""), ("Two", ""))

    db_session.refresh(original)
    assert original.first_responded_at.replace(tzinfo=timezone.utc) == earlier


def test_the_report_judges_the_split_against_the_first_response_deadline(client, db_session):
    original, desk = triaged_ticket(client, db_session)
    split(client, original, ("One", ""), ("Two", ""))
    late = make_ticket(db_session, desk, now() - timedelta(hours=6), priority="p1", **overdue())
    make_parts(db_session, late, desk)  # split after its deadline: the response it records is late
    split_events(db_session, late, "split")
    late.first_responded_at = now()
    db_session.add(late)
    db_session.commit()
    admin = admin_user(client, db_session)
    days = {"from": f"{now() - timedelta(days=2):%Y-%m-%d}", "to": f"{now() + timedelta(days=1):%Y-%m-%d}"}

    report = run(db_session, admin, "sla", days, now=now())

    first_met, first_breached = table(report)[("All", "All")][:2]
    assert (first_met, first_breached) == (1, 1)


def test_automatic_sub_requests_are_not_a_first_response(client, db_session):
    request_type, name, department, laptop, it, laptops = starter(db_session)
    template(db_session, request_type, it, laptops)
    login_as(client, "me@example.com")
    assert raise_starter(client, request_type, name, department).status_code == 204

    db_session.expire_all()
    parent = db_session.exec(select(Ticket).where(Ticket.subject == "A new starter")).one()
    assert sub_requests_of(db_session, parent)
    assert parent.first_responded_at is None


# ---- What is shown ----------------------------------------------------------------------------------


def test_a_split_original_has_no_countdown_whatever_its_state():
    past = now() - timedelta(days=3)
    for status, extra in [
        (TicketStatus.OPEN, {}),
        (TicketStatus.SCHEDULED, {"scheduled_for": now().date()}),
        (TicketStatus.AWAITING_USER, {"sla_paused_at": past}),
        (TicketStatus.IN_PROGRESS, {}),  # every part finished: still until an agent resolves it
        (TicketStatus.RESOLVED, {"resolved_at": now()}),
    ]:
        ticket = Ticket(
            subject="x", requester_email="a@example.com", status=status, priority="p1", created_at=past, triaged_at=past,
            first_response_due_at=past, resolution_due_at=past, **extra,
        )
        view = sla_view(ticket, now(), 25, has_parts=True)
        assert view.state == "parts"
        for chip in (queue_sla(ticket, view, now()), header_sla(ticket, view, now())):
            assert (chip.tone, chip.text) == ("gray", MEASURED_ON_PARTS)
        [resolution] = sla_rows(ticket, now(), 25, has_parts=True)
        assert (resolution.label, resolution.tone, resolution.text, resolution.due) == ("Resolution", "gray", ON_ITS_PARTS, None)
        assert resolution.title == MEASURED_ON_PARTS
        assert sla_view(ticket, now(), 25).state != "parts"  # only with parts


def test_the_ticket_page_keeps_a_met_or_missed_first_response(client, db_session):
    original, _ = triaged_ticket(client, db_session)
    split(client, original, ("One", ""), ("Two", ""))
    db_session.refresh(original)

    first, resolution = sla_rows(original, now(), 25, has_parts=True)

    assert first.label == "First response" and first.tone == "green" and first.text.startswith("Met")
    assert (resolution.text, resolution.title) == (ON_ITS_PARTS, MEASURED_ON_PARTS)
    original.first_response_due_at = now() - timedelta(hours=2)
    assert sla_rows(original, now(), 25, has_parts=True)[0].text.startswith("Missed")


def test_a_backdated_original_still_says_it_has_no_sla():
    ticket = Ticket(subject="x", requester_email="a@example.com", priority="p1", created_at=now(), is_backdated=True)
    view = sla_view(ticket, now(), 25, has_parts=True)
    assert queue_sla(ticket, view, now()).text == "No SLA · backdated"
    assert sla_rows(ticket, now(), 25, has_parts=True) == []


def test_the_ticket_page_and_the_queue_say_measured_on_its_sub_tickets(client, db_session):
    team = create_team(db_session, "Desk")
    agent(client, db_session, member_of=[team])
    original = make_ticket(db_session, team, now(), priority="p1", subject="The original", **overdue())
    [part] = make_parts(db_session, original, team, priority="p1", resolution_due_at=now() + timedelta(days=2))

    page = client.get(f"/tickets/{original.number}").text
    queue = client.get("/tickets").text

    assert f'title="{MEASURED_ON_PARTS}">{ON_ITS_PARTS}</span>' in page  # the box: short, the full wording on hover
    assert MEASURED_ON_PARTS in page and "breached" not in page.lower()
    assert queue.count(MEASURED_ON_PARTS) == 1
    assert MEASURED_ON_PARTS not in client.get(f"/tickets/{part.number}").text


def test_split_original_ids_names_only_the_ones_with_parts(db_session):
    team = create_team(db_session, "Desk")
    original, plain = make_ticket(db_session, team, now()), make_ticket(db_session, team, now())
    [part] = make_parts(db_session, original, team)
    assert split_original_ids(db_session, [original.id, plain.id, part.id]) == {original.id}
    assert split_original_ids(db_session, []) == set()


def test_a_split_problems_parts_each_get_a_review_date(client, db_session):
    team = create_team(db_session, "Desk")
    category = create_category(db_session, team, "Hardware")
    original = new_ticket(db_session, team)
    agent(client, db_session, member_of=[team])
    assert triage(client, original, category, ticket_type="problem").status_code == 200

    split(client, original, ("One", ""), ("Two", ""))

    parts = subs_of(db_session, original)
    assert len(parts) == 2
    for part in parts:
        assert part.next_review_on is not None and part.resolution_due_at is not None
    db_session.refresh(original)
    rows = sla_rows(original, now(), 25, has_parts=True)
    assert [r.label for r in rows] == ["First response", "Review"]


# ---- The queue ----------------------------------------------------------------------------------------


def test_the_queue_figures_leave_a_split_original_out(client, db_session):
    team = create_team(db_session, "Desk")
    agent(client, db_session, member_of=[team])
    nearly = dict(
        priority="p1", first_responded_at=now(), resolution_due_at=now() + timedelta(minutes=1),
    )
    breached = make_ticket(db_session, team, now() - timedelta(days=1), priority="p1", **overdue())
    due_soon = make_ticket(db_session, team, now() - timedelta(days=1), **nearly)
    seen = figures(client.get("/tickets").text)
    assert (seen["breached"], seen["at risk"]) == (1, 1)

    for original in (breached, due_soon):
        make_parts(db_session, original, team)

    seen = figures(client.get("/tickets").text)
    assert (seen.get("breached", 0), seen.get("at risk", 0)) == (0, 0)


def test_the_time_to_breach_sorts_put_a_split_original_with_those_with_no_clock(db_session):
    team = create_team(db_session, "Desk")
    original = make_ticket(db_session, team, now(), priority="p1", subject="original", **overdue())
    running = make_ticket(
        db_session, team, now(), priority="p4", subject="running",
        first_responded_at=now(), resolution_due_at=now() + timedelta(days=5),
    )
    [part] = make_parts(db_session, original, team, status=TicketStatus.OPEN)

    for order in (breach_order(2), breach_order(2, descending=True), queue_order(2)):
        ids = db_session.exec(select(Ticket.id).order_by(*order)).all()
        assert ids.index(running.id) < ids.index(original.id), order


# ---- The MSP handoff ----------------------------------------------------------------------------------


def test_the_msp_handoff_never_picks_a_split_original(db_session, mail_on):  # noqa: F811
    set_msp(db_session)
    team = included_team(db_session)
    original = at_risk(db_session, team, first_response_due_at=START - timedelta(hours=1))
    make_parts(db_session, original, team)

    assert not _eligible(db_session, original, START, THURSDAY_MORNING)  # what the job and the warning both select with
    assert hand_off_due_tickets(db_session, MSP_NOW) == 0
    db_session.refresh(original)
    assert original.msp_sent_at is None


# ---- The SLA report ------------------------------------------------------------------------------------


def test_the_report_leaves_a_split_originals_resolution_out(client, db_session):
    desk = create_team(db_session, "Desk")
    admin = admin_user(client, db_session)
    made = now() - timedelta(days=1)
    # The original: answered in time, its own resolution long overdue.
    original = make_ticket(
        db_session, desk, made, priority="p1", first_response_due_at=now(), first_responded_at=made,
        resolution_due_at=now() - timedelta(hours=5),
    )
    split_events(db_session, original, "split")
    make_parts(
        db_session, original, desk, count=2, priority="p1", status=TicketStatus.RESOLVED, resolved_at=now(),
        resolution_due_at=now() + timedelta(hours=1), first_response_due_at=now() + timedelta(hours=1), first_responded_at=now(),
    )
    # Split before triage: it has no deadlines at all, and is counted once, as split.
    bare = make_ticket(db_session, desk, made)
    make_parts(db_session, bare, desk, priority="p1", resolution_due_at=now() + timedelta(days=1))
    merged = make_ticket(db_session, desk, made, priority="p1", merged_into_id=original.id, **overdue())
    make_parts(db_session, merged, desk, priority="p1", resolution_due_at=now() + timedelta(days=1))
    problem = make_ticket(db_session, desk, made, priority="p1", ticket_type=TicketType.PROBLEM)
    make_parts(db_session, problem, desk, priority="p1", resolution_due_at=now() + timedelta(days=1))
    days = {"from": f"{now() - timedelta(days=3):%Y-%m-%d}", "to": f"{now() + timedelta(days=1):%Y-%m-%d}"}

    report = run(db_session, admin, "sla", days, now=now())

    first_met, first_breached, _, res_met, res_breached, _ = table(report)[("All", "All")]
    assert (res_met, res_breached) == (2, 0)  # the parts; not the original's overdue target
    assert (first_met, first_breached) == (3, 0)  # the two parts and the original's own first response
    found = notes(report)
    assert found[SPLIT_NOTE] == "2"  # original and bare; the merged and the problem have their own notes
    assert found["Left out: merged tickets"] == "1"
    assert found["Left out: problems (measured by review dates)"] == "1"
    assert found["Left out: tickets without an SLA"] == "0"


# ---- Automatic sub-requests, and the times report ----------------------------------------------------


def split_events(db, ticket, *event_types):
    for event_type in event_types:
        make_event(db, ticket, event_type, now())


def answered_original(db, team, made, minutes, *event_types):
    """A finished original answered `minutes` after it was made and resolved 600 minutes after, with one open part; the
    events say how the part was made."""
    original = make_ticket(
        db, team, made, priority="p1", status=TicketStatus.RESOLVED, resolved_at=made + timedelta(minutes=600),
        first_responded_at=made + timedelta(minutes=minutes), first_response_due_at=made + timedelta(minutes=60),
        resolution_due_at=made + timedelta(minutes=60),
    )
    make_parts(db, original, team, priority="p1", resolution_due_at=now() + timedelta(days=1))
    split_events(db, original, *event_types)
    return original


def three_kinds(db, team, made):
    """An agent's split (answered in 10 minutes), automatic sub-requests only (answered in 20, and another never answered
    and overdue) and one with both kinds (answered in 30)."""
    answered_original(db, team, made, 10, "split")
    answered_original(db, team, made, 20, "subrequest")
    unanswered = make_ticket(db, team, made, priority="p1", first_response_due_at=made + timedelta(minutes=60))
    make_parts(db, unanswered, team, priority="p1", resolution_due_at=now() + timedelta(days=1))
    split_events(db, unanswered, "subrequest")
    answered_original(db, team, made, 30, "subrequest", "split")


def recent_days():
    return {"from": f"{now() - timedelta(days=3):%Y-%m-%d}", "to": f"{now() + timedelta(days=1):%Y-%m-%d}"}


def test_the_sla_report_leaves_out_the_first_response_of_automatic_sub_requests_only(client, db_session):
    desk = create_team(db_session, "Desk")
    admin = admin_user(client, db_session)
    three_kinds(db_session, desk, now() - timedelta(days=1))

    report = run(db_session, admin, "sla", recent_days(), now=now())

    first_met, first_breached = table(report)[("All", "All")][:2]
    assert (first_met, first_breached) == (2, 0)  # the agent's split and the one with both kinds
    found = notes(report)
    assert found[SPLIT_NOTE] == "4" and found[SUB_REQUEST_NOTE] == "2"


def test_the_times_report_counts_no_split_resolution_and_no_automatic_first_response(client, db_session):
    desk = create_team(db_session, "Desk")
    admin = admin_user(client, db_session)
    made = now() - timedelta(days=1)
    three_kinds(db_session, desk, made)
    # An ordinary ticket, so both halves have something: answered in 50 minutes, resolved in 100.
    make_ticket(
        db_session, desk, made, priority="p1", status=TicketStatus.RESOLVED,
        first_responded_at=made + timedelta(minutes=50), resolved_at=made + timedelta(minutes=100),
    )

    report = run(db_session, admin, "times", recent_days(), now=now())

    # First response: 10 and 30 (the originals an agent split) and 50. Resolution: the ordinary ticket only.
    assert table(report)[("All", "All")] == [3, 30.0, 30.0, 1, 100.0, 100.0]
    found = notes(report)
    assert found[SPLIT_NOTE] == "4" and found[SUB_REQUEST_NOTE] == "2"


def test_real_sub_requests_and_a_real_split_are_told_apart(client, db_session):
    request_type, name, department, laptop, it, laptops = starter(db_session)
    template(db_session, request_type, it, laptops)
    login_as(client, "me@example.com")
    assert raise_starter(client, request_type, name, department).status_code == 204
    db_session.expire_all()
    parent = db_session.exec(select(Ticket).where(Ticket.subject == "A new starter")).one()
    client.post("/auth/logout")
    original, _ = triaged_ticket_elsewhere(client, db_session)
    split(client, original, ("One", ""), ("Two", ""))

    found = db_session.exec(select(Ticket.id).where(sub_requests_only_sql())).all()

    assert found == [parent.id]


# ---- The mailbox card ---------------------------------------------------------------------------------


def test_the_mailbox_cards_split_leaves_no_breach_on_the_original(client, db_session, mailbox_world):  # noqa: F811
    world = mailbox_world
    give_the_ticket_a_category(db_session, world)
    world.ticket.first_response_due_at = now() + timedelta(hours=1)
    db_session.add(world.ticket)
    db_session.commit()
    rows = [row(world.alex, world.jane, 2, 3), row(world.alex, world.bee, 5, 6)]

    assert confirm_rows(client, world, rows).status_code == 200

    parts = parts_of(db_session, world.ticket)
    db_session.refresh(world.ticket)
    assert len(parts) == 2 and world.ticket.first_responded_at is not None
    page = client.get(f"/tickets/{world.ticket.number}").text
    assert MEASURED_ON_PARTS in page and "breached" not in page.lower()
    for part in parts:
        assert part.sla_starts_at is not None and part.sla_starts_at.replace(tzinfo=timezone.utc) > now()
        assert part.first_response_due_at > part.sla_starts_at
        assert MEASURED_ON_PARTS not in client.get(f"/tickets/{part.number}").text
