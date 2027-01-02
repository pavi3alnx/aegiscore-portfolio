"""Deterministic, extractive policy evidence for an authorized request."""

# FastAPI dependencies are intentionally declared in route metadata.
# ruff: noqa: B008

from __future__ import annotations

import re
from collections.abc import Callable, Iterator
from datetime import UTC, datetime
from typing import Any, Literal
from uuid import UUID, uuid4

from fastapi import APIRouter, Depends, Request
from psycopg import Connection
from pydantic import BaseModel, ConfigDict, Field, StrictBool

from app.auth.express_client import (
    RequestContextNotFoundError,
    ResolverClientError,
    ResolverUnavailableError,
    SessionRejectedError,
)
from app.policies.retrieval import (
    EvidenceCitation,
    PolicyRetrievalRepository,
    RetrievalResult,
    RetrievalScope,
    RetrievalStatus,
)
from app.settings import Settings

_SYNTHETIC_AUDIENCE = "synthetic-task8"
_SHA256 = re.compile(r"^[a-f0-9]{64}$")


class ExplanationFailure(Exception):
    def __init__(self, status: int, code: str, message: str) -> None:
        super().__init__(code)
        self.status = status
        self.code = code
        self.message = message


class ExplanationCitation(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    document_id: UUID = Field(alias="documentId")
    document_title: str = Field(alias="documentTitle", min_length=1, max_length=512)
    policy_version_id: UUID = Field(alias="policyVersionId")
    policy_version: int = Field(alias="policyVersion", ge=1)
    source_sha256: str = Field(alias="sourceSha256", pattern=r"^[a-f0-9]{64}$")
    chunk_id: UUID = Field(alias="chunkId")
    chunk_sha256: str = Field(alias="chunkSha256", pattern=r"^[a-f0-9]{64}$")
    section: str = Field(min_length=1, max_length=512)
    page_start: int | None = Field(alias="pageStart", ge=1)
    page_end: int | None = Field(alias="pageEnd", ge=1)
    snippet: str = Field(min_length=1, max_length=20_000)


class ExplanationFinding(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    text: str = Field(min_length=1, max_length=20_000)
    citation: ExplanationCitation


class ExplanationResponse(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    run_id: UUID = Field(alias="runId")
    status: Literal["supported", "insufficient_evidence", "conflicting_sources"]
    advisory: StrictBool
    findings: tuple[ExplanationFinding, ...] = Field(max_length=5)


class PolicyExplanationRepository:
    """Persist only run identity and exact evidence references, never request facts."""

    def __init__(self, connection: Connection[Any]) -> None:
        self._connection = connection

    def record(self, actor_id: UUID, result: RetrievalResult) -> UUID:
        citations = _validated_citations(result)
        run_id = uuid4()
        with self._connection.transaction():
            with self._connection.cursor() as cursor:
                cursor.execute(
                    """
                    INSERT INTO ai.policy_explanation_run (id, actor_id, result_status)
                    VALUES (%s, %s, %s)
                    """,
                    (run_id, actor_id, result.status.value),
                )
                for citation in citations:
                    cursor.execute(
                        """
                        INSERT INTO ai.policy_answer_evidence (
                            id, run_id, explanation_run_id, policy_version_id,
                            chunk_id, chunk_sha256, retrieved_at
                        ) VALUES (%s, NULL, %s, %s, %s, %s, clock_timestamp())
                        """,
                        (
                            uuid4(),
                            run_id,
                            citation.policy_version_id,
                            citation.chunk_id,
                            bytes.fromhex(citation.chunk_sha256),
                        ),
                    )
        return run_id


def _validated_citations(result: RetrievalResult) -> tuple[EvidenceCitation, ...]:
    citations = result.citations
    if len(citations) > 5:
        raise ExplanationFailure(
            503, "POLICY_UNAVAILABLE", "Policy evidence is unavailable"
        )
    if result.status is RetrievalStatus.INSUFFICIENT_EVIDENCE:
        if citations:
            raise ExplanationFailure(
                503, "POLICY_UNAVAILABLE", "Policy evidence is unavailable"
            )
        return ()
    if not citations or (
        result.status is RetrievalStatus.CONFLICTING_SOURCES and len(citations) < 2
    ):
        raise ExplanationFailure(
            503, "POLICY_UNAVAILABLE", "Policy evidence is unavailable"
        )
    for citation in citations:
        if (
            not citation.authoritative
            or not citation.document_name.strip()
            or not citation.section_path.strip()
            or not citation.text.strip()
            or len(citation.text) > 20_000
            or not _SHA256.fullmatch(citation.source_sha256)
            or not _SHA256.fullmatch(citation.chunk_sha256)
            or (citation.page_start is not None and citation.page_start < 1)
            or (citation.page_end is not None and citation.page_end < 1)
            or (
                citation.page_start is not None
                and citation.page_end is not None
                and citation.page_end < citation.page_start
            )
        ):
            raise ExplanationFailure(
                503, "POLICY_UNAVAILABLE", "Policy evidence is unavailable"
            )
    return citations


def _finding(citation: EvidenceCitation) -> ExplanationFinding:
    exact_snippet = citation.text
    return ExplanationFinding(
        text=exact_snippet,
        citation=ExplanationCitation(
            documentId=citation.policy_document_id,
            documentTitle=citation.document_name,
            policyVersionId=citation.policy_version_id,
            policyVersion=citation.policy_version,
            sourceSha256=citation.source_sha256,
            chunkId=citation.chunk_id,
            chunkSha256=citation.chunk_sha256,
            section=citation.section_path,
            pageStart=citation.page_start,
            pageEnd=citation.page_end,
            snippet=exact_snippet,
        ),
    )


def _context_is_current(valid_until: datetime) -> bool:
    return valid_until.tzinfo is not None and valid_until > datetime.now(UTC)


def _resolver_failure(error: Exception) -> ExplanationFailure:
    if isinstance(error, SessionRejectedError):
        return ExplanationFailure(401, "UNAUTHENTICATED", "Session is not valid")
    if isinstance(error, RequestContextNotFoundError):
        return ExplanationFailure(404, "NOT_FOUND", "Request was not found")
    if isinstance(error, ResolverUnavailableError):
        return ExplanationFailure(
            503, "REQUEST_CONTEXT_UNAVAILABLE", "Request context is unavailable"
        )
    if isinstance(error, ResolverClientError):
        return ExplanationFailure(
            503, "REQUEST_CONTEXT_UNAVAILABLE", "Request context is unavailable"
        )
    return ExplanationFailure(
        503, "REQUEST_CONTEXT_UNAVAILABLE", "Request context is unavailable"
    )


def build_explanation_router(
    *,
    settings: Settings,
    get_resolver: Callable[[Request], Any],
    get_connection: Callable[..., Iterator[Connection[Any]]],
) -> APIRouter:
    router = APIRouter(tags=["policy explanations"])

    @router.post(
        "/ai/v1/requests/{request_id}/policy-explanation",
        response_model=ExplanationResponse,
        response_model_by_alias=True,
    )
    async def explain_request_policy(
        request_id: UUID,
        request: Request,
        connection: Connection[Any] = Depends(get_connection),
    ) -> ExplanationResponse:
        if not settings.policy_explanations_enabled:
            raise ExplanationFailure(
                404, "NOT_FOUND", "Policy explanations are disabled"
            )
        cookie = request.headers.get("cookie", "")
        origin = request.headers.get("origin", "")
        csrf_token = request.headers.get("x-csrf-token", "")
        if not cookie or not origin or not csrf_token:
            raise ExplanationFailure(401, "UNAUTHENTICATED", "Session is not valid")
        resolver = get_resolver(request)
        try:
            session = await resolver.resolve_session(
                cookie_header=cookie,
                origin=origin,
                csrf_token=csrf_token,
            )
            context = await resolver.resolve_policy_context(
                request_id=request_id,
                cookie_header=cookie,
                origin=origin,
                csrf_token=csrf_token,
            )
        except Exception as error:
            raise _resolver_failure(error) from None
        if context.request_id != request_id or not _context_is_current(
            context.valid_until
        ):
            raise ExplanationFailure(
                401, "REQUEST_CONTEXT_EXPIRED", "Request context is no longer valid"
            )
        # Keep the request's exact reason as the query. The category is already
        # an independent retrieval filter; mixing it into the query can dilute
        # the deterministic synthetic embedding used by the provider-free phase.
        query = context.reason
        try:
            result = PolicyRetrievalRepository(connection).retrieve(
                query,
                RetrievalScope(
                    category=context.category,
                    allowed_audiences=(_SYNTHETIC_AUDIENCE,),
                    as_of=context.submitted_at,
                ),
            )
            citations = _validated_citations(result)
        except ExplanationFailure:
            raise
        except Exception:
            raise ExplanationFailure(
                503, "POLICY_UNAVAILABLE", "Policy evidence is unavailable"
            ) from None
        if not _context_is_current(context.valid_until):
            raise ExplanationFailure(
                401, "REQUEST_CONTEXT_EXPIRED", "Request context is no longer valid"
            )
        try:
            run_id = PolicyExplanationRepository(connection).record(
                session.user_id,
                result,
            )
        except Exception:
            raise ExplanationFailure(
                503, "POLICY_UNAVAILABLE", "Policy evidence is unavailable"
            ) from None
        if not _context_is_current(context.valid_until):
            raise ExplanationFailure(
                401, "REQUEST_CONTEXT_EXPIRED", "Request context is no longer valid"
            )
        return ExplanationResponse(
            runId=run_id,
            status=result.status.value,
            advisory=True,
            findings=tuple(_finding(citation) for citation in citations),
        )

    return router
