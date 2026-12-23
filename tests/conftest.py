import os

import psycopg2
from sqlalchemy.engine import make_url

# Tests run against Postgres, the database production uses. Locally that is the
# compose db (`docker compose up -d db`), published on 127.0.0.1.
TEST_DATABASE_URL = os.environ.get(
    "TEST_DATABASE_URL", "postgresql+psycopg2://ticketing:ticketing@127.0.0.1:5432/ticketing_test"
)


def per_worker(url: str) -> str:
    """Under pytest-xdist (`pytest -n auto`) each worker gets its own database, so the workers never
    wipe each other's tables: ticketing_test becomes ticketing_gw0_test, ticketing_gw1_test and so on.
    A plain `pytest` run (no workers) uses the URL as given."""
    worker = os.environ.get("PYTEST_XDIST_WORKER")
    if not worker:
        return url
    parsed = make_url(url)
    base = parsed.database.removesuffix("_test")
    return parsed.set(database=f"{base}_{worker}_test").render_as_string(hide_password=False)


TEST_DATABASE_URL = per_worker(TEST_DATABASE_URL)


# Databases this process created (never one that already existed); dropped when the session ends.
CREATED_DATABASES: list[str] = []


def drop_created_databases(url: str, names: list[str]) -> list[str]:
    """Drops the databases in `names`, which this process created. Each name must end in _test, so
    the dev database can never be dropped here. A failure is reported, never raised: clean-up must
    not turn a green run red. Returns the names dropped."""
    dropped = []
    parsed = make_url(url)
    try:
        connection = psycopg2.connect(
            host=parsed.host, port=parsed.port, user=parsed.username, password=parsed.password, dbname="postgres"
        )
    except psycopg2.Error as error:
        print(f"Could not drop test databases {names}: cannot connect: {error}")
        return dropped
    connection.autocommit = True
    try:
        with connection.cursor() as cursor:
            for name in names:
                if not name.endswith("_test"):
                    continue
                try:
                    cursor.execute(f'DROP DATABASE IF EXISTS "{name}" WITH (FORCE)')  # ours: close any stray connection
                    dropped.append(name)
                except psycopg2.Error as error:
                    print(f"Could not drop test database {name}: {error}")
    finally:
        connection.close()
    return dropped


def ensure_test_database(url: str) -> None:
    """Creates the test database if it is missing (and remembers it, so the session drops it at the
    end). Refuses any database whose name does not end in _test, because the tests drop every
    table in it."""
    parsed = make_url(url)
    if parsed.get_backend_name() != "postgresql":
        raise RuntimeError("Tests need PostgreSQL; set TEST_DATABASE_URL to a postgresql+psycopg2 URL")
    if not parsed.database or not parsed.database.endswith("_test"):
        raise RuntimeError(f"Refusing to run tests against '{parsed.database}': the name must end in _test")

    try:
        connection = psycopg2.connect(
            host=parsed.host, port=parsed.port, user=parsed.username, password=parsed.password, dbname="postgres"
        )
    except psycopg2.OperationalError as error:
        raise RuntimeError(
            "Cannot reach the test Postgres. Start it with `docker compose up -d db` "
            f"(or set TEST_DATABASE_URL). Original error: {error}"
        ) from error
    connection.autocommit = True
    with connection.cursor() as cursor:
        cursor.execute("SELECT 1 FROM pg_database WHERE datname = %s", (parsed.database,))
        if cursor.fetchone() is None:
            cursor.execute(f'CREATE DATABASE "{parsed.database}"')
            CREATED_DATABASES.append(parsed.database)
    connection.close()


ensure_test_database(TEST_DATABASE_URL)

os.environ["ENV"] = "dev"
os.environ["DATABASE_URL"] = TEST_DATABASE_URL
os.environ["SUPER_ADMIN_EMAILS"] = "admin@example.com"
os.environ["SESSION_SECRET_KEY"] = "test-secret"
os.environ["BCRYPT_ROUNDS"] = "4"  # the cheapest cost; production keeps 12 (unsafe_setting_errors enforces it)
os.environ["SSO_TENANT_ID"] = ""
os.environ["SSO_CLIENT_ID"] = ""
os.environ["SSO_CLIENT_SECRET"] = ""

import pytest
from fastapi.testclient import TestClient
from sqlmodel import Session, SQLModel, select

from app.database import engine
from app.main import app
from datetime import datetime, timezone

from app.models import Category, MembershipLevel, Team, TeamMembership, TicketStatus, User, UserRole


@pytest.fixture(scope="session", autouse=True)
def schema():
    """Builds the tables once per run (dropping first clears whatever an interrupted run left)."""
    SQLModel.metadata.drop_all(engine)
    SQLModel.metadata.create_all(engine)
    yield
    SQLModel.metadata.drop_all(engine)


def pytest_sessionfinish(session, exitstatus):
    """Drops the databases this process created, so runs do not pile up `*_test` databases on the
    server (hundreds slow every checkpoint). Each xdist worker drops its own, the controller any
    shared one. Set KEEP_TEST_DB=1 to keep them (to look at a failed run). A database that existed
    before the run, such as CI's own, is never dropped."""
    if os.environ.get("KEEP_TEST_DB") == "1" or not CREATED_DATABASES:
        return
    engine.dispose()
    drop_created_databases(TEST_DATABASE_URL, list(CREATED_DATABASES))
    CREATED_DATABASES.clear()


# Every table in one statement: emptying them is far cheaper than dropping and recreating the
# schema for each test. RESTART IDENTITY puts the ids back to 1, as a fresh table would.
_ALL_TABLES = ", ".join(f'"{table.name}"' for table in SQLModel.metadata.sorted_tables)


