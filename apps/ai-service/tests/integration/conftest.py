"""Fixtures for database integration tests.

The identity query is deliberately the first SQL operation after connecting.
"""

from __future__ import annotations

import os
from collections.abc import Callable, Iterator
from dataclasses import dataclass, field
from secrets import token_urlsafe
from typing import Any

import psycopg
import pytest
from psycopg import sql
from psycopg.conninfo import make_conninfo

from app.db.identity import assert_ai_test_database

os.environ.setdefault("AI_PROVIDER", "stub")

MIGRATOR_ROLE = "aegiscore_ai_migrator_test"
RUNTIME_ROLE = "aegiscore_ai_runtime_test"


class RedactedDatabaseUrl(str):
    """Keep pytest fixture displays from printing an integration DSN."""

    def __repr__(self) -> str:
        return "<redacted database URL>"


@dataclass(frozen=True)
class TestDatabaseRoles:
    admin_url: str = field(repr=False)
    migration_role: str
    runtime_role: str
    migration_url: str = field(repr=False)
    runtime_url: str = field(repr=False)


@pytest.fixture(scope="session", autouse=True)
def isolated_ai_test_database() -> Iterator[str]:
    database_url = os.environ.get("AI_TEST_DATABASE_URL")
    if not database_url:
        pytest.fail("AI_TEST_DATABASE_URL is required for integration tests")

    # Use raw psycopg so no dialect discovery SQL can precede the guard.
    with psycopg.connect(database_url) as connection:
        assert_ai_test_database(connection)
    yield RedactedDatabaseUrl(database_url)


@pytest.fixture(scope="session")
def isolated_ai_test_roles(isolated_ai_test_database: str) -> TestDatabaseRoles:
    """Create separate ephemeral roles after the exact database guard passes."""

    migration_password = token_urlsafe(48)
    runtime_password = token_urlsafe(48)
    with psycopg.connect(isolated_ai_test_database) as connection:
        assert_ai_test_database(connection)
        with connection.cursor() as cursor:
            cursor.execute(
                sql.SQL("CREATE ROLE {} LOGIN PASSWORD {}").format(
                    sql.Identifier(MIGRATOR_ROLE),
                    sql.Literal(migration_password),
                )
            )
            cursor.execute(
                sql.SQL("CREATE ROLE {} LOGIN PASSWORD {}").format(
                    sql.Identifier(RUNTIME_ROLE),
                    sql.Literal(runtime_password),
                )
            )
            cursor.execute(
                sql.SQL(
                    "ALTER ROLE {} WITH NOINHERIT NOSUPERUSER NOCREATEDB "
                    "NOCREATEROLE NOREPLICATION"
                ).format(sql.Identifier(MIGRATOR_ROLE))
            )
            cursor.execute(
                sql.SQL(
                    "ALTER ROLE {} WITH NOINHERIT NOSUPERUSER NOCREATEDB "
                    "NOCREATEROLE NOREPLICATION"
                ).format(sql.Identifier(RUNTIME_ROLE))
            )
            cursor.execute(
                sql.SQL("ALTER ROLE {} SET search_path = pg_catalog, ai").format(
                    sql.Identifier(MIGRATOR_ROLE)
                )
            )
            cursor.execute(
                sql.SQL("ALTER ROLE {} SET search_path = pg_catalog, ai").format(
                    sql.Identifier(RUNTIME_ROLE)
                )
            )
            cursor.execute(
                sql.SQL("GRANT CONNECT ON DATABASE aegiscore_ai_test TO {}").format(
                    sql.Identifier(MIGRATOR_ROLE)
                )
            )
            cursor.execute(
                sql.SQL("GRANT CONNECT ON DATABASE aegiscore_ai_test TO {}").format(
                    sql.Identifier(RUNTIME_ROLE)
                )
            )
            cursor.execute(
                sql.SQL("CREATE SCHEMA ai AUTHORIZATION {}").format(
                    sql.Identifier(MIGRATOR_ROLE)
                )
            )
            cursor.execute(
                sql.SQL("GRANT USAGE, CREATE ON SCHEMA ai TO {}").format(
                    sql.Identifier(MIGRATOR_ROLE)
                )
            )
            cursor.execute(
                "CREATE TABLE public.ai_migration_scope_sentinel "
                "(id integer PRIMARY KEY, marker text NOT NULL)"
            )
            cursor.execute(
                "INSERT INTO public.ai_migration_scope_sentinel (id, marker) "
                "VALUES (1, 'preserve')"
            )
            cursor.execute(
                "SELECT has_database_privilege(%s, current_database(), 'CREATE')",
                (MIGRATOR_ROLE,),
            )
            if cursor.fetchone() != (False,):
                raise RuntimeError(
                    "AI migration test role unexpectedly has database CREATE"
                )
    return TestDatabaseRoles(
        admin_url=isolated_ai_test_database,
        migration_role=MIGRATOR_ROLE,
        runtime_role=RUNTIME_ROLE,
        migration_url=make_conninfo(
            isolated_ai_test_database,
            user=MIGRATOR_ROLE,
            password=migration_password,
        ),
        runtime_url=make_conninfo(
            isolated_ai_test_database,
            user=RUNTIME_ROLE,
            password=runtime_password,
        ),
    )


