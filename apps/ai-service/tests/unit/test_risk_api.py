"""Authenticated contract tests for the risk analysis endpoint."""

from __future__ import annotations

import asyncio
import os
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any
from uuid import uuid4

import httpx
import pytest

os.environ.setdefault("AI_PROVIDER", "stub")

from app.auth.express_client import SessionRejectedError
from app.main import create_app
from app.policies.retrieval import RetrievalResult, RetrievalStatus
from app.risk.models import (
    HistoricalAggregate,
    ResolvedRiskContext,
    RiskLevel,
    RiskRequestContext,
)
from app.risk.repository import RiskExecutionClaim, RiskRateLimited
from app.settings import Settings


def _context(request_id: Any) -> ResolvedRiskContext:
    now = datetime.now(UTC)
    return ResolvedRiskContext(
        request=RiskRequestContext.model_validate(
            {
                "requestId": request_id,
                "requesterId": uuid4(),
                "requestVersion": 1,
                "status": "PENDING",
                "type": "EXPENSE",
                "category": "Travel",
                "reason": "Synthetic travel request",
                "amount": "100.00",
                "submittedAt": now - timedelta(minutes=1),
                "validUntil": now + timedelta(seconds=20),
            }
        ),
        history=HistoricalAggregate.model_validate(
            {
                "lookbackDays": 365,
                "sampleCount": 0,
                "comparableAmountCount": 0,
                "sameAmountCount": 0,
                "exactReasonMatchCount": 0,
                "sampleTruncated": False,
                "medianAmount": None,
                "maximumAmount": None,
                "windowStart": now - timedelta(days=365),
                "windowEnd": now,
            }
        ),
    )


class _Connection:
    autocommit = False

    def close(self) -> None:
        pass


def _connection_factory() -> Any:
    return _Connection()


def test_risk_route_authenticates_rechecks_context_and_returns_advisory(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    request_id = uuid4()
    context = _context(request_id)
    execution_id = uuid4()
    calls = {"session": 0, "context": 0, "claim": 0, "complete": 0}

    class Resolver:
        async def resolve_session(self, **kwargs: str) -> SimpleNamespace:
            calls["session"] += 1
            assert kwargs["origin"] == "https://portfolio.example"
            return SimpleNamespace(user_id=uuid4())

        async def resolve_risk_context(self, **kwargs: Any) -> ResolvedRiskContext:
            calls["context"] += 1
            assert kwargs["request_id"] == request_id
            return context

    class Retrieval:
        def __init__(self, _connection: object) -> None:
            pass

        def retrieve(self, _query: str, _scope: object) -> RetrievalResult:
            return RetrievalResult(RetrievalStatus.INSUFFICIENT_EVIDENCE, ())

    class Repository:
        def __init__(self, _connection: object) -> None:
            pass

        def check_rate_limit(self, *_args: Any, **_kwargs: Any) -> bool:
            calls["rate_limit"] = 1
            return False

        def begin_or_replay(
            self, _context: object, _policy: object, **_kwargs: Any
        ) -> RiskExecutionClaim:
            calls["claim"] += 1
            return RiskExecutionClaim(execution_id, "a" * 64, None)

        def complete(self, response: Any) -> Any:
            calls["complete"] += 1
            return response

        def fail(self, *_args: Any) -> bool:
            raise AssertionError("successful request must not be failed")

    monkeypatch.setattr("app.risk.api.PolicyRetrievalRepository", Retrieval)
    monkeypatch.setattr("app.risk.api.RiskAnalysisRepository", Repository)
    app = create_app(
        Settings(provider="stub", risk_analysis_enabled=True),
        resolver=Resolver(),
        connection_factory=_connection_factory,
    )

    async def perform() -> httpx.Response:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://test"
        ) as client:
            return await client.post(
                f"/ai/v1/requests/{request_id}/risk-analysis",
                headers={
                    "Cookie": "__Host-aegiscore=synthetic-session-token",
                    "Origin": "https://portfolio.example",
                    "X-CSRF-Token": "c" * 43,
                },
            )

    response = asyncio.run(perform())
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["executionId"] == str(execution_id)
    assert body["requestId"] == str(request_id)
    assert body["advisory"] is True
    assert body["riskLevel"] == RiskLevel.LOW
    assert body["evidenceStatus"] == "insufficient"
    assert body["findings"] == []
    assert response.headers["cache-control"] == "no-store"
    assert calls == {
        "session": 1,
        "context": 2,
        "rate_limit": 1,
        "claim": 1,
        "complete": 1,
    }


def test_risk_route_rejects_browser_supplied_request_facts() -> None:
    app = create_app(
        Settings(provider="stub", risk_analysis_enabled=True),
        resolver=SimpleNamespace(),
        connection_factory=_connection_factory,
    )

    async def perform() -> httpx.Response:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://test"
        ) as client:
            return await client.post(
                f"/ai/v1/requests/{uuid4()}/risk-analysis",
                json={"amount": "1.00", "category": "Travel"},
            )

    response = asyncio.run(perform())
    assert response.status_code == 422
    assert response.json()["error"]["code"] == "INVALID_INPUT"


