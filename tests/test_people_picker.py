"""The shared people picker (#497): GET /people/search in its three modes, Admin > Approval groups add member by picker (anyone in the
directory; an account made on the spot and found again by the object id at sign-in), and Admin > Users Link two accounts in local
mode. The directory fixture and helpers are those of the portal mailbox tests."""

import re
from pathlib import Path

import pytest
from sqlmodel import select

from app import identity, people_directory
from app.approval_groups import create_group, members_of
from app.config import settings
from app.models import ApprovalGroup, AuditLog, LinkedIdentity, User, UserRole
from tests.conftest import login_as, set_role
from tests.test_portal_mailbox import directory, raw_user  # noqa: F401  (a fixture and a helper)
from tests.test_request_types import admin, person

NEW_OID = "11111111-aaaa-bbbb-cccc-000000000001"


def agent(client, db_session, email="agent@example.com", role=UserRole.AGENT):
    set_role(db_session, login_as(client, email), role)


def search(client, mode, q):
    return client.get("/people/search", params={"mode": mode, "q": q}, follow_redirects=False)


def made_group(db_session, name="Managers"):
    group = create_group(db_session, name)
    db_session.commit()
    db_session.refresh(group)
    return group


# ---- The endpoint -----------------------------------------------------------------------------------------------------------


def test_only_agents_and_super_admins_may_search(client, db_session):
    assert search(client, "directory", "jane").status_code in (303, 307, 401, 403)  # not signed in
    login_as(client, "requester@example.com")
    assert search(client, "directory", "jane").status_code == 403
    client.post("/auth/logout")
    agent(client, db_session, "a@example.com", UserRole.AGENT)
    assert search(client, "directory", "jane").status_code == 200
    client.post("/auth/logout")
    agent(client, db_session, "s@example.com", UserRole.SUPER_ADMIN)
    assert search(client, "directory", "jane").status_code == 200


def test_an_unknown_mode_is_refused(client, db_session):
    agent(client, db_session)
    assert search(client, "everyone", "jane").status_code == 400


def test_directory_mode_lists_the_directory_and_never_offers_an_address(client, db_session, directory):
    agent(client, db_session)
    directory["o1"] = raw_user("o1", "Jane Friend", "jane@example.com")
    directory["o2"] = raw_user("o2", "Jane Off", "off@example.com", enabled=False)
    directory["o3"] = raw_user("o3", "Jane Guest", "guest@outside.com", kind="Guest")
    page = search(client, "directory", "jane").text
    assert 'data-oid="o1"' in page and "o2" not in page and "o3" not in page
    nobody = search(client, "directory", "someone@outside.com").text
    assert "Use someone@outside.com" not in nobody and "data-address" not in nobody


def test_directory_mode_does_not_apply_the_mailbox_rules(client, db_session, directory, monkeypatch):
    """Not the signed-in person excluded, not the mailbox blocklist: those are mailbox rules."""
    agent(client, db_session, "me@example.com")
    directory["me"] = raw_user("me", "Me Myself", "me@example.com")
    directory["bl"] = raw_user("bl", "Blocked Person", "blocked@example.com")
    monkeypatch.setattr(settings, "graph_shared_mailbox", "blocked@example.com")
    assert 'data-oid="me"' in search(client, "directory", "myself").text
    assert 'data-oid="bl"' in search(client, "directory", "blocked").text


def test_directory_or_address_offers_use_address_only_for_a_valid_address_with_no_match(client, db_session, directory):
    agent(client, db_session)
    directory["o1"] = raw_user("o1", "Jane Friend", "jane@example.com")
    outside = search(client, "directory_or_address", "contractor@outside.com").text
    assert "Use contractor@outside.com" in outside and 'data-address="contractor@outside.com"' in outside
    assert "Use jane@example.com" not in search(client, "directory_or_address", "jane@example.com").text  # found: no second choice
    assert 'data-oid="o1"' in search(client, "directory_or_address", "jane@example.com").text
    assert "Use " not in search(client, "directory_or_address", "contractor").text  # not an address
    assert "Use " not in search(client, "directory_or_address", "not an@address").text  # not a valid one
    assert "Use Jane Friend <jane@elsewhere.com>" not in search(client, "directory_or_address", "Jane Friend <jane@elsewhere.com>").text
    assert 'data-address="jane@elsewhere.com"' in search(client, "directory_or_address", "Jane Friend <jane@elsewhere.com>").text


