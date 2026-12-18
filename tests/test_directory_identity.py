"""#547: the public app holds no Graph secret, so directory reads (people_directory: get_user, search_users) can use the app's
managed identity (GRAPH_DIRECTORY_IDENTITY=managedIdentity), and only those. Outside development the local stand-in directory
never answers in Graph's place. The credential and the HTTP calls are mocked: the real token and the User.Read.All grant are
proved on staging."""

import httpx
import pytest

from app import graph_client as graph_module
from app import people_directory
from app.config import settings
from app.models import User, UserRole

OID = "11111111-0000-0000-0000-00000000000a"


@pytest.fixture
def identity_mode(monkeypatch):
    for name, value in (("graph_tenant_id", ""), ("graph_client_id", ""), ("graph_client_secret", ""),
                        ("graph_directory_identity", "managedIdentity"), ("azure_client_id", "public-identity-client-id")):
        monkeypatch.setattr(settings, name, value)
    tokens = []

    def fake_token():
        tokens.append(1)
        return "mi-token", 9e12

    monkeypatch.setattr(graph_module, "managed_identity_token", fake_token)
    monkeypatch.setattr(graph_module.graph_client, "_identity_token", None)
    monkeypatch.setattr(graph_module.graph_client, "_identity_expires_at", 0.0)
    return tokens


def graph_answers(monkeypatch, status=200, body=None):
    seen = []

    def get(url, **kwargs):
        seen.append((url, kwargs))
        return httpx.Response(status, json=body if body is not None else {}, request=httpx.Request("GET", url))

    monkeypatch.setattr(httpx, "get", get)
    return seen


def person_body(**fields):
    return {"id": OID, "displayName": "New Person", "mail": "new.person@example.com", "accountEnabled": True, "userType": "Member"} | fields


@pytest.fixture
def agent(db_session):
    user = User(email="agent@example.com", display_name="Agent", role=UserRole.AGENT)
    db_session.add(user)
    db_session.commit()
    return user


def test_resolve_asks_graph_with_the_managed_identity_token_and_no_secret(db_session, agent, identity_mode, monkeypatch):
    seen = graph_answers(monkeypatch, body=person_body())
    person = people_directory.resolve(db_session, agent, OID, exclude_self=False, use_blocklist=False)
    assert person.mail == "new.person@example.com"
    assert seen[0][1]["headers"]["Authorization"] == "Bearer mi-token"
    graph_answers(monkeypatch, body=person_body())
    people_directory.resolve(db_session, agent, OID, exclude_self=False, use_blocklist=False)
    assert len(identity_mode) == 1  # cached until shortly before expiry


def test_search_uses_the_managed_identity_too(db_session, agent, identity_mode, monkeypatch):
    seen = graph_answers(monkeypatch, body={"value": [person_body()]})
    found = people_directory.search(db_session, agent, "new per", use_blocklist=False)
    assert [p.mail for p in found] == ["new.person@example.com"]
    assert seen[0][1]["headers"]["Authorization"] == "Bearer mi-token"


def test_an_expired_identity_token_is_fetched_again(db_session, agent, identity_mode, monkeypatch):
    graph_answers(monkeypatch, body=person_body())
    people_directory.resolve(db_session, agent, OID, exclude_self=False, use_blocklist=False)
    monkeypatch.setattr(graph_module.graph_client, "_identity_expires_at", 0.0)
    people_directory.resolve(db_session, agent, OID, exclude_self=False, use_blocklist=False)
    assert len(identity_mode) == 2


def test_the_secret_is_used_when_there_is_one(db_session, agent, identity_mode, monkeypatch):
    for name, value in (("graph_tenant_id", "t"), ("graph_client_id", "c"), ("graph_client_secret", "s")):
        monkeypatch.setattr(settings, name, value)
    monkeypatch.setattr(graph_module.graph_client, "_authorized", lambda: {"Authorization": "Bearer secret-token"})
    seen = graph_answers(monkeypatch, body=person_body())
    people_directory.resolve(db_session, agent, OID, exclude_self=False, use_blocklist=False)
    assert seen[0][1]["headers"]["Authorization"] == "Bearer secret-token"
    assert identity_mode == []


