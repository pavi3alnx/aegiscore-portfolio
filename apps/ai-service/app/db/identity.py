"""Database identity guard shared by AI database-backed tests and Alembic."""

from __future__ import annotations

import os
from pathlib import Path
from typing import Any

from psycopg import Connection

AI_TEST_DATABASE_NAME = "aegiscore_ai_test"


def database_url_from_environment(name: str) -> str:
    """Read a database DSN directly or from a mounted secret file.

    The ``*_FILE`` form is preferred for Compose. Configuration errors never
    include the DSN or underlying OS error, which may contain a secret path.
    """
    value = os.environ.get(name, "").strip()
    file_path = os.environ.get(f"{name}_FILE", "").strip()
    if value and file_path:
        raise RuntimeError(f"{name} and {name}_FILE are mutually exclusive")
    if file_path:
        try:
            value = Path(file_path).read_text(encoding="utf-8").strip()
        except OSError:
            raise RuntimeError(
                f"Unable to read configured {name} secret file"
            ) from None
    if not value:
        raise RuntimeError(f"{name} is not configured")
    return value


def assert_ai_test_database_name(actual_database: str | None) -> None:
    if actual_database != AI_TEST_DATABASE_NAME:
        actual = actual_database or "unknown"
        raise RuntimeError(
            "Refusing database-backed AI tests: expected database "
            f"{AI_TEST_DATABASE_NAME}, connected to {actual}"
        )


def get_current_database(connection: Connection[Any]) -> str | None:
    """Make the identity query the first SQL statement on a raw connection."""
    with connection.cursor() as cursor:
        cursor.execute("SELECT current_database()")
        row = cursor.fetchone()
    if not row or not isinstance(row[0], str):
        return None
    return row[0]


def assert_ai_test_database(connection: Connection[Any]) -> None:
    assert_ai_test_database_name(get_current_database(connection))


def verify_migration_database(
    connection: Connection[Any], expected_database: str
) -> None:
    """Validate identity before any SQLAlchemy dialect or schema operation."""
    actual_database = get_current_database(connection)
    if actual_database != expected_database:
        raise RuntimeError(
            "Refusing AI migration: expected database "
            f"{expected_database}, connected to {actual_database or 'unknown'}"
        )
