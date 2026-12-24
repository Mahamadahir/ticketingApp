"""#430: the page_head and page_help macros (app/templates/_page_macros.html) on every console and Admin page in scope. Each page
has one `header.page-head` holding its one h1, the actions (where it has any) inside it, and, where it has rules text, a
`details.page-help` with a summary."""

import re

import pytest

from app.models import ApprovalGroup, RequestType, UserRole
from tests.conftest import create_category, create_team, login_as, set_role

# page name -> (url, has actions in the header, has help)
PAGES = {
    "admin home": ("/admin", False, False),
    "users": ("/admin/users", True, False),
    "users link requests": ("/admin/users?tab=links", True, False),
    "new local account": ("/admin/users?new=1", False, False),
    "teams": ("/admin/teams", True, True),
    "approval groups": ("/admin/approval-groups", True, True),
    "categories": ("/admin/categories", True, True),
    "category review": ("/admin/category-review", False, False),
    "request types": ("/admin/request-types", True, True),
    "new request type": ("/admin/request-types?new=1", False, False),
    "canned responses": ("/admin/canned", True, True),
    "email templates": ("/admin/email-templates", False, True),
    "never follow": ("/admin/never-follow", False, True),
    "thanks rules": ("/admin/thanks-rules", False, True),
    "treat as empty": ("/admin/treat-as-empty", False, True),
    "mail intake": ("/admin/mail-intake", False, True),
    "outbound mail": ("/admin/outbound-mail", False, True),
    "settings": ("/admin/settings", False, False),
    "settings reset": ("/admin/settings/reset?group=approvals", False, False),
    "scheduled jobs": ("/admin/scheduled-jobs", False, True),
    "outage mode": ("/admin/outage", False, True),
    "data protection": ("/admin/data-protection", False, True),
    "audit log": ("/admin/audit-log", False, False),
    "activity log": ("/admin/activity-log", False, True),
    "job runs": ("/admin/job-runs", False, True),
    "feedback": ("/admin/feedback", False, False),
    "msp mail": ("/msp-mail", False, True),
    "reports": ("/reports", False, False),
    "team activity": ("/tickets/activity", False, True),
    "my notification settings": ("/settings/notifications", False, False),
}


@pytest.fixture
def super_admin(client, db_session):
    team = create_team(db_session, "Service Desk")
    create_category(db_session, team, "Hardware")
    group = ApprovalGroup(name="Managers")
    db_session.add(group)
    db_session.commit()
    db_session.add(RequestType(name="New starter", approval_group_id=group.id))
    db_session.commit()
    user_id = login_as(client, "admin@example.com", "Admin Person")
    set_role(db_session, user_id, UserRole.SUPER_ADMIN, team.id)
    db_session.commit()
    return user_id


def page_head_of(html):
    """The markup of the page's header.page-head, or None."""
    found = re.search(r'<header class="page-head">(.*?)</header>', html, re.S)
    return found.group(1) if found else None


@pytest.mark.parametrize("name", list(PAGES))
def test_page_has_one_header_with_its_title(client, super_admin, name):
    url, has_actions, has_help = PAGES[name]
    response = client.get(url)
    assert response.status_code == 200
    html = response.text
    head = page_head_of(html)
    assert head is not None, f"{name}: no header.page-head"
    assert html.count("<h1") == 1, f"{name}: more than one h1"
    assert "<h1" in head, f"{name}: the h1 is outside the page header"
    assert 'class="page-actions"' in head or not has_actions, f"{name}: the actions are not in the page header"
    if has_actions:
        assert 'class="page-actions"' in head and "btn" in head.split('class="page-actions"', 1)[1]
    if has_help:
        assert re.search(r'<details class="page-help">\s*<summary>[^<]+</summary>', html), f"{name}: no page help"
        assert html.index('class="page-help"') > html.index('class="page-head"')
    else:
        assert 'class="page-help"' not in html


def test_the_help_does_not_hold_the_warnings(client, super_admin):
    """Outbound mail's sending mode and the Anonymise card's warning are visible without opening the help."""
    mail = client.get("/admin/outbound-mail").text
    outside = re.sub(r'<details class="page-help">.*?</details>', "", mail, flags=re.S)
    assert "Sending is" in outside
    protection = client.get("/admin/data-protection").text
    outside = re.sub(r'<details class="page-help">.*?</details>', "", protection, flags=re.S)
    assert "This cannot be undone." in outside


def test_the_request_type_editor_and_the_msp_title(client, super_admin, db_session):
    from sqlmodel import select
    request_type = db_session.exec(select(RequestType)).first()
    html = client.get(f"/admin/request-types?type={request_type.id}").text
    head = page_head_of(html)
    assert head is not None and "<h1>New starter</h1>" in head and 'class="page-actions"' in head
    assert "<h1>MSP mail</h1>" in client.get("/msp-mail").text


def test_status_card_lives_in_page_macros_and_the_old_file_is_gone():
    """#485: status_card is one more page macro in _page_macros.html; no template imports _status_macros.html."""
    from pathlib import Path

    templates = Path(__file__).resolve().parent.parent / "app" / "templates"
    assert not (templates / "_status_macros.html").exists()
    assert "{% macro status_card(" in (templates / "_page_macros.html").read_text(encoding="utf-8")
    for path in templates.rglob("*.html"):
        assert "_status_macros" not in path.read_text(encoding="utf-8"), f"{path.name} still names _status_macros.html"