@pytest.mark.parametrize("status", [403, 500])
def test_a_graph_refusal_is_directory_unavailable(db_session, agent, identity_mode, monkeypatch, caplog, status):
    graph_answers(monkeypatch, status=status, body={"error": "no"})
    with pytest.raises(people_directory.DirectoryUnavailable):
        people_directory.resolve(db_session, agent, OID, exclude_self=False, use_blocklist=False)
    assert ("User.Read.All" in caplog.text) == (status == 403)


def test_outside_development_without_either_the_directory_is_unavailable_never_the_stand_in(db_session, agent, monkeypatch):
    for name, value in (("graph_client_secret", ""), ("graph_directory_identity", ""), ("env", "production")):
        monkeypatch.setattr(settings, name, value)
    local = User(email="ann@example.com", display_name="Ann", role=UserRole.END_USER, entra_object_id=OID)
    db_session.add(local)
    db_session.commit()
    with pytest.raises(people_directory.DirectoryUnavailable):
        people_directory.resolve(db_session, agent, OID, exclude_self=False, use_blocklist=False)
    with pytest.raises(people_directory.DirectoryUnavailable):
        people_directory.search(db_session, agent, "ann")
    with pytest.raises(people_directory.DirectoryUnavailable):
        people_directory.people_named(db_session, "Ann")


def test_in_development_the_stand_in_still_answers(db_session, agent, monkeypatch):
    monkeypatch.setattr(settings, "graph_client_secret", "")
    monkeypatch.setattr(settings, "graph_directory_identity", "")
    assert settings.is_dev
    local = User(email="ann@example.com", display_name="Ann", role=UserRole.END_USER, entra_object_id=OID)
    db_session.add(local)
    db_session.commit()
    assert people_directory.resolve(db_session, agent, OID, exclude_self=False, use_blocklist=False).mail == "ann@example.com"


def test_the_identity_mode_does_not_switch_on_graph_or_other_graph_calls(identity_mode, monkeypatch):
    assert not settings.graph_configured
    asked = []
    monkeypatch.setattr(httpx, "post", lambda *a, **k: asked.append(a) or (_ for _ in ()).throw(RuntimeError("token endpoint")))
    with pytest.raises(RuntimeError, match="token endpoint"):  # mail goes the secret's way, never the identity's
        graph_module.graph_client.send_mail("to@example.com", "s", "b")
    assert identity_mode == []
    with pytest.raises(RuntimeError, match="token endpoint"):
        graph_module.graph_client.presences(["x"])
    assert identity_mode == []


def test_a_bad_mode_or_a_missing_client_id_is_a_start_up_error(monkeypatch):
    from app.config import Settings, unsafe_setting_errors

    base = dict(env="production", app_role="public")
    assert any("GRAPH_DIRECTORY_IDENTITY must be" in e for e in unsafe_setting_errors(Settings(**base, graph_directory_identity="clientSecret")))
    assert any("needs AZURE_CLIENT_ID" in e for e in unsafe_setting_errors(Settings(**base, graph_directory_identity="managedIdentity")))
    assert not any("GRAPH_DIRECTORY" in e for e in unsafe_setting_errors(Settings(**base, graph_directory_identity="managedIdentity", azure_client_id="x")))


def test_a_403_drops_the_cached_token_and_asks_once_more_with_a_fresh_one(db_session, agent, identity_mode, monkeypatch):
    """A token fetched before the User.Read.All grant has no roles: after the grant the next read must not reuse it."""
    answers = [httpx.Response(403, json={}), httpx.Response(200, json=person_body())]
    seen = []

    def get(url, **kwargs):
        seen.append(kwargs["headers"]["Authorization"])
        response = answers.pop(0)
        response.request = httpx.Request("GET", url)
        return response

    monkeypatch.setattr(httpx, "get", get)
    people_directory.resolve(db_session, agent, OID, exclude_self=False, use_blocklist=False)
    assert len(seen) == 2 and len(identity_mode) == 2


def test_a_failing_identity_token_is_directory_unavailable(db_session, agent, identity_mode, monkeypatch):
    def broken():
        raise RuntimeError("identity endpoint unreachable")

    monkeypatch.setattr(graph_module, "managed_identity_token", broken)
    with pytest.raises(people_directory.DirectoryUnavailable):
        people_directory.resolve(db_session, agent, OID, exclude_self=False, use_blocklist=False)