def test_local_mode_lists_people_with_accounts_and_asks_graph_nothing(client, db_session, directory, monkeypatch):
    agent(client, db_session)
    person(client, db_session, "old.jane@example.com", "Jane Old")
    login_as(client, "agent@example.com")
    directory["o1"] = raw_user("o1", "Jane In Directory", "jane.dir@example.com")  # in Entra, no account here
    monkeypatch.setattr("app.graph_client.graph_client.search_users", lambda *a, **k: pytest.fail("local mode must not ask Graph"))
    page = search(client, "local", "jane").text
    assert "old.jane@example.com" in page and "Jane In Directory" not in page and "Use " not in page
    user = db_session.exec(select(User).where(User.email == "old.jane@example.com")).one()
    assert f'data-oid="local-{user.id}"' in page


def test_local_mode_marks_inactive_accounts_and_leaves_out_break_glass(client, db_session):
    agent(client, db_session)
    db_session.add(User(email="gone.sam@example.com", display_name="Sam Gone", is_active=False))
    db_session.add(User(email="bg.sam@example.com", display_name="Sam Glass", is_break_glass=True))
    db_session.commit()
    page = search(client, "local", "sam").text
    assert "gone.sam@example.com" in page and "Inactive account" in page and "bg.sam@example.com" not in page


def test_every_mode_wants_two_characters_and_gives_at_most_ten(client, db_session, directory):
    agent(client, db_session)
    for index in range(15):
        directory[f"p{index}"] = raw_user(f"p{index}", f"Pat {index}", f"pat{index}@example.com")
        db_session.add(User(email=f"pat{index}@local.test", display_name=f"Pat {index}"))
    db_session.commit()
    for mode in ("directory", "directory_or_address", "local"):
        assert "at least 2" in search(client, mode, "p").text
        assert search(client, mode, "pat").text.count("data-oid=") == 10


def test_a_directory_failure_is_said_plainly(client, db_session, directory, monkeypatch):
    agent(client, db_session)

    def broken(text, limit=25):
        raise RuntimeError("graph down")

    monkeypatch.setattr("app.graph_client.graph_client.search_users", broken)
    response = search(client, "directory", "jane")
    assert response.status_code == 200 and "could not be searched" in response.text and "graph down" not in response.text


def test_the_search_is_rate_limited(client, db_session, monkeypatch):
    agent(client, db_session)
    monkeypatch.setattr(settings, "rate_limit_people_search_per_minute", 3)
    codes = [search(client, "local", "jane").status_code for _ in range(5)]
    assert codes[:3] == [200, 200, 200] and codes[3:] == [429, 429]


# ---- Approval groups: add member ---------------------------------------------------------------------------------------------


def add(client, group, **data):
    return client.post(f"/admin/approval-groups/{group.id}/members", data=data, follow_redirects=False)


def accounts(db_session, email):
    db_session.expire_all()
    return db_session.exec(select(User).where(User.email == email)).all()


def test_the_group_page_uses_the_picker_with_a_plain_email_field_inside(client, db_session):
    group = made_group(db_session)
    admin(client, db_session)
    page = client.get(f"/admin/approval-groups?group={group.id}").text
    assert 'data-pp-mode="directory"' in page and 'name="member_object_id"' in page and "people-picker.js" in page
    assert re.search(r'<input type="email" id="pp-member-\d+-q" name="email"[^>]*required', page)  # the no-JavaScript path


def test_a_person_with_an_account_is_added_by_the_picker(client, db_session, directory):
    group = made_group(db_session)
    person(client, db_session, "boss@example.com", "Big Boss")
    boss = db_session.exec(select(User).where(User.email == "boss@example.com")).one()
    boss.entra_object_id = "boss-oid"
    db_session.add(boss)
    db_session.commit()
    directory["boss-oid"] = raw_user("boss-oid", "Big Boss", "boss@example.com")
    admin(client, db_session)
    assert add(client, group, member_object_id="boss-oid", email="").status_code == 303
    db_session.expire_all()
    assert [u.id for u in members_of(db_session, group.id)] == [boss.id]
    assert len(accounts(db_session, "boss@example.com")) == 1


