"""The database the migrations build is the database the models describe.

The tests build their tables from the models (`create_all`), and `alembic check` in CI compares columns and plain indexes, but
it does not compare CHECK constraints and is unreliable on expression and GIN indexes. So a constraint or index added to a
model without a migration (or the other way round) would pass every test and then differ on staging. This builds a scratch
database with `alembic upgrade head` and compares its index and CHECK constraint definitions with the test database's."""

import os
import subprocess
import sys
from pathlib import Path

import psycopg2
import pytest
from sqlalchemy.engine import make_url

from tests.conftest import TEST_DATABASE_URL

REPO_ROOT = Path(__file__).resolve().parent.parent
INDEXES = "SELECT indexname, indexdef FROM pg_indexes WHERE schemaname = 'public' AND indexname <> 'alembic_version_pkc'"
CHECKS = (
    "SELECT conname, conrelid::regclass::text || ': ' || pg_get_constraintdef(oid) FROM pg_constraint "
    "WHERE contype = 'c' AND connamespace = 'public'::regnamespace"
)


def _connect(url: str, dbname: str):
    parsed = make_url(url)
    connection = psycopg2.connect(host=parsed.host, port=parsed.port, user=parsed.username, password=parsed.password, dbname=dbname)
    connection.autocommit = True
    return connection


def _catalogue(connection, query: str) -> dict[str, str]:
    with connection.cursor() as cursor:
        cursor.execute(query)
        return dict(cursor.fetchall())


@pytest.fixture(scope="module")
def migrated():
    """A scratch database (the test database's name plus _head) built by every migration."""
    parsed = make_url(TEST_DATABASE_URL)
    name = f"{parsed.database}_head"
    admin = _connect(TEST_DATABASE_URL, "postgres")
    with admin.cursor() as cursor:
        cursor.execute(f'DROP DATABASE IF EXISTS "{name}"')
        cursor.execute(f'CREATE DATABASE "{name}"')
    url = parsed.set(database=name).render_as_string(hide_password=False)
    result = subprocess.run(
        [sys.executable, "-m", "alembic", "upgrade", "head"],
        cwd=REPO_ROOT, env={**os.environ, "DATABASE_URL": url, "ENV": "dev"}, capture_output=True, text=True, timeout=600,
    )
    assert result.returncode == 0, result.stderr
    connection = _connect(TEST_DATABASE_URL, name)
    yield connection
    connection.close()
    with admin.cursor() as cursor:
        cursor.execute(f'DROP DATABASE IF EXISTS "{name}" WITH (FORCE)')
    admin.close()


@pytest.fixture(scope="module")
def from_models():
    """The test database, which the session fixture built from the models."""
    connection = _connect(TEST_DATABASE_URL, make_url(TEST_DATABASE_URL).database)
    yield connection
    connection.close()


@pytest.mark.parametrize("what, query", [("indexes", INDEXES), ("CHECK constraints", CHECKS)])
def test_the_migrations_build_the_same_indexes_and_constraints_as_the_models(migrated, from_models, what, query):
    by_migrations, by_models = _catalogue(migrated, query), _catalogue(from_models, query)
    only_migrations = {k: v for k, v in by_migrations.items() if by_models.get(k) != v}
    only_models = {k: v for k, v in by_models.items() if by_migrations.get(k) != v}
    assert only_migrations == only_models == {}, f"{what} differ between the migrations and the models"
