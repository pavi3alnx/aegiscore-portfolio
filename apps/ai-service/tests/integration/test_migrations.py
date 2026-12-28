from __future__ import annotations

from pathlib import Path
from typing import Any

import psycopg
import pytest
from alembic.config import Config

from alembic import command
from app.db.identity import assert_ai_test_database

pytestmark = pytest.mark.integration


def test_database_url_fixture_redacts_credentials(
    isolated_ai_test_database: str,
) -> None:
    assert "postgresql://" not in repr(isolated_ai_test_database)


def _alembic_config() -> Config:
    project_dir = Path(__file__).parents[2]
    config = Config(str(project_dir / "alembic.ini"))
    config.set_main_option("script_location", str(project_dir / "alembic"))
    return config


def test_fresh_and_repeat_upgrade_stays_in_ai_schema(
    isolated_ai_test_database: str,
    isolated_ai_test_roles: Any,
    runtime_privilege_granter: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv(
        "AI_MIGRATION_DATABASE_URL", isolated_ai_test_roles.migration_url
    )
    monkeypatch.setenv("AI_MIGRATION_EXPECTED_DATABASE", "aegiscore_ai_test")
    with psycopg.connect(isolated_ai_test_roles.migration_url) as connection:
        assert_ai_test_database(connection)

    with psycopg.connect(isolated_ai_test_database) as connection:
        assert_ai_test_database(connection)
        ai_schema_row = connection.execute(
            "SELECT EXISTS (SELECT 1 FROM pg_catalog.pg_namespace WHERE nspname = 'ai')"
        ).fetchone()
        assert ai_schema_row is not None
        assert ai_schema_row[0]
        ai_tables_before = {
            row[0]
            for row in connection.execute(
                "SELECT tablename FROM pg_catalog.pg_tables WHERE schemaname = 'ai'"
            ).fetchall()
        }
        if ai_tables_before:
            pytest.fail(
                "Fresh migration test requires a pre-created but empty ai schema"
            )
        public_tables_before = {
            row[0]
            for row in connection.execute(
                "SELECT tablename FROM pg_catalog.pg_tables WHERE schemaname = 'public'"
            ).fetchall()
        }

    _assert_migration_role_is_schema_scoped(isolated_ai_test_roles)
    _assert_migration_cannot_mutate_outside_ai(isolated_ai_test_roles)

    config = _alembic_config()
    command.upgrade(config, "head")
    runtime_privilege_granter()
    _assert_ai_schema_and_revision(
        isolated_ai_test_database, public_tables_before, "20261227_0002"
    )
    _assert_runtime_role_is_restricted(isolated_ai_test_roles)

    command.upgrade(config, "head")
    runtime_privilege_granter()
    _assert_ai_schema_and_revision(
        isolated_ai_test_database, public_tables_before, "20261227_0002"
    )
    _assert_runtime_role_is_restricted(isolated_ai_test_roles)

    # Exercise the prior-revision-to-head upgrade on the same disposable database.
    command.downgrade(config, "20261226_0001")
    with psycopg.connect(isolated_ai_test_database) as connection:
        assert_ai_test_database(connection)
        revision_row = connection.execute(
            "SELECT version_num FROM ai.alembic_version"
        ).fetchone()
        assert revision_row == ("20261226_0001",)

    command.upgrade(config, "head")
    runtime_privilege_granter()
    _assert_ai_schema_and_revision(
        isolated_ai_test_database, public_tables_before, "20261227_0002"
    )
    _assert_runtime_role_is_restricted(isolated_ai_test_roles)


def _assert_ai_schema_and_revision(
    database_url: str, expected_public_tables: set[str], expected_revision: str
) -> None:
    with psycopg.connect(database_url) as connection:
        assert_ai_test_database(connection)
        ai_schema_row = connection.execute(
            "SELECT EXISTS (SELECT 1 FROM pg_catalog.pg_namespace WHERE nspname = 'ai')"
        ).fetchone()
        assert ai_schema_row is not None
        assert ai_schema_row[0]
        ai_version_row = connection.execute(
            "SELECT EXISTS (SELECT 1 FROM information_schema.tables "
            "WHERE table_schema = 'ai' AND table_name = 'alembic_version')"
        ).fetchone()
        assert ai_version_row is not None
        assert ai_version_row[0]
        public_tables_after = {
            row[0]
            for row in connection.execute(
                "SELECT tablename FROM pg_catalog.pg_tables WHERE schemaname = 'public'"
            ).fetchall()
        }
        assert public_tables_after == expected_public_tables
        revision_row = connection.execute(
            "SELECT version_num FROM ai.alembic_version"
        ).fetchone()
        assert revision_row is not None
        assert revision_row[0] == expected_revision
        ai_tables = {
            row[0]
            for row in connection.execute(
                "SELECT tablename FROM pg_catalog.pg_tables WHERE schemaname = 'ai'"
            ).fetchall()
        }
        assert {
            "conversation",
            "message",
            "draft_version",
            "ai_run",
            "client_request_replay",
            "submission_attempt",
            "alembic_version",
        }.issubset(ai_tables)


def _assert_runtime_role_is_restricted(roles: Any) -> None:
    assert roles.migration_role != roles.runtime_role
    with psycopg.connect(roles.runtime_url) as connection:
        assert_ai_test_database(connection)
        assert connection.info.user == roles.runtime_role
        checks = connection.execute(
            """
            SELECT has_database_privilege(%s, current_database(), 'CREATE'),
                has_schema_privilege(%s, 'public', 'CREATE'),
                has_schema_privilege(%s, 'ai', 'CREATE'),
                has_schema_privilege(%s, 'ai', 'USAGE'),
                has_table_privilege(%s, 'ai.alembic_version', 'SELECT'),
                has_table_privilege(%s, 'ai.conversation', 'SELECT'),
                has_table_privilege(%s, 'ai.conversation', 'DELETE'),
                has_table_privilege(%s, 'ai.conversation', 'TRUNCATE'),
                has_table_privilege(%s, 'public.ai_migration_scope_sentinel', 'SELECT')
            """,
            (roles.runtime_role,) * 9,
        ).fetchone()
        assert checks == (False, False, False, True, False, True, False, False, False)
        accessed_tables = {
            row[0]
            for row in connection.execute(
                """
                SELECT c.relname
                FROM pg_catalog.pg_class AS c
                JOIN pg_catalog.pg_namespace AS n ON n.oid = c.relnamespace
                WHERE n.nspname = 'ai' AND c.relkind = 'r' AND (
                    has_table_privilege(%s, c.oid, 'SELECT')
                    OR has_table_privilege(%s, c.oid, 'INSERT')
                    OR has_table_privilege(%s, c.oid, 'UPDATE')
                )
                """,
                (roles.runtime_role,) * 3,
            ).fetchall()
        }
        assert accessed_tables == {
            "conversation",
            "message",
            "draft_version",
            "ai_run",
            "client_request_replay",
            "submission_attempt",
        }
        allowed_update_columns = {
            "ai.conversation": {
                "status",
                "updated_at",
                "idle_expires_at",
                "row_version",
            },
            "ai.draft_version": {"status"},
            "ai.ai_run": {
                "status",
                "fencing_token",
                "lease_expires_at",
                "started_at",
                "completed_at",
                "safe_failure_code",
                "updated_at",
            },
            "ai.client_request_replay": {"status", "response", "expires_at"},
            "ai.submission_attempt": {"status", "express_response", "updated_at"},
        }
        columns_by_table = {
            "ai.conversation": {"owner_id", "status", "updated_at", "row_version"},
            "ai.draft_version": {"fields", "status"},
            "ai.ai_run": {"provider_version", "status", "fencing_token"},
            "ai.client_request_replay": {"request_fingerprint", "status"},
            "ai.submission_attempt": {"exact_payload", "status"},
        }
        for table, columns in columns_by_table.items():
            for column in columns:
                actual = connection.execute(
                    "SELECT has_column_privilege(%s, %s, %s, 'UPDATE')",
                    (roles.runtime_role, table, column),
                ).fetchone()
                assert actual == (column in allowed_update_columns[table],)
        role_options = connection.execute(
            """
            SELECT rolsuper, rolcreatedb, rolcreaterole, rolreplication, rolinherit
            FROM pg_catalog.pg_roles WHERE rolname = %s
            """,
            (roles.runtime_role,),
        ).fetchone()
        assert role_options == (False, False, False, False, False)
        assert connection.execute("SHOW search_path").fetchone() == ("pg_catalog, ai",)


def _assert_migration_role_is_schema_scoped(roles: Any) -> None:
    with psycopg.connect(roles.admin_url) as connection:
        assert_ai_test_database(connection)
        checks = connection.execute(
            """
            SELECT has_database_privilege(%s, current_database(), 'CREATE'),
                has_schema_privilege(%s, 'ai', 'CREATE'),
                has_schema_privilege(%s, 'public', 'CREATE'),
                has_table_privilege(%s, 'public.ai_migration_scope_sentinel', 'SELECT')
            """,
            (roles.migration_role,) * 4,
        ).fetchone()
        assert checks == (False, True, False, False)
        role_options = connection.execute(
            """
            SELECT rolsuper, rolcreatedb, rolcreaterole, rolreplication, rolinherit
            FROM pg_catalog.pg_roles WHERE rolname = %s
            """,
            (roles.migration_role,),
        ).fetchone()
        assert role_options == (False, False, False, False, False)


def _assert_migration_cannot_mutate_outside_ai(roles: Any) -> None:
    with psycopg.connect(roles.migration_url) as connection:
        assert_ai_test_database(connection)
        connection.commit()
        connection.autocommit = True
        with pytest.raises(psycopg.errors.InsufficientPrivilege):
            connection.execute("CREATE SCHEMA ai_forbidden_migration_scope")
        with pytest.raises(psycopg.errors.InsufficientPrivilege):
            connection.execute(
                "CREATE TABLE public.ai_forbidden_migration_table (id integer)"
            )
        with pytest.raises(psycopg.errors.InsufficientPrivilege):
            connection.execute(
                "ALTER TABLE public.ai_migration_scope_sentinel "
                "ADD COLUMN forbidden integer"
            )
    with psycopg.connect(roles.admin_url) as connection:
        assert_ai_test_database(connection)
        sentinel = connection.execute(
            "SELECT marker FROM public.ai_migration_scope_sentinel WHERE id = 1"
        ).fetchone()
        columns = connection.execute(
            """
            SELECT column_name FROM information_schema.columns
            WHERE table_schema = 'public'
                AND table_name = 'ai_migration_scope_sentinel'
            ORDER BY ordinal_position
            """
        ).fetchall()
        assert sentinel == ("preserve",)
        assert columns == [("id",), ("marker",)]
