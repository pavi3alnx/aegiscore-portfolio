from __future__ import annotations

import os
from pathlib import Path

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
    isolated_ai_test_database: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("AI_MIGRATION_DATABASE_URL", isolated_ai_test_database)
    monkeypatch.setenv("AI_MIGRATION_EXPECTED_DATABASE", "aegiscore_ai_test")
    if os.environ.get("AI_MIGRATION_DATABASE_URL") != isolated_ai_test_database:
        pytest.fail("Alembic and integration test database URLs must be identical")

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
    _assert_ai_schema_and_revision(isolated_ai_test_database, public_tables_before)

    command.upgrade(config, "head")
    _assert_ai_schema_and_revision(isolated_ai_test_database, public_tables_before)


def _assert_ai_schema_and_revision(
    database_url: str, expected_public_tables: set[str]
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
        assert revision_row[0] == "20261226_0001"