def test_a_directory_person_with_no_account_gets_one_account_and_a_later_sign_in_finds_it(client, db_session, directory):
    group = made_group(db_session)
    directory[NEW_OID] = raw_user(NEW_OID, "Nina New", "Nina.New@Example.com")
    admin(client, db_session)
    assert add(client, group, member_object_id=NEW_OID).status_code == 303
    [created] = accounts(db_session, "nina.new@example.com")
    assert created.entra_object_id == NEW_OID and created.display_name == "Nina New" and created.role == UserRole.END_USER
    assert [u.id for u in members_of(db_session, group.id)] == [created.id]
    log = [(a.action, a.detail) for a in db_session.exec(select(AuditLog).where(AuditLog.action.in_(["created_from_directory", "member_added"])))]
    assert any(a == "created_from_directory" and NEW_OID in d for a, d in log)
    assert ("member_added", "nina.new@example.com (account created from the directory)") in log
    # Adding the same person again is a duplicate, not a second account.
    assert add(client, group, member_object_id=NEW_OID).status_code == 400
    # Her first sign-in, matched on the object id, is that same account.
    signed_in = identity.resolve_sso_user(db_session, NEW_OID, "Nina.New@Example.com", "Nina New")
    assert signed_in.id == created.id
    assert len(accounts(db_session, "nina.new@example.com")) == 1


def test_a_sign_in_after_the_directory_address_changed_still_finds_the_account(client, db_session, directory):
    """Matching is on the object id, not the address: the account made on the spot is found even if the sign-in carries a new address."""
    group = made_group(db_session)
    directory[NEW_OID] = raw_user(NEW_OID, "Nina New", "nina.new@example.com")
    admin(client, db_session)
    add(client, group, member_object_id=NEW_OID)
    [created] = accounts(db_session, "nina.new@example.com")
    assert identity.resolve_sso_user(db_session, NEW_OID, "nina.renamed@example.com", "Nina Renamed").id == created.id
    assert db_session.exec(select(User).where(User.entra_object_id == NEW_OID)).all() == [created]


def test_an_account_with_the_address_and_no_object_id_is_used_and_not_duplicated(client, db_session, directory):
    group = made_group(db_session)
    db_session.add(User(email="early@example.com", display_name="Early Bird"))
    db_session.commit()
    directory[NEW_OID] = raw_user(NEW_OID, "Early Bird", "early@example.com")
    admin(client, db_session)
    assert add(client, group, member_object_id=NEW_OID).status_code == 303
    [early] = accounts(db_session, "early@example.com")
    assert [u.id for u in members_of(db_session, group.id)] == [early.id]
    assert identity.resolve_sso_user(db_session, NEW_OID, "early@example.com", "Early Bird").id == early.id  # sign-in binds the id
    assert len(accounts(db_session, "early@example.com")) == 1


def test_an_account_bound_to_a_different_object_id_is_refused(client, db_session, directory):
    group = made_group(db_session)
    db_session.add(User(email="clash@example.com", display_name="Clash", entra_object_id="someone-else"))
    db_session.commit()
    directory[NEW_OID] = raw_user(NEW_OID, "Clash", "clash@example.com")
    admin(client, db_session)
    response = add(client, group, member_object_id=NEW_OID)
    assert response.status_code == 400 and "different directory account" in response.text
    assert members_of(db_session, group.id) == [] and len(accounts(db_session, "clash@example.com")) == 1


def test_a_tampered_object_id_is_refused_and_creates_nothing(client, db_session, directory):
    group = made_group(db_session)
    directory[NEW_OID] = raw_user(NEW_OID, "Nina New", "nina.new@example.com")
    admin(client, db_session)
    for bad in ("not-in-the-directory", NEW_OID + "x", "local-999999", "nina.new@example.com"):
        response = add(client, group, member_object_id=bad)
        assert response.status_code == 400, bad
    assert accounts(db_session, "nina.new@example.com") == [] and members_of(db_session, group.id) == []


def test_a_displayed_name_is_never_trusted(client, db_session, directory):
    """Only the object id is read: a doctored name or address field beside it changes nothing."""
    group = made_group(db_session)
    directory[NEW_OID] = raw_user(NEW_OID, "Nina New", "nina.new@example.com")
    admin(client, db_session)
    add(client, group, member_object_id=NEW_OID, email="attacker@example.com", member_name="Admin Person")
    assert accounts(db_session, "attacker@example.com") == [] and len(accounts(db_session, "nina.new@example.com")) == 1


