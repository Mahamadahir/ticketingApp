"""The data migration that gives the seeded mailbox types the "Mailbox access approvers" group (#519): idempotent, never changes a
type that already has a group, reuses a group of that name, and makes the portal offer "Someone else's" mailbox."""

import importlib.util
from pathlib import Path

from alembic.migration import MigrationContext
from alembic.operations import Operations
from sqlmodel import select

from app.approval_groups import add_member
from app.models import User, ApprovalGroup, ApprovalGroupMember, RequestType
from app.request_types import TypeDefaults, offers_someone_elses, update_request_type
from tests.conftest import create_category, create_team
from tests.test_portal_mailbox import directory, fake_exchange, signed_in  # noqa: F401  (fixtures)
from tests.test_request_types import group_of

VERSIONS = Path(__file__).resolve().parent.parent / "migrations" / "versions"


def load(name, filename):
    spec = importlib.util.spec_from_file_location(name, VERSIONS / filename)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


seed_types = load("seed_mailbox_types_for_519", "c3f8a2d6b941_seed_mailbox_request_types.py")
migration = load("seed_mailbox_approvers", "d7b3e9a15c28_seed_mailbox_access_approvers_group.py")


def run(db_session, module, direction="upgrade"):
    with Operations.context(MigrationContext.configure(db_session.connection())):
        getattr(module, direction)()
    db_session.expire_all()


def seeded(db_session):
    run(db_session, seed_types)
    return db_session.exec(select(RequestType).where(RequestType.mailbox_action.is_not(None)).order_by(RequestType.id)).all()


def groups(db_session):
    return db_session.exec(select(ApprovalGroup).where(ApprovalGroup.name == migration.GROUP_NAME)).all()


def test_it_creates_the_group_with_no_members_and_links_both_types(db_session):
    types = seeded(db_session)
    run(db_session, migration)
    [group] = groups(db_session)
    assert group.pauses_sla is True
    assert db_session.exec(select(ApprovalGroupMember).where(ApprovalGroupMember.group_id == group.id)).all() == []
    for row in types:
        db_session.refresh(row)
        assert row.approval_group_id == group.id and offers_someone_elses(row)
        assert row.is_active is False  # nothing else about the type changed


def test_running_it_twice_changes_nothing(db_session):
    seeded(db_session)
    run(db_session, migration)
    [group] = groups(db_session)
    run(db_session, migration)
    assert [g.id for g in groups(db_session)] == [group.id]
    assert {r.approval_group_id for r in db_session.exec(select(RequestType)).all()} == {group.id}


def test_a_type_that_already_has_a_group_keeps_it(db_session):
    forwarding, access = seeded(db_session)
    mine = group_of(db_session, "Our own approvers", ())
    forwarding.approval_group_id = mine.id
    db_session.add(forwarding)
    db_session.commit()
    run(db_session, migration)
    db_session.refresh(forwarding)
    db_session.refresh(access)
    assert forwarding.approval_group_id == mine.id
    assert access.approval_group_id == groups(db_session)[0].id


def test_an_existing_group_of_that_name_is_reused_with_its_members(db_session):
    existing = group_of(db_session, "mailbox ACCESS approvers", ("it1@example.com",))
    db_session.commit()
    types = seeded(db_session)
    run(db_session, migration)
    assert db_session.exec(select(ApprovalGroup).where(ApprovalGroup.name.ilike(migration.GROUP_NAME))).all() == [existing]
    assert {r.approval_group_id for r in types} == {existing.id}
    assert len(db_session.exec(select(ApprovalGroupMember).where(ApprovalGroupMember.group_id == existing.id)).all()) == 1


def test_other_types_are_left_alone_and_the_downgrade_is_a_no_op(db_session):
    plain = RequestType(name="Laptop", description="d", is_active=True, pass_percent=51)
    db_session.add(plain)
    db_session.commit()
    types = seeded(db_session)
    run(db_session, migration)
    run(db_session, migration, "downgrade")
    db_session.refresh(plain)
    assert plain.approval_group_id is None
    assert all(db_session.refresh(r) or r.approval_group_id is not None for r in types)


def test_the_editor_accepts_the_group_on_an_inactive_type_and_needs_a_member_to_switch_it_on(db_session):
    import pytest
    from app.request_types import RequestTypeError

    forwarding, _ = seeded(db_session)
    run(db_session, migration)
    db_session.refresh(forwarding)
    team = create_team(db_session, "Service Desk")
    category = create_category(db_session, team, "Mailbox")
    defaults = TypeDefaults(team.id, category.id)
    # Saving as it is (51 %, no self-approval) is accepted while off.
    update_request_type(db_session, forwarding, forwarding.name, forwarding.description, forwarding.approval_group_id, 51, False, defaults=defaults)
    with pytest.raises(RequestTypeError, match="at least one member"):
        update_request_type(db_session, forwarding, forwarding.name, forwarding.description, forwarding.approval_group_id, 51, True, defaults=defaults)
    db_session.rollback()


def test_the_portal_offers_someone_elses_on_both_forms(client, db_session, directory):
    forwarding, access = seeded(db_session)
    run(db_session, migration)
    [group] = groups(db_session)
    db_session.add(User(email="it1@example.com", display_name="IT One"))
    db_session.flush()
    add_member(db_session, group, "it1@example.com")
    team = create_team(db_session, "Service Desk")
    category = create_category(db_session, team, "Mailbox")
    for row in (forwarding, access):
        db_session.refresh(row)
        update_request_type(db_session, row, row.name, row.description, row.approval_group_id, 51, True, defaults=TypeDefaults(team.id, category.id))
    db_session.commit()
    signed_in(client, db_session)
    for row in (forwarding, access):
        page = client.get(f"/portal/new?request_type_id={row.id}").text
        assert 'name="whose"' in page and 'value="other"' in page


def test_an_active_type_gets_the_group_only_when_it_has_an_active_member(db_session):
    forwarding, access = seeded(db_session)
    for row in (forwarding, access):
        row.is_active = True  # an admin switched them on with no group
        db_session.add(row)
    db_session.commit()
    run(db_session, migration)
    [group] = groups(db_session)
    db_session.refresh(forwarding)
    assert forwarding.approval_group_id is None  # an empty group would leave "Someone else's" with nobody to ask
    db_session.add(User(email="it1@example.com", display_name="IT One"))
    db_session.flush()
    add_member(db_session, group, "it1@example.com")
    db_session.commit()
    run(db_session, migration)
    db_session.refresh(forwarding)
    db_session.refresh(access)
    assert forwarding.approval_group_id == group.id and access.approval_group_id == group.id
