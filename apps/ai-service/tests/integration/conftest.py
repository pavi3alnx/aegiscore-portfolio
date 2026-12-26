"""Fixtures for database integration tests.

The identity query is deliberately the first SQL operation after connecting.
"""

from __future__ import annotations

import os
from collections.abc import Iterator

import psycopg
import pytest

from app.db.identity import assert_ai_test_database


@pytest.fixture(scope="session", autouse=True)
def isolated_ai_test_database() -> Iterator[str]:
    database_url = os.environ.get("AI_TEST_DATABASE_URL")
    if not database_url:
        pytest.fail("AI_TEST_DATABASE_URL is required for integration tests")

    # Use raw psycopg so no dialect discovery SQL can precede the guard.
    with psycopg.connect(database_url) as connection:
        assert_ai_test_database(connection)
    yield database_url
