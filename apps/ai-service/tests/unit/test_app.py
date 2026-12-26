"""Health, readiness, and route-surface tests."""

import httpx
import pytest

from app.main import create_app
from app.settings import Settings


@pytest.mark.asyncio
async def test_health_and_readiness_are_content_free() -> None:
    transport = httpx.ASGITransport(app=create_app(Settings(provider="stub")))
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        health = await client.get("/healthz")
        ready = await client.get("/readyz")

    assert health.status_code == 200
    assert health.json() == {"status": "ok"}
    assert ready.status_code == 200
    assert ready.json() == {"status": "ready", "provider": "stub"}
    assert health.headers["cache-control"] == "no-store"
    assert ready.headers["cache-control"] == "no-store"


@pytest.mark.asyncio
async def test_only_health_and_readiness_routes_are_exposed() -> None:
    app = create_app(Settings(provider="stub"))
    paths = {route.path for route in app.routes if hasattr(route, "path")}

    assert paths == {"/healthz", "/readyz"}

    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        assert (await client.get("/api/v1/users/me")).status_code == 404
        assert (await client.get("/docs")).status_code == 404
        assert (await client.get("/openapi.json")).status_code == 404


@pytest.mark.asyncio
async def test_unhandled_errors_return_sanitized_response() -> None:
    app = create_app(Settings(provider="stub"))

    @app.get("/_test/raise")
    async def raise_test_error() -> None:
        raise RuntimeError("synthetic-secret-value")

    transport = httpx.ASGITransport(app=app, raise_app_exceptions=False)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        response = await client.get("/_test/raise")

    assert response.status_code == 500
    assert "synthetic-secret-value" not in response.text
    assert response.json()["error"]["code"] == "INTERNAL_ERROR"
    assert response.headers["cache-control"] == "no-store"