def test_a_disabled_or_guest_directory_person_is_refused(client, db_session, directory):
    group = made_group(db_session)
    directory["off"] = raw_user("off", "Off Person", "off@example.com", enabled=False)
    directory["gst"] = raw_user("gst", "Guest Person", "guest@outside.com", kind="Guest")
    admin(client, db_session)
    assert add(client, group, member_object_id="off").status_code == 400
    assert add(client, group, member_object_id="gst").status_code == 400
    assert accounts(db_session, "off@example.com") == [] and accounts(db_session, "guest@outside.com") == []


def test_an_inactive_local_account_is_refused_by_the_picker_and_the_email_field(client, db_session, directory):
    group = made_group(db_session)
    db_session.add(User(email="idle@example.com", display_name="Idle", is_active=False, entra_object_id="idle-oid"))
    db_session.commit()
    directory["idle-oid"] = raw_user("idle-oid", "Idle", "idle@example.com")  # Entra still has them enabled
    admin(client, db_session)
    assert "inactive" in add(client, group, member_object_id="idle-oid").text
    assert "inactive" in add(client, group, email="idle@example.com").text
    assert members_of(db_session, group.id) == []


def test_a_break_glass_account_is_refused_by_the_picker_and_the_email_field(client, db_session, directory):
    group = made_group(db_session)
    db_session.add(User(email="glass@example.com", display_name="Glass", is_break_glass=True, entra_object_id="glass-oid"))
    db_session.commit()
    directory["glass-oid"] = raw_user("glass-oid", "Glass", "glass@example.com")
    admin(client, db_session)
    assert "break-glass" in add(client, group, member_object_id="glass-oid").text
    assert "break-glass" in add(client, group, email="glass@example.com").text
    assert members_of(db_session, group.id) == []


def test_a_duplicate_is_refused(client, db_session, directory):
    group = made_group(db_session)
    directory["o1"] = raw_user("o1", "Dee Dup", "dee@example.com")
    admin(client, db_session)
    assert add(client, group, member_object_id="o1").status_code == 303
    assert "already in this group" in add(client, group, member_object_id="o1").text


def test_a_linked_second_address_resolves_to_the_main_person(client, db_session, directory):
    group = made_group(db_session)
    main = User(email="main@example.com", display_name="Main Person", entra_object_id="main-oid")
    db_session.add(main)
    db_session.flush()
    db_session.add(LinkedIdentity(main_user_id=main.id, email="second@example.com", status="active", method="admin"))
    db_session.commit()
    directory["second-oid"] = raw_user("second-oid", "Main Person", "second@example.com")
    admin(client, db_session)
    assert add(client, group, member_object_id="second-oid").status_code == 303
    assert [u.id for u in members_of(db_session, group.id)] == [main.id]
    assert accounts(db_session, "second@example.com") == []  # no second account
    assert add(client, group, email="second@example.com").status_code == 400  # by the typed address: the same person, already in


def test_the_plain_email_field_still_works_without_javascript(client, db_session):
    """No picker script: the form posts only `email`, as before."""
    group = made_group(db_session)
    person(client, db_session, "boss@example.com", "Big Boss")
    admin(client, db_session)
    assert add(client, group, email="BOSS@example.com").status_code == 303
    assert [u.email for u in members_of(db_session, group.id)] == ["boss@example.com"]
    assert "no account yet" in add(client, group, email="ghost@example.com").text


def test_only_a_super_admin_adds_by_the_picker(client, db_session, directory):
    group = made_group(db_session)
    directory[NEW_OID] = raw_user(NEW_OID, "Nina New", "nina.new@example.com")
    agent(client, db_session)
    assert add(client, group, member_object_id=NEW_OID).status_code == 403
    assert accounts(db_session, "nina.new@example.com") == []


def test_with_graph_off_the_stand_in_directory_picks_an_existing_account(client, db_session):
    group = made_group(db_session)
    person(client, db_session, "boss@example.com", "Big Boss")
    boss = db_session.exec(select(User).where(User.email == "boss@example.com")).one()
    admin(client, db_session)
    assert add(client, group, member_object_id=f"{people_directory.LOCAL_PREFIX}{boss.id}").status_code == 303
    assert [u.id for u in members_of(db_session, group.id)] == [boss.id]


# ---- Link two accounts ----------------------------------------------------------------------------------------------------


def test_link_two_accounts_uses_two_independent_local_pickers(client, db_session):
    admin(client, db_session)
    page = client.get("/admin/users?tab=links").text
    assert page.count("data-pp-mode=\"local\"") == 2 and page.count("data-pp ") + page.count("data-pp>") >= 2
    assert 'id="pp-link-main-q" name="main_email"' in page and 'id="pp-link-other-q" name="other_email"' in page
    assert 'hx-target="#pp-link-main-results"' in page and 'hx-target="#pp-link-other-results"' in page
    assert page.count("people-picker.js") == 1


