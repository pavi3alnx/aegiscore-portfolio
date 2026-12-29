from __future__ import annotations

from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any, cast
from uuid import UUID

import httpx
import pytest
from fastapi import FastAPI

from app.policies.explanations import (
    ExplanationFailure,
    ExplanationResponse,
    _finding,
    _validated_citations,
)
from app.policies.retrieval import EvidenceCitation, RetrievalResult, RetrievalStatus
from app.settings import Settings

_REQUEST_ID = UUID("00000000-0000-4000-8000-000000000021")
_USER_ID = UUID("00000000-0000-4000-8000-000000000022")
_HASH = "a" * 64


def _citation(*, authoritative: bool = True) -> EvidenceCitation:
    return EvidenceCitation(
        policy_document_id=UUID("00000000-0000-4000-8000-000000000023"),
        document_name="Synthetic travel policy.txt",
        policy_version_id=UUID("00000000-0000-4000-8000-000000000024"),
        policy_version=2,
        source_sha256=_HASH,
        chunk_id=UUID("00000000-0000-4000-8000-000000000025"),
        chunk_sha256=_HASH,
        section_path="Travel / Receipts",
        page_start=1,
        page_end=1,
        source_start=0,
        source_end=70,
        authoritative=authoritative,
        text="Travel expenses require a receipt.",
    )


def test_explanation_only_returns_exact_validated_retrieval_snippets() -> None:
    citation = _citation()
    result = RetrievalResult(RetrievalStatus.SUPPORTED, (citation,))
    assert _validated_citations(result) == (citation,)
    finding = _finding(citation)
    assert finding.text == citation.text
    assert finding.citation.snippet == citation.text
    response = ExplanationResponse(
        runId=UUID("00000000-0000-4000-8000-000000000026"),
        status="supported",
        advisory=True,
        findings=(finding,),
    )
    payload = response.model_dump(by_alias=True)
    assert payload["advisory"] is True
    assert payload["findings"][0]["citation"]["chunkSha256"] == _HASH
    assert "score" not in str(payload).lower()
    assert "recommendation" not in str(payload).lower()


@pytest.mark.parametrize(
    "result",
    [
        RetrievalResult(RetrievalStatus.SUPPORTED, ()),
        RetrievalResult(
            RetrievalStatus.CONFLICTING_SOURCES,
            (_citation(),),
            (UUID("00000000-0000-4000-8000-000000000027"),),
        ),
        RetrievalResult(
            RetrievalStatus.INSUFFICIENT_EVIDENCE,
            (_citation(),),
        ),
        RetrievalResult(RetrievalStatus.SUPPORTED, (_citation(authoritative=False),)),
    ],
)
def test_explanation_rejects_inconsistent_or_unauthorized_citations(
    result: RetrievalResult,
) -> None:
    with pytest.raises(ExplanationFailure):
        _validated_citations(result)


class _Resolver:
    def __init__(self, *, expired: bool = False) -> None:
        self.context_calls = 0
        self.expired = expired

    async def resolve_session(self, **_kwargs: str) -> SimpleNamespace:
        return SimpleNamespace(user_id=_USER_ID)

    async def resolve_policy_context(self, **kwargs: Any) -> SimpleNamespace:
        self.context_calls += 1
        assert kwargs["request_id"] == _REQUEST_ID
        now = datetime.now(UTC)
        return SimpleNamespace(
            request_id=_REQUEST_ID,
            request_type="EXPENSE",
            category="Travel",
            reason="Customer workshop",
            submitted_at=now,
            valid_until=now - timedelta(seconds=1)
            if self.expired
            else now + timedelta(seconds=20),
        )


class _Connection:
    autocommit = False

    def close(self) -> None:
        pass


def _app(*, enabled: bool, resolver: _Resolver) -> FastAPI:
    from app.main import create_app

    return create_app(
        Settings(provider="stub", policy_explanations_enabled=enabled),
        resolver=resolver,
        connection_factory=cast(Any, _Connection),
    )


def _headers() -> dict[str, str]:
    return {
        "Cookie": "__Host-aegiscore=eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiJ0ZXN0In0.dGVzdA",
        "Origin": "https://portfolio.example",
        "X-CSRF-Token": "c" * 43,
    }


@pytest.mark.asyncio
async def test_explanation_feature_is_disabled_by_default() -> None:
    resolver = _Resolver()
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=_app(enabled=False, resolver=resolver)),
        base_url="http://test",
    ) as client:
        response = await client.post(
            f"/ai/v1/requests/{_REQUEST_ID}/policy-explanation", headers=_headers()
        )
    assert response.status_code == 404
    assert resolver.context_calls == 0
    assert response.headers["cache-control"] == "no-store"


@pytest.mark.asyncio
async def test_expired_context_is_rejected_before_policy_storage_access() -> None:
    resolver = _Resolver(expired=True)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=_app(enabled=True, resolver=resolver)),
        base_url="http://test",
    ) as client:
        response = await client.post(
            f"/ai/v1/requests/{_REQUEST_ID}/policy-explanation", headers=_headers()
        )
    assert response.status_code == 401
    assert response.json()["error"]["code"] == "REQUEST_CONTEXT_EXPIRED"
    assert resolver.context_calls == 1