@pytest.fixture(autouse=True)
def fresh_database(schema):
    """Each test starts with empty tables. The schema itself is shared by the whole run, so a test
    must never change it (no DDL against the test database); use a scratch database for that, as
    the migration tests do."""
    with engine.begin() as connection:
        connection.exec_driver_sql(f"TRUNCATE {_ALL_TABLES} RESTART IDENTITY CASCADE")
    yield


@pytest.fixture(autouse=True)
def fresh_rate_limits():
    """The public routes' counters are in memory and the test client is always the same caller."""
    from app import rate_limit

    rate_limit.APPROVALS.reset()
    rate_limit.ACTION_LINKS.reset()
    rate_limit.WEBHOOK.reset()
    rate_limit.BREAK_GLASS.reset()
    rate_limit.EMERGENCY.reset()
    rate_limit.TEAMS_BOT.reset()
    rate_limit.PEOPLE_SEARCH.reset()
    yield


@pytest.fixture(autouse=True)
def no_layout_for_htmx(monkeypatch):
    """Generic guard: an htmx form swaps the response into <main>, so a page rendered for an htmx
    request must never carry the layout (header, nav, scripts). Fails any test that triggers it."""
    from starlette.templating import Jinja2Templates

    real = Jinja2Templates.TemplateResponse

    def checked(self, request, name, *args, **kwargs):
        response = real(self, request, name, *args, **kwargs)
        boosted = request.headers.get("HX-Boosted") == "true" or "HX-History-Restore-Request" in request.headers  # a boosted request swaps the whole body: it needs the full page
        if request.headers.get("HX-Request") == "true" and not boosted and (b"<html" in response.body or b"<nav>" in response.body):
            raise AssertionError(f"{name} rendered the full page layout for an htmx request")
        return response

    monkeypatch.setattr(Jinja2Templates, "TemplateResponse", checked)


@pytest.fixture
def db_session():
    with Session(engine) as session:
        yield session


@pytest.fixture
def client():
    with TestClient(app) as test_client:
        yield test_client


def freeze_now(monkeypatch, moment: datetime, *modules) -> None:
    """Pins `datetime.now()` to `moment` (aware) in each of these app modules, for the rest of the test. Only the
    modules named are affected (each imports `datetime` from the module of that name)."""

    class AnyDatetime(type(datetime)):
        def __instancecheck__(cls, value):  # a real datetime (one read from the database) still counts
            return isinstance(value, datetime)

    class Frozen(datetime, metaclass=AnyDatetime):
        @classmethod
        def now(cls, tz=None):
            return moment.astimezone(tz) if tz else moment.astimezone(timezone.utc).replace(tzinfo=None)

    for module in modules:
        monkeypatch.setattr(module, "datetime", Frozen)


def login_as(client: TestClient, email: str, display_name: str = "Test User") -> int:
    """Signs in via dev-login (JIT-provisions the user) and returns their id."""
    response = client.post(
        "/auth/dev-login",
        data={"email": email, "display_name": display_name},
        follow_redirects=False,
    )
    assert response.status_code == 303
    with Session(engine) as session:
        user = session.exec(select(User).where(User.email == email.lower())).first()
    return user.id


def set_role(
    db_session: Session,
    user_id: int,
    role: UserRole,
    team_id: int | None = None,
    level: MembershipLevel = MembershipLevel.MEMBER,
) -> None:
    """Sets a user's role and, if a team is given, their membership of it."""
    user = db_session.get(User, user_id)
    user.role = role
    db_session.add(user)
    if team_id is not None:
        add_membership(db_session, user_id, team_id, level, commit=False)
    db_session.commit()


def add_membership(
    db_session: Session,
    user_id: int,
    team_id: int,
    level: MembershipLevel = MembershipLevel.MEMBER,
    commit: bool = True,
) -> None:
    db_session.add(TeamMembership(user_id=user_id, team_id=team_id, level=level))
    if commit:
        db_session.commit()


def create_team(db_session: Session, name: str) -> Team:
    team = Team(name=name)
    db_session.add(team)
    db_session.commit()
    db_session.refresh(team)
    return team

def create_category(db_session: Session, team: Team | None, name: str = "Hardware", parent: Category | None = None) -> Category:
    """A main category owned by the team, or a sub-category of `parent`."""
    category = Category(name=name, team_id=None if parent else (team.id if team else None), parent_id=parent.id if parent else None)
    db_session.add(category)
    db_session.commit()
    db_session.refresh(category)
    return category


def escalatable(db_session: Session, ticket, target: Team | None = None, name: str = "Hardware") -> Team:
    """Gives a ticket a category that escalates to `target` (a new team if none is given),
    so the Escalate button has somewhere to send it. Also triages it (escalating needs
    that) if it is still New. Returns the target team."""
    if target is None:
        target = create_team(db_session, f"Escalation target {ticket.id}")
    category = Category(name=f"{name} {ticket.id}", team_id=ticket.team_id, escalation_team_id=target.id)
    db_session.add(category)
    db_session.flush()
    ticket.category_id = category.id
    if ticket.triaged_at is None:
        ticket.triaged_at = datetime.now(timezone.utc)
        ticket.status = TicketStatus.OPEN
    db_session.add(ticket)
    db_session.commit()
    return target


@pytest.fixture
def no_hold_while_active(db_session):
    """Switches off the hold on a Teams copy while the person is active in the app (8F, `teams_hold_while_active_minutes`).
    A test that signs an agent in through the client has a live session, which would otherwise hold every copy it makes due;
    the tests of the hold itself (tests/test_teams_hold.py) leave it on."""
    from app.settings_store import TEAMS_HOLD_WHILE_ACTIVE_MINUTES, set_setting

    set_setting(db_session, TEAMS_HOLD_WHILE_ACTIVE_MINUTES, "0")
    db_session.commit()