def test_link_two_accounts_preview_and_confirm_work_with_picked_people(client, db_session):
    admin(client, db_session)
    person(client, db_session, "main.person@example.com", "Main Person")
    person(client, db_session, "other.person@example.com", "Other Person")
    login_as(client, "admin@example.com")
    found = search(client, "local", "person").text
    assert "main.person@example.com" in found and "other.person@example.com" in found
    # A picked person puts their address in the field, so the preview is the one it always was.
    preview = client.get("/admin/links/preview", params={"main_email": "main.person@example.com", "other_email": "other.person@example.com"})
    assert preview.status_code == 200 and "Main Person" in preview.text and "Other Person" in preview.text
    main = db_session.exec(select(User).where(User.email == "main.person@example.com")).one()
    other = db_session.exec(select(User).where(User.email == "other.person@example.com")).one()
    assert client.post("/admin/links", data={"main_id": main.id, "secondary_id": other.id}, follow_redirects=False).status_code == 303
    db_session.expire_all()
    assert db_session.exec(select(LinkedIdentity).where(LinkedIdentity.main_user_id == main.id)).first() is not None


# ---- The component: two instances on one page -----------------------------------------------------------------------------


def test_each_picker_is_independent_by_its_own_ids_and_data_attributes(client, db_session):
    """Two pickers on one page share nothing: each has its own box, search field, results list and (when asked) hidden id, tied
    together by the box. The search targets its own results list by the id the page gave it."""
    admin(client, db_session)
    page = client.get("/admin/users?tab=links").text
    boxes = re.findall(r'<div class="people-picker" data-pp data-pp-mode="local">(.*?)</div>\s*</div>', page, re.S)
    assert len(boxes) == 2
    ids = [re.search(r'id="(pp-link-\w+)-q"', box).group(1) for box in boxes]
    assert ids[0] != ids[1]
    for box, picker_id in zip(boxes, ids):
        assert f'hx-target="#{picker_id}-results"' in box and f'id="{picker_id}-results"' in box
        assert box.count("data-pp-q") == 1 and box.count("data-pp-chosen") == 1 and box.count("data-pp-results") == 1


def test_the_script_has_no_fixed_ids_and_works_through_the_box(client):
    source = Path("app/static/people-picker.js").read_text(encoding="utf-8")
    assert "getElementById" not in source and "querySelector(\"#" not in source
    assert source.count("closest(\"[data-pp]\")") == 1 and "window.peoplePicker" in source  # delegated, defined once


def test_local_mode_leaves_out_an_account_already_merged_into_another(client, db_session):
    agent(client, db_session)
    main = User(email="kim.main@example.com", display_name="Kim Main")
    old = User(email="kim.old@example.com", display_name="Kim Old")
    db_session.add(main)
    db_session.add(old)
    db_session.flush()
    db_session.add(LinkedIdentity(main_user_id=main.id, secondary_user_id=old.id, email=old.email, status="active", method="admin"))
    db_session.commit()
    page = search(client, "local", "kim").text
    assert "kim.main@example.com" in page and "kim.old@example.com" not in page


def test_local_mode_uses_the_entra_object_id_when_the_account_has_one_so_resolve_accepts_it(client, db_session):
    agent(client, db_session)
    user = User(email="oidp@example.com", display_name="Oid Person", entra_object_id="oid-of-oidp")
    db_session.add(user)
    db_session.commit()
    assert 'data-oid="oid-of-oidp"' in search(client, "local", "oidp").text
    admin_user = db_session.exec(select(User).where(User.email == "agent@example.com")).one()
    assert people_directory.resolve(db_session, admin_user, "oid-of-oidp").mail == "oidp@example.com"


def test_a_typed_linked_address_is_named_as_typed_in_the_refusal(client, db_session):
    group = made_group(db_session)
    main = User(email="main2@example.com", display_name="Main Two")
    db_session.add(main)
    db_session.flush()
    db_session.add(LinkedIdentity(main_user_id=main.id, email="alias@example.com", status="active", method="admin"))
    db_session.commit()
    admin(client, db_session)
    assert add(client, group, email="alias@example.com").status_code == 303
    again = add(client, group, email="alias@example.com").text
    assert "alias@example.com is already in this group (as main2@example.com)" in again
