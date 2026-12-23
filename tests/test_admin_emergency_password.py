"""A super admin sets or resets an agent's emergency password from the person page (#428). The app makes it up and
shows it once, in the response; nothing else ever holds it."""

import re

from sqlmodel import select

from app import emergency, outage
from app.breakglass import create_account
from app.models import ActivityLog, AuditLog, User, UserRole
from app.settings_store import EMERGENCY_PASSWORD_MIN_LENGTH, set_setting
from tests.conftest import login_as, set_role
from tests.test_admin_users_page import boss, card, page, person


def url(user) -> str:
    return f"/admin/users/{user.id}/emergency-password"


def shown(response) -> str:
    found = re.search(r"<code data-emergency-password>([^<]+)</code>", response.text)
    assert found, "no password shown"
    return found.group(1)


def outage_on(db_session):
    create_account(db_session, "breakglass1")
    glass = db_session.exec(select(User).where(User.is_break_glass)).first()
    outage.turn_on(db_session, glass)
    db_session.commit()


def audit_rows(db_session):
    db_session.expire_all()
    return list(db_session.exec(select(AuditLog)).all())


def test_set_for_an_agent_with_none(client, db_session):
    boss(client, db_session)
    agent = person(db_session, "ann@example.com")
    assert "Set emergency password" in card(page(client, agent.id), "signin")
    response = client.post(url(agent), follow_redirects=False)
    assert response.status_code == 200
    assert response.headers["cache-control"] == "no-store"
    password = shown(response)
    assert "will not be shown again" in response.text
    db_session.expire_all()
    agent = db_session.get(User, agent.id)
    assert agent.emergency_password_hash and agent.emergency_password_hash != password
    assert agent.emergency_password_set_at is not None and agent.emergency_password_used_at is None
    [row] = [a for a in audit_rows(db_session) if a.action == "emergency_password_set_by_admin"]
    assert row.actor_email == "boss@example.com" and row.entity_id == agent.id
    outage_on(db_session)
    assert emergency.attempt_emergency_login(db_session, "ann@example.com", password).user is not None


def test_reset_replaces_it_and_clears_used_and_lock(client, db_session):
    boss(client, db_session)
    agent = person(db_session, "ann@example.com")
    first = shown(client.post(url(agent)))
    outage_on(db_session)
    assert "Reset emergency password" in card(page(client, agent.id), "signin")
    agent = db_session.get(User, agent.id)
    emergency.set_password(db_session, agent, "x" * 20)  # a known one, then mark it used
    agent.emergency_password_used_at = agent.emergency_password_set_at
    agent.failed_login_count = 3
    db_session.add(agent)
    db_session.commit()
    second = shown(client.post(url(agent)))
    assert second != first
    db_session.expire_all()
    agent = db_session.get(User, agent.id)
    assert agent.emergency_password_used_at is None and agent.failed_login_count == 0 and agent.locked_until is None
    assert emergency.attempt_emergency_login(db_session, "ann@example.com", "x" * 20).user is None
    assert emergency.attempt_emergency_login(db_session, "ann@example.com", second).user is not None
    [row] = [a for a in audit_rows(db_session) if a.action == "emergency_password_reset_by_admin"]
    assert "failed attempts" in row.detail


def test_shown_once_and_never_logged(client, db_session):
    boss(client, db_session)
    agent = person(db_session, "ann@example.com")
    response = client.post(url(agent))
    password = shown(response)
    assert password not in page(client, agent.id)
    for row in audit_rows(db_session):
        assert password not in f"{row.detail} {row.action} {row.actor_email}"
    for row in db_session.exec(select(ActivityLog)).all():
        assert password not in f"{row.detail}"
    assert password not in str(response.url)


def test_refused_in_the_sign_in_card(client, db_session):
    boss(client, db_session)
    create_account(db_session, "breakglass1")
    glass = db_session.exec(select(User).where(User.is_break_glass)).first()
    for target in (person(db_session, "eve@example.com", role=UserRole.END_USER), glass, person(db_session, "old@example.com", is_active=False)):
        response = client.post(url(target))
        assert response.status_code == 400, target.email
        assert 'role="alert"' in card(response.text, "signin")
        assert "data-emergency-password" not in response.text
        db_session.expire_all()
        assert db_session.get(User, target.id).emergency_password_hash is None


def test_not_drawn_for_an_inactive_account(client, db_session):
    boss(client, db_session)
    assert "emergency-password" not in page(client, person(db_session, "old@example.com", is_active=False).id)


def test_not_drawn_for_end_users_or_break_glass(client, db_session):
    boss(client, db_session)
    create_account(db_session, "breakglass1")
    glass = db_session.exec(select(User).where(User.is_break_glass)).first()
    end_user = person(db_session, "eve@example.com", role=UserRole.END_USER)
    for target in (end_user, glass):
        assert "emergency-password" not in page(client, target.id)


def test_non_super_admins_get_403(client, db_session):
    agent = person(db_session, "ann@example.com")
    user_id = login_as(client, "other@example.com", "Other")
    set_role(db_session, user_id, UserRole.AGENT)
    assert client.post(url(agent)).status_code == 403


def test_generated_password_meets_a_raised_minimum(client, db_session):
    boss(client, db_session)
    agent = person(db_session, "ann@example.com")
    set_setting(db_session, EMERGENCY_PASSWORD_MIN_LENGTH, "40")
    db_session.commit()
    assert len(shown(client.post(url(agent)))) >= 40


def test_card_says_when_it_was_set_and_whether_used(client, db_session):
    boss(client, db_session)
    agent = person(db_session, "ann@example.com")
    assert "None set" in card(page(client, agent.id), "signin")
    client.post(url(agent))
    html = card(page(client, agent.id), "signin")
    assert "Not used in the current outage" in html
