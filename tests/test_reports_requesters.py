"""#490: the Request type breakdown in Volume, and the Top requesters report (counted per person)."""

import csv
import io

from app.identity import LINK_ACTIVE
from app.models import LinkedIdentity, RequestType, TicketStatus, TicketType, User, UserPermission, UserRole
from app.permissions import VIEW_REPORTS
from app.report_kit import group_by_person
from tests.conftest import create_team, login_as, set_role
from tests.test_reports import admin_user, at, make_ticket, notes, run

SR = TicketType.SERVICE_REQUEST


def person(db, email, name):
    user = User(email=email, display_name=name, role=UserRole.END_USER)
    db.add(user)
    db.commit()
    db.refresh(user)
    return user


def request_type(db, name):
    item = RequestType(name=name)
    db.add(item)
    db.commit()
    db.refresh(item)
    return item


def counts(report, breakdown):
    return {row[1]: row[2] for row in report.rows if row[0] == breakdown}


# ---- Volume: Request type ------------------------------------------------------------------------------------


def test_volume_request_type_counts_service_requests_only(db_session, client):
    desk = create_team(db_session, "Desk")
    admin = admin_user(client, db_session)
    printing, starter = request_type(db_session, "Printing"), request_type(db_session, "Starter")
    for _ in range(2):
        make_ticket(db_session, desk, at("2026-10-05"), ticket_type=SR, request_type_id=printing.id)
    make_ticket(db_session, desk, at("2026-10-05"), ticket_type=SR, request_type_id=starter.id)
    make_ticket(db_session, desk, at("2026-10-05"), ticket_type=SR)
    make_ticket(db_session, desk, at("2026-10-05"))  # an incident: not in this breakdown

    report = run(db_session, admin, "volume")

    assert counts(report, "Request type") == {"Printing": 2, "Starter": 1, "No request type": 1}
    assert [row[1] for row in report.rows if row[0] == "Request type"][0] == "Printing"  # most first
    assert notes(report)["Tickets created in the range"] == "5"
    for breakdown in ("Category", "Team", "Type", "Source"):
        assert sum(counts(report, breakdown).values()) == 5
    assert "Request type counts Service Requests only" in report.description


# ---- Top requesters ------------------------------------------------------------------------------------------


def test_two_linked_addresses_are_one_row_and_both_are_counted(db_session, client):
    desk = create_team(db_session, "Desk")
    admin = admin_user(client, db_session)
    ann = person(db_session, "ann@example.com", "Ann")
    db_session.add(LinkedIdentity(main_user_id=ann.id, email="ann.old@example.com", method="admin", status=LINK_ACTIVE))
    db_session.commit()
    make_ticket(db_session, desk, at("2026-10-05"), requester_email="ann@example.com")
    make_ticket(db_session, desk, at("2026-10-06"), requester_email=" Ann.Old@Example.com ")
    make_ticket(db_session, desk, at("2026-10-07"), requester_email="ANN@example.com")

    report = run(db_session, admin, "requesters")

    assert [row[:2] for row in report.rows] == [["Ann", 3]]
    assert report.links == [f"/tickets?requester={ann.id}"]


def test_ordering_cap_per_type_counts_and_open_now(db_session, client):
    desk = create_team(db_session, "Desk")
    admin = admin_user(client, db_session)
    for n in range(27):
        make_ticket(db_session, desk, at("2026-10-05"), requester_email=f"u{n:02d}@example.com")
    for _ in range(2):
        make_ticket(db_session, desk, at("2026-10-05"), requester_email="u05@example.com")
    make_ticket(db_session, desk, at("2026-10-05"), requester_email="u05@example.com", ticket_type=SR, status=TicketStatus.CLOSED)
    make_ticket(db_session, desk, at("2026-10-05"), requester_email="u07@example.com", status=TicketStatus.RESOLVED)

    report = run(db_session, admin, "requesters")

    assert report.columns == ["Requester", "Tickets", "Incident", "Service request", "Open now"]
    assert len(report.rows) == 25
    assert report.rows[0] == ["u05@example.com", 4, 3, 1, 3]
    assert report.rows[1] == ["u07@example.com", 2, 2, 0, 1]
    assert report.rows[2][:2] == ["u00@example.com", 1]  # then the rest, by name
    assert report.links == [None] * 25  # nobody here has an account
    assert notes(report)["People who raised tickets in the range"] == "27"