def _grant_ai_runtime_privileges(roles: TestDatabaseRoles) -> None:
    """Grant explicit runtime DML without public or Alembic-version access."""

    with psycopg.connect(roles.admin_url) as connection:
        assert_ai_test_database(connection)
        with connection.cursor() as cursor:
            cursor.execute(
                sql.SQL("GRANT USAGE ON SCHEMA ai TO {}").format(
                    sql.Identifier(RUNTIME_ROLE)
                )
            )
            tables: tuple[str, ...] = (
                "conversation",
                "message",
                "draft_version",
                "ai_run",
                "client_request_replay",
                "submission_attempt",
            )
            risk_tables = (
                "risk_analysis_run",
                "risk_finding",
                "risk_evidence",
            )
            cursor.execute("SELECT to_regclass('ai.risk_analysis_run')")
            risk_table_row = cursor.fetchone()
            has_risk_tables = (
                risk_table_row is not None and risk_table_row[0] is not None
            )
            if has_risk_tables:
                tables += risk_tables
            for table in tables:
                cursor.execute(
                    sql.SQL("GRANT SELECT, INSERT ON ai.{} TO {}").format(
                        sql.Identifier(table), sql.Identifier(RUNTIME_ROLE)
                    )
                )
            updates: dict[str, tuple[str, ...]] = {
                "conversation": (
                    "status",
                    "updated_at",
                    "idle_expires_at",
                    "row_version",
                ),
                "draft_version": ("status",),
                "ai_run": (
                    "status",
                    "fencing_token",
                    "lease_expires_at",
                    "started_at",
                    "completed_at",
                    "safe_failure_code",
                    "updated_at",
                ),
                "client_request_replay": ("status", "response", "expires_at"),
                "submission_attempt": ("status", "express_response", "updated_at"),
            }
            if has_risk_tables:
                updates["risk_analysis_run"] = (
                    "status",
                    "risk_level",
                    "score",
                    "evidence_status",
                    "safe_failure_code",
                    "completed_at",
                )
            for table, columns in updates.items():
                identifiers = sql.SQL(", ").join(
                    sql.Identifier(column) for column in columns
                )
                cursor.execute(
                    sql.SQL("GRANT UPDATE ({}) ON ai.{} TO {}").format(
                        identifiers,
                        sql.Identifier(table),
                        sql.Identifier(RUNTIME_ROLE),
                    )
                )


def connect_as_runtime(roles: TestDatabaseRoles) -> psycopg.Connection[Any]:
    """Connect to the guarded AI test DB and run identity SQL before returning."""

    connection = psycopg.connect(roles.runtime_url)
    try:
        assert_ai_test_database(connection)
        connection.commit()
    except Exception:
        connection.close()
        raise
    return connection


@pytest.fixture
def ai_runtime_connection(
    isolated_ai_test_roles: TestDatabaseRoles,
) -> Iterator[psycopg.Connection[Any]]:
    connection = connect_as_runtime(isolated_ai_test_roles)
    try:
        yield connection
    finally:
        connection.close()


@pytest.fixture
def runtime_privilege_granter(
    isolated_ai_test_roles: TestDatabaseRoles,
) -> Callable[[], None]:
    return lambda: _grant_ai_runtime_privileges(isolated_ai_test_roles)
