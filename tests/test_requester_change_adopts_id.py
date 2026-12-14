"""A pick in Change the end user fills in the account that was made from a typed address (#515): the object id (fetched again, never the
form's) and the directory's name. The real Graph is proved only on staging."""

from sqlmodel import select

from app.models import User
from tests.test_requester_change import desk, graph_directory, post, raw_user, reload, worked  # noqa: F401  (fixtures and helpers)


def typed_account(db_session, email="hrobinson@example.com", name="Hrobinson"):
    user = User(email=email, display_name=name)
    db_session.add(user)
    db_session.commit()
    db_session.refresh(user)
    return user


def fields(db_session, user):
    db_session.expire_all()
    stored = db_session.get(User, user.id)
    return stored.entra_object_id, stored.display_name


def pick(client, ticket, oid, **extra):
    return client.post(f"/tickets/{ticket.number}/requester", data={"new_requester_oid": oid, **extra})


def test_picking_the_directory_person_stores_the_object_id_and_name_on_the_account_made_from_a_typed_address(client, db_session, desk, graph_directory):
    graph_directory["oid-h"] = raw_user("oid-h", "Hannah Robinson", "hrobinson@example.com")
    account = typed_account(db_session)
    ticket = worked(db_session, desk)
    # the text field next to the id is ignored: the fetched person decides
    response = pick(client, ticket, "oid-h", new_requester="someone.else@example.com")
    assert response.status_code == 200, response.text
    assert fields(db_session, account) == ("oid-h", "Hannah Robinson")
    assert reload(db_session, ticket).requester_email == "hrobinson@example.com"


def test_a_typed_address_with_no_pick_stores_nothing(client, db_session, desk, graph_directory):
    graph_directory["oid-h"] = raw_user("oid-h", "Hannah Robinson", "hrobinson@example.com")
    account = typed_account(db_session)
    ticket = worked(db_session, desk)
    assert post(client, ticket, "hrobinson@example.com").status_code == 200
    assert fields(db_session, account) == (None, "Hrobinson")


def test_a_name_someone_chose_is_kept_and_an_account_with_another_id_is_left_alone(client, db_session, desk, graph_directory):
    graph_directory["oid-h"] = raw_user("oid-h", "Hannah Robinson", "hrobinson@example.com")
    named = typed_account(db_session, name="Hannah R (Family)")
    assert pick(client, worked(db_session, desk), "oid-h").status_code == 200
    assert fields(db_session, named) == ("oid-h", "Hannah R (Family)")
    graph_directory["oid-k"] = raw_user("oid-k", "Kim Other", "kim@example.com")
    bound = typed_account(db_session, "kim@example.com", "Kim")
    bound.entra_object_id = "oid-old"
    db_session.add(bound)
    db_session.commit()
    assert pick(client, worked(db_session, desk), "oid-k").status_code == 200
    assert fields(db_session, bound) == ("oid-old", "Kim")


def test_another_account_holding_the_object_id_is_not_touched_and_the_agent_is_told(client, db_session, desk, graph_directory):
    graph_directory["oid-h"] = raw_user("oid-h", "Hannah Robinson", "hrobinson@example.com")
    holder = typed_account(db_session, "hannah.robinson@example.com", "Hannah Robinson")
    holder.entra_object_id = "oid-h"
    db_session.add(holder)
    db_session.commit()
    account = typed_account(db_session)
    ticket = worked(db_session, desk)
    response = pick(client, ticket, "oid-h")
    assert response.status_code == 200 and "already holds that directory id" in response.text
    assert fields(db_session, account) == (None, "Hrobinson")
    assert reload(db_session, ticket).requester_email == "hrobinson@example.com"
    assert len(db_session.exec(select(User).where(User.entra_object_id == "oid-h")).all()) == 1