def test_a_requester_with_no_account_is_keyed_by_the_normalised_address(db_session, client):
    desk = create_team(db_session, "Desk")
    admin = admin_user(client, db_session)
    make_ticket(db_session, desk, at("2026-10-05"), requester_email="Who@Example.com")
    make_ticket(db_session, desk, at("2026-10-05"), requester_email=" who@example.com ")
    report = run(db_session, admin, "requesters")
    assert [row[:2] for row in report.rows] == [["who@example.com", 2]]


def test_the_range_and_the_visibility_filters_apply(db_session, client):
    desk = create_team(db_session, "Desk")
    net = create_team(db_session, "Net")
    make_ticket(db_session, desk, at("2026-10-05"), requester_email="a@example.com")
    make_ticket(db_session, net, at("2026-10-05"), requester_email="a@example.com")
    make_ticket(db_session, net, at("2026-10-05"), requester_email="b@example.com")
    make_ticket(db_session, desk, at("2026-09-20"), requester_email="a@example.com")  # outside the range
    make_ticket(db_session, desk, at("2026-10-06"), requester_email="a@example.com", is_backdated=True)  # included
    lead_id = login_as(client, "lead@example.com")
    set_role(db_session, lead_id, UserRole.AGENT, desk.id)
    db_session.add(UserPermission(user_id=lead_id, permission=VIEW_REPORTS))
    db_session.commit()
    lead = db_session.get(User, lead_id)
    lead.time_zone = "UTC"
    db_session.add(lead)
    db_session.commit()

    assert [row[:2] for row in run(db_session, lead, "requesters").rows] == [["a@example.com", 2]]
    admin = admin_user(client, db_session, "boss@example.com")
    assert [row[:2] for row in run(db_session, admin, "requesters").rows] == [["a@example.com", 3], ["b@example.com", 1]]
    assert [row[:2] for row in run(db_session, admin, "requesters", {"team": str(net.id)}).rows] == [["a@example.com", 1], ["b@example.com", 1]]


def test_the_page_links_a_known_person_and_the_csv_is_plain_text(db_session, client):
    desk = create_team(db_session, "Desk")
    admin_user(client, db_session)
    ann = person(db_session, "ann@example.com", "<b>Ann</b>")
    make_ticket(db_session, desk, at("2026-10-05"), requester_email="ann@example.com")
    make_ticket(db_session, desk, at("2026-10-05"), requester_email="x@example.com")

    page = client.get("/reports/requesters?from=2026-10-01&to=2026-10-31")
    assert page.status_code == 200
    assert f'<a href="/tickets?requester={ann.id}">&lt;b&gt;Ann&lt;/b&gt;</a>' in page.text
    assert "<b>Ann</b>" not in page.text

    resp = client.get("/reports/requesters/csv?from=2026-10-01&to=2026-10-31")
    assert resp.status_code == 200
    body = resp.content.decode("utf-8-sig")
    rows = list(csv.reader(io.StringIO(body)))
    assert rows[0] == ["Requester", "Tickets", "Incident", "Open now"]
    assert "<a " not in body and "href" not in body
    assert ["<b>Ann</b>", "1", "1", "1"] in rows


def test_group_by_person_helper_folds_linked_addresses(db_session):
    ann = person(db_session, "ann@example.com", "Ann")
    db_session.add(LinkedIdentity(main_user_id=ann.id, email="ann2@example.com", method="admin", status=LINK_ACTIVE))
    db_session.add(LinkedIdentity(main_user_id=ann.id, email="gone@example.com", method="admin", status="unlinked"))
    db_session.commit()
    groups = group_by_person(db_session, [("ann2@example.com", 1), ("Ann@example.com", 2), ("gone@example.com", 3), ("", 4)])
    by_name = {g.name: g for g in groups}
    assert set(by_name) == {"Ann", "gone@example.com", ""}
    assert by_name["Ann"].user.id == ann.id and by_name["Ann"].items == [("ann2@example.com", 1), ("Ann@example.com", 2)]
