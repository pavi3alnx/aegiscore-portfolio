"""Database identity guard shared by AI database-backed tests and Alembic."""

from __future__ import annotations

from typing import Any

from psycopg import Connection

AI_TEST_DATABASE_NAME = "aegiscore_ai_test"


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