def test_risk_route_is_disabled_by_default() -> None:
    app = create_app(
        Settings(provider="stub"),
        resolver=SimpleNamespace(),
        connection_factory=_connection_factory,
    )

    async def perform() -> httpx.Response:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://test"
        ) as client:
            return await client.post(
                f"/ai/v1/requests/{uuid4()}/risk-analysis",
                headers={
                    "Cookie": "__Host-aegiscore=synthetic-session-token",
                    "Origin": "https://portfolio.example",
                    "X-CSRF-Token": "c" * 43,
                },
            )

    response = asyncio.run(perform())
    assert response.status_code == 404
    assert response.json()["error"]["code"] == "NOT_FOUND"


def test_risk_route_rejects_revoked_session() -> None:
    class Resolver:
        async def resolve_session(self, **_kwargs: str) -> None:
            raise SessionRejectedError("synthetic rejection")

    app = create_app(
        Settings(provider="stub", risk_analysis_enabled=True),
        resolver=Resolver(),
        connection_factory=_connection_factory,
    )

    async def perform() -> httpx.Response:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://test"
        ) as client:
            return await client.post(
                f"/ai/v1/requests/{uuid4()}/risk-analysis",
                headers={
                    "Cookie": "__Host-aegiscore=synthetic-session-token",
                    "Origin": "https://portfolio.example",
                    "X-CSRF-Token": "c" * 43,
                },
            )

    response = asyncio.run(perform())
    assert response.status_code == 401
    assert response.json()["error"]["code"] == "UNAUTHENTICATED"


def test_risk_route_discards_result_when_context_changes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    request_id = uuid4()
    initial = _context(request_id)
    updated = initial.model_copy(
        update={"request": initial.request.model_copy(update={"request_version": 2})}
    )
    execution_id = uuid4()
    failures: list[str] = []

    class Resolver:
        calls = 0

        async def resolve_session(self, **_kwargs: str) -> SimpleNamespace:
            return SimpleNamespace(user_id=uuid4())

        async def resolve_risk_context(self, **_kwargs: Any) -> ResolvedRiskContext:
            self.calls += 1
            return initial if self.calls == 1 else updated

    class Retrieval:
        def __init__(self, _connection: object) -> None:
            pass

        def retrieve(self, _query: str, _scope: object) -> RetrievalResult:
            return RetrievalResult(RetrievalStatus.INSUFFICIENT_EVIDENCE, ())

    class Repository:
        def __init__(self, _connection: object) -> None:
            pass

        def check_rate_limit(self, *_args: Any, **_kwargs: Any) -> bool:
            return False

        def begin_or_replay(self, *_args: Any, **_kwargs: Any) -> RiskExecutionClaim:
            return RiskExecutionClaim(execution_id, "a" * 64, None)

        def fail(self, _execution_id: Any, code: str) -> bool:
            failures.append(code)
            return True

        def complete(self, _response: Any) -> Any:
            raise AssertionError("changed request context must not be persisted")

    monkeypatch.setattr("app.risk.api.PolicyRetrievalRepository", Retrieval)
    monkeypatch.setattr("app.risk.api.RiskAnalysisRepository", Repository)
    app = create_app(
        Settings(provider="stub", risk_analysis_enabled=True),
        resolver=Resolver(),
        connection_factory=_connection_factory,
    )

    async def perform() -> httpx.Response:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://test"
        ) as client:
            return await client.post(
                f"/ai/v1/requests/{request_id}/risk-analysis",
                headers={
                    "Cookie": "__Host-aegiscore=synthetic-session-token",
                    "Origin": "https://portfolio.example",
                    "X-CSRF-Token": "c" * 43,
                },
            )

    response = asyncio.run(perform())
    assert response.status_code == 409
    assert response.json()["error"]["code"] == "REQUEST_CONTEXT_CHANGED"
    assert failures == ["request_context_changed"]


def test_risk_route_returns_safe_rate_limit_response(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    request_id = uuid4()
    context = _context(request_id)

    class Resolver:
        async def resolve_session(self, **_kwargs: str) -> SimpleNamespace:
            return SimpleNamespace(user_id=uuid4())

        async def resolve_risk_context(self, **_kwargs: Any) -> ResolvedRiskContext:
            return context

    class Repository:
        def __init__(self, _connection: object) -> None:
            pass

        def check_rate_limit(self, *_args: Any, **_kwargs: Any) -> None:
            raise RiskRateLimited("synthetic internal details")

    monkeypatch.setattr("app.risk.api.RiskAnalysisRepository", Repository)
    app = create_app(
        Settings(provider="stub", risk_analysis_enabled=True),
        resolver=Resolver(),
        connection_factory=_connection_factory,
    )

    async def perform() -> httpx.Response:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://test"
        ) as client:
            return await client.post(
                f"/ai/v1/requests/{request_id}/risk-analysis",
                headers={
                    "Cookie": "__Host-aegiscore=synthetic-session-token",
                    "Origin": "https://portfolio.example",
                    "X-CSRF-Token": "c" * 43,
                },
            )

    response = asyncio.run(perform())
    assert response.status_code == 429
    assert response.json()["error"] == {
        "code": "RISK_ANALYSIS_RATE_LIMITED",
        "message": "Risk analysis request limits have been reached",
    }
