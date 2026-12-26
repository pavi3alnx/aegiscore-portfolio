from __future__ import annotations

from typing import Any, cast

import pytest
from psycopg import Connection

from app.db.identity import (
    AI_TEST_DATABASE_NAME,
    assert_ai_test_database_name,
    verify_migration_database,
)


def test_expected_database_name_is_accepted() -> None:
    assert_ai_test_database_name("aegiscore_ai_test")


@pytest.mark.parametrize("unexpected_name", ["aegiscore_app", "postgres", None])
def test_unexpected_database_name_is_rejected_before_fixture_work(
    unexpected_name: str | None,
) -> None:
    with pytest.raises(RuntimeError, match="expected database aegiscore_ai_test"):
        assert_ai_test_database_name(unexpected_name)


class _FakeCursor:
    def __init__(self, name: str) -> None:
        self.name = name
        self.statements: list[str] = []

    def __enter__(self) -> _FakeCursor:
        return self

    def __exit__(self, *args: object) -> None:
        pass

    def execute(self, query: str) -> None:
        self.statements.append(query)

    def fetchone(self) -> tuple[str]:
        return (self.name,)


class _FakeConnection:
    def __init__(self, name: str) -> None:
        self.cursor_instance = _FakeCursor(name)

    def cursor(self) -> _FakeCursor:
        return self.cursor_instance


def test_migration_identity_query_is_first_operation() -> None:
    connection = _FakeConnection(AI_TEST_DATABASE_NAME)

    verify_migration_database(cast(Connection[Any], connection), AI_TEST_DATABASE_NAME)

    assert connection.cursor_instance.statements == ["SELECT current_database()"]


def test_wrong_migration_database_is_rejected_before_any_other_operation() -> None:
    connection = _FakeConnection("aegiscore_app")

    with pytest.raises(RuntimeError, match="Refusing AI migration"):
        verify_migration_database(
            cast(Connection[Any], connection), AI_TEST_DATABASE_NAME
        )

    assert connection.cursor_instance.statements == ["SELECT current_database()"]
