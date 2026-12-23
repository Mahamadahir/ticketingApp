"""An inactive account has no agent powers (#340). Nothing here needed a code change: these pin where each refusal comes from.
A signed-in request is refused by the sign-in dependency (app/auth.py `_current_user`); an assignee chosen in a form by
`app.triage._assignee_for` or `visibility.assignable_agents`. The mail and Teams paths are pinned in their own test files."""

from datetime import datetime, timezone

import pytest
from sqlmodel import select

from app.models import Ticket, TicketStatus, User, UserRole
from tests.conftest import add_membership, create_category, create_team, login_as, set_role

AGENT_KINDS = [UserRole.AGENT, UserRole.SUPER_ADMIN]


def person(db_session, team, role, email="worker@example.com", active=True):
    user = User(email=email, display_name="Worker", role=role, is_active=active)
    db_session.add(user)
    db_session.commit()
    db_session.refresh(user)
    add_membership(db_session, user.id, team.id)
    return user


def make_ticket(db_session, team=None, *, status=TicketStatus.OPEN, triaged=True, **fields):
    ticket = Ticket(
        subject="Ticket", requester_email="requester@example.com", team_id=team.id if team else None, status=status,
        triaged_at=datetime.now(timezone.utc) if triaged else None, **fields,
    )
    db_session.add(ticket)
    db_session.commit()
    db_session.refresh(ticket)
    return ticket


# ---- The routes that choose an assignee ----------------------------------------------------------------------------


def desk(client, db_session):
    """A signed-in agent in the team that owns the Hardware category."""
    team = create_team(db_session, "Desk")
    category = create_category(db_session, team)
    me = login_as(client, "me@example.com")
    set_role(db_session, me, UserRole.AGENT, team.id)
    return team, category


def choose(client, db_session, route, team, category, assignee):
    """Posts `route` with `assignee` chosen: the response, and the ticket it would be assigned on (None if none was made)."""
    fields = {"category_id": category.id, "impact": "low", "urgency": "low", "agent_id": assignee.id}
    if route == "raise":
        response = client.post(
            "/portal/new", data={"subject": "Raised", "description": "d", "for_email": "walkin@example.com", **fields},
            follow_redirects=False,
        )
        return response, db_session.exec(select(Ticket).where(Ticket.subject == "Raised")).first()
    if route == "assign":  # a super admin names someone; an agent can only take a ticket for themselves
        me = db_session.exec(select(User).where(User.email == "me@example.com")).one()
        set_role(db_session, me.id, UserRole.SUPER_ADMIN)
        ticket = make_ticket(db_session, team)
        response = client.post(f"/tickets/{ticket.number}/assign", data={"agent_id": assignee.id})
    elif route == "triage":
        ticket = make_ticket(db_session, status=TicketStatus.NEW, triaged=False)
        response = client.post(f"/tickets/{ticket.number}/triage", data={"ticket_type": "incident", **fields})
    else:
        ticket = make_ticket(db_session, team)
        response = client.post(f"/tickets/{ticket.number}/reassign", data={"team_id": team.id, "agent_id": assignee.id})
    db_session.refresh(ticket)
    return response, ticket


@pytest.mark.parametrize("active", [True, False])
@pytest.mark.parametrize("role", AGENT_KINDS)
@pytest.mark.parametrize("route", ["triage", "reassign", "raise", "assign"])
def test_an_inactive_account_cannot_be_chosen_as_assignee(client, db_session, route, role, active):
    team, category = desk(client, db_session)
    chosen = person(db_session, team, role, active=active)

    response, ticket = choose(client, db_session, route, team, category, chosen)

    if active:
        assert response.status_code in (200, 303), response.text
        assert ticket.assigned_agent_id == chosen.id
    else:
        assert response.status_code == 400
        assert ("member of the ticket's team" if route == "assign" else "inactive") in response.text.replace("&#39;", "'")
        assert ticket is None or ticket.assigned_agent_id is None


@pytest.mark.parametrize("role", AGENT_KINDS)
def test_a_signed_in_agent_who_is_deactivated_cannot_act(client, db_session, role):
    team, _ = desk(client, db_session)
    me = db_session.exec(select(User).where(User.email == "me@example.com")).one()
    set_role(db_session, me.id, role)
    ticket = make_ticket(db_session, team)
    me.is_active = False
    db_session.add(me)
    db_session.commit()

    response = client.post(f"/tickets/{ticket.number}/assign", follow_redirects=False)

    assert response.status_code == 303 and response.headers["location"].startswith("/auth/login")
    db_session.refresh(ticket)
    assert ticket.assigned_agent_id is None
