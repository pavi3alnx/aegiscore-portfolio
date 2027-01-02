"""Health, readiness, and route-surface tests."""

import os

import httpx
import pytest
from fastapi import FastAPI

from app.settings import Settings


def _create_test_app() -> FastAPI:
    os.environ.setdefault("AI_PROVIDER", "stub")
    from app.main import create_app

    return create_app(Settings(provider="stub"))


@pytest.mark.asyncio
async def test_health_and_readiness_are_content_free() -> None:
    transport = httpx.ASGITransport(app=_create_test_app())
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
async def test_health_routes_and_authenticated_ai_routes_are_exposed() -> None:
    app = _create_test_app()
    paths = set(app.openapi()["paths"])

    assert {
        "/healthz",
        "/readyz",
        "/ai/v1/conversations",
        "/ai/v1/conversations/{conversation_id}",
        "/ai/v1/conversations/{conversation_id}/draft",
        "/ai/v1/conversations/{conversation_id}/messages",
        "/ai/v1/conversations/{conversation_id}/confirm",
        "/ai/v1/conversations/{conversation_id}/cancel",
        "/ai/v1/conversations/{conversation_id}/runs/{run_id}",
        "/ai/v1/admin/policies",
        "/ai/v1/admin/policies/{document_id}",
        "/ai/v1/admin/policy-versions/{version_id}/processing",
        "/ai/v1/admin/policy-versions/{version_id}/process",
        "/ai/v1/admin/policy-versions/{version_id}/extracted",
        "/ai/v1/admin/policy-versions/{version_id}/chunks",
        "/ai/v1/admin/policy-versions/{version_id}/categories",
        "/ai/v1/admin/policy-versions/{version_id}/review",
        "/ai/v1/admin/policy-versions/{version_id}/publish",
        "/ai/v1/admin/policy-versions/{version_id}/withdraw",
        "/ai/v1/admin/policies/{document_id}/archive",
        "/ai/v1/admin/policies/{document_id}/deletion-requests",
        "/ai/v1/admin/policy-conflicts",
        "/ai/v1/admin/policy-conflicts/{conflict_id}/resolve",
        "/ai/v1/requests/{request_id}/policy-explanation",
        "/ai/v1/requests/{request_id}/risk-analysis",
    } == paths

    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        assert (await client.get("/api/v1/users/me")).status_code == 404
        assert (await client.get("/docs")).status_code == 404
        assert (await client.get("/openapi.json")).status_code == 404


@pytest.mark.asyncio
async def test_forged_identity_headers_do_not_authenticate_ai_request() -> None:
    app = _create_test_app()
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        response = await client.post(
            "/ai/v1/conversations",
            headers={
                "Origin": "https://portfolio.example",
                "X-CSRF-Token": "c" * 43,
                "X-Aegis-User-ID": "00000000-0000-4000-8000-000000000000",
                "X-Aegis-User-Roles": "REQUESTER",
            },
            json={"clientRequestId": "00000000-0000-4000-8000-000000000001"},
        )

    assert response.status_code == 401
    assert response.json()["error"]["code"] == "UNAUTHENTICATED"


@pytest.mark.asyncio
async def test_admin_policy_routes_require_express_session_before_storage() -> None:
    app = _create_test_app()
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        response = await client.get(
            "/ai/v1/admin/policies",
            headers={
                "X-Aegis-User-ID": "00000000-0000-4000-8000-000000000001",
                "X-Aegis-Roles": "ADMIN",
            },
        )

    assert response.status_code == 401
    assert response.json()["error"]["code"] == "UNAUTHENTICATED"
    assert response.headers["cache-control"] == "no-store"


@pytest.mark.asyncio
async def test_unhandled_errors_return_sanitized_response() -> None:
    app = _create_test_app()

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
