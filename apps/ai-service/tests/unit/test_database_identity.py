from __future__ import annotations

from pathlib import Path
from typing import Any, cast

import pytest
from psycopg import Connection

from app.db.identity import (
    AI_TEST_DATABASE_NAME,
    assert_ai_test_database_name,
    database_url_from_environment,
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


def test_database_url_can_be_read_from_secret_file(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def read_secret_file(path: Path, *, encoding: str) -> str:
        assert str(path) == "mounted-secret"
        assert encoding == "utf-8"
        return "postgresql://runtime:private@db/aegiscore_app\n"

    monkeypatch.setattr(Path, "read_text", read_secret_file)
    monkeypatch.delenv("AI_DATABASE_URL", raising=False)
    monkeypatch.setenv("AI_DATABASE_URL_FILE", "mounted-secret")

    assert database_url_from_environment("AI_DATABASE_URL") == (
        "postgresql://runtime:private@db/aegiscore_app"
    )


def test_database_url_refuses_ambiguous_direct_and_file_configuration(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("AI_DATABASE_URL", "postgresql://other:private@db/aegiscore_app")
    monkeypatch.setenv("AI_DATABASE_URL_FILE", "mounted-secret")

    with pytest.raises(RuntimeError, match="mutually exclusive") as error:
        database_url_from_environment("AI_DATABASE_URL")
    assert "private" not in str(error.value)


def test_database_url_file_read_failure_does_not_expose_path_or_value(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def fail_read_secret_file(path: Path, *, encoding: str) -> str:
        raise FileNotFoundError(str(path))

    monkeypatch.setattr(Path, "read_text", fail_read_secret_file)
    monkeypatch.delenv("AI_DATABASE_URL", raising=False)
    monkeypatch.setenv("AI_DATABASE_URL_FILE", "missing-private-dsn-path")

    with pytest.raises(
        RuntimeError, match="Unable to read configured AI_DATABASE_URL"
    ) as error:
        database_url_from_environment("AI_DATABASE_URL")
    assert "missing-private-dsn-path" not in str(error.value)
