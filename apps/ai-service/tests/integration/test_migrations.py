from __future__ import annotations

from pathlib import Path
from typing import Any

import psycopg
import pytest
from alembic.config import Config

from alembic import command
from app.db.identity import assert_ai_test_database

pytestmark = pytest.mark.integration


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
        if ai_schema_row[0]:
            pytest.fail(
                "Fresh migration test requires an empty, newly provisioned "
                "aegiscore_ai_test database"
            )
        public_tables_before = {
            row[0]
            for row in connection.execute(
                "SELECT tablename FROM pg_catalog.pg_tables WHERE schemaname = 'public'"
            ).fetchall()
        }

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
            SELECT has_schema_privilege(%s, 'public', 'CREATE'),
                has_schema_privilege(%s, 'ai', 'CREATE'),
                has_table_privilege(%s, 'ai.alembic_version', 'SELECT'),
                has_table_privilege(%s, 'ai.conversation', 'SELECT'),
                has_table_privilege(%s, 'ai.conversation', 'DELETE')
            """,
            (roles.runtime_role,) * 5,
        ).fetchone()
        assert checks == (False, False, False, True, False)
