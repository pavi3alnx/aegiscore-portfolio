from __future__ import annotations

import os
from types import SimpleNamespace
from typing import Any, cast
from uuid import UUID

import httpx
import pytest
from fastapi import FastAPI

os.environ.setdefault("AI_PROVIDER", "stub")

from app.settings import Settings


class _Resolver:
    def __init__(self, roles: list[str]) -> None:
        self._roles = roles

    async def resolve_session(self, **_kwargs: str) -> SimpleNamespace:
        return SimpleNamespace(
            user_id=UUID("00000000-0000-4000-8000-000000000123"),
            active=True,
            roles=self._roles,
        )


class _Connection:
    autocommit = False

    def close(self) -> None:
        pass


def _app(*, enabled: bool, roles: list[str] | None = None) -> FastAPI:
    from app.main import create_app

    return create_app(
        Settings(provider="stub", policy_admin_enabled=enabled),
        resolver=_Resolver(roles or ["REQUESTER"]),
        connection_factory=cast(Any, _Connection),
    )


def _session_headers() -> dict[str, str]:
    return {
        "Cookie": "__Host-aegiscore=eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiJ0ZXN0In0.dGVzdA",
        "Origin": "https://portfolio.example",
        "X-CSRF-Token": "c" * 43,
    }


@pytest.mark.asyncio
async def test_policy_admin_api_requires_current_admin_role() -> None:
    app = _app(enabled=True)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        response = await client.get("/ai/v1/admin/policies", headers=_session_headers())

    assert response.status_code == 403
    assert response.json()["error"]["code"] == "FORBIDDEN"
    assert response.headers["cache-control"] == "no-store"


@pytest.mark.asyncio
async def test_disabled_policy_admin_api_fails_closed() -> None:
    app = _app(enabled=False, roles=["ADMIN"])
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        response = await client.get("/ai/v1/admin/policies", headers=_session_headers())

    assert response.status_code == 404
    assert response.json()["error"]["code"] == "NOT_FOUND"
