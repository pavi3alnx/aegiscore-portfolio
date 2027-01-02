"""Authenticated, read-only API for deterministic request-risk analysis."""

# FastAPI dependencies are intentionally declared in route metadata.
# ruff: noqa: B008

from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Callable, Iterator
from datetime import UTC, datetime, timedelta
from typing import Any, Literal, NoReturn
from uuid import UUID

from fastapi import APIRouter, Depends, Request
from psycopg import Connection

from app.auth.express_client import (
    RequestContextNotFoundError,
    ResolverClientError,
    SessionRejectedError,
)
from app.policies.retrieval import (
    PolicyRetrievalRepository,
    RetrievalScope,
    RetrievalStatus,
)
from app.risk.financial import evaluate_financial_indicators
from app.risk.history import evaluate_historical_patterns
from app.risk.models import ResolvedRiskContext, RiskAnalysisResponse
from app.risk.policy import evaluate_policy_deviations
from app.risk.repository import (
    RiskAnalysisRepository,
    RiskExecutionInProgress,
    RiskRateLimited,
)
from app.risk.scoring import build_risk_response
from app.settings import Settings

_CSRF_PATTERN = re.compile(r"^[A-Za-z0-9_-]{32,256}$")
_SYNTHETIC_AUDIENCE = "synthetic-task8"


class RiskApiFailure(Exception):
    """Safe API failure with no request or credential values."""

    def __init__(self, status: int, code: str, message: str) -> None:
        super().__init__(code)
        self.status = status
        self.code = code
        self.message = message


def _context_fingerprint(context: ResolvedRiskContext) -> str:
    payload = {
        "request": context.request.model_dump(mode="json", by_alias=True),
        "history": context.history.model_dump(mode="json", by_alias=True),
    }
    payload["request"].pop("validUntil", None)
    canonical = json.dumps(payload, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def _raise_resolver_failure(error: Exception) -> NoReturn:
    if isinstance(error, SessionRejectedError):
        raise RiskApiFailure(401, "UNAUTHENTICATED", "Session is not valid") from None
    if isinstance(error, RequestContextNotFoundError):
        raise RiskApiFailure(404, "NOT_FOUND", "Request was not found") from None
    if isinstance(error, ResolverClientError):
        raise RiskApiFailure(
            503, "REQUEST_CONTEXT_UNAVAILABLE", "Request context is unavailable"
        ) from None
    raise RiskApiFailure(
        503, "REQUEST_CONTEXT_UNAVAILABLE", "Request context is unavailable"
    ) from None


def _context_is_current(context: ResolvedRiskContext, request_id: UUID) -> bool:
    now = datetime.now(UTC)
    valid_until = context.request.valid_until
    return (
        context.request.request_id == request_id
        and valid_until.tzinfo is not None
        and valid_until > now
        and valid_until <= now + timedelta(seconds=30)
    )


def build_risk_router(
    *,
    settings: Settings,
    get_resolver: Callable[[Request], Any],
    get_connection: Callable[..., Iterator[Connection[Any]]],
) -> APIRouter:
    router = APIRouter(tags=["request risk analysis"])

    @router.post(
        "/ai/v1/requests/{request_id}/risk-analysis",
        response_model=RiskAnalysisResponse,
        response_model_by_alias=True,
    )
    async def analyze_request_risk(
        request_id: UUID,
        request: Request,
        connection: Connection[Any] = Depends(get_connection),
    ) -> RiskAnalysisResponse:
        if not settings.risk_analysis_enabled:
            raise RiskApiFailure(404, "NOT_FOUND", "Risk analysis is disabled")
        if await request.body():
            raise RiskApiFailure(422, "INVALID_INPUT", "Risk analysis accepts no body")

        cookie = request.headers.get("cookie", "")
        origin = request.headers.get("origin", "")
        csrf_token = request.headers.get("x-csrf-token", "")
        if not cookie or not origin or not _CSRF_PATTERN.fullmatch(csrf_token):
            raise RiskApiFailure(401, "UNAUTHENTICATED", "Session is not valid")

        resolver = get_resolver(request)
        try:
            session = await resolver.resolve_session(
                cookie_header=cookie, origin=origin, csrf_token=csrf_token
            )
            context = await resolver.resolve_risk_context(
                request_id=request_id,
                cookie_header=cookie,
                origin=origin,
                csrf_token=csrf_token,
            )
        except Exception as error:
            _raise_resolver_failure(error)
        if not _context_is_current(context, request_id):
            raise RiskApiFailure(
                409, "REQUEST_CONTEXT_EXPIRED", "Request context is no longer valid"
            )

        repository = RiskAnalysisRepository(connection)
        try:
            repository.check_rate_limit(
                session.user_id,
                request_id=request_id,
                request_version=context.request.request_version,
                user_hourly_limit=settings.risk_analysis_user_hourly_limit,
                global_hourly_limit=settings.risk_analysis_global_hourly_limit,
                max_concurrent_per_user=settings.risk_analysis_max_concurrent_per_user,
            )
        except RiskExecutionInProgress:
            raise RiskApiFailure(
                409, "ANALYSIS_IN_PROGRESS", "Risk analysis is already in progress"
            ) from None
        except RiskRateLimited:
            raise RiskApiFailure(
                429,
                "RISK_ANALYSIS_RATE_LIMITED",
                "Risk analysis request limits have been reached",
            ) from None
        except Exception:
            raise RiskApiFailure(
                503, "RISK_ANALYSIS_UNAVAILABLE", "Risk analysis is unavailable"
            ) from None

        try:
            policy = PolicyRetrievalRepository(connection).retrieve(
                context.request.reason,
                RetrievalScope(
                    category=context.request.category,
                    allowed_audiences=(_SYNTHETIC_AUDIENCE,),
                    as_of=context.request.submitted_at,
                ),
            )
        except Exception:
            raise RiskApiFailure(
                503, "POLICY_EVIDENCE_UNAVAILABLE", "Policy evidence is unavailable"
            ) from None

        try:
            claim = repository.begin_or_replay(
                context,
                policy,
                requested_by=session.user_id,
                user_hourly_limit=settings.risk_analysis_user_hourly_limit,
                global_hourly_limit=settings.risk_analysis_global_hourly_limit,
                max_concurrent_per_user=settings.risk_analysis_max_concurrent_per_user,
            )
        except RiskExecutionInProgress:
            raise RiskApiFailure(
                409, "ANALYSIS_IN_PROGRESS", "Risk analysis is already in progress"
            ) from None
        except RiskRateLimited:
            raise RiskApiFailure(
                429,
                "RISK_ANALYSIS_RATE_LIMITED",
                "Risk analysis request limits have been reached",
            ) from None
        except Exception:
            raise RiskApiFailure(
                503, "RISK_ANALYSIS_UNAVAILABLE", "Risk analysis is unavailable"
            ) from None
        if claim.replay is not None:
            return claim.replay

        execution_id = claim.execution_id
        observed_at = datetime.now(UTC)
        try:
            findings = (
                *evaluate_financial_indicators(
                    context.request,
                    context.history,
                    execution_id=execution_id,
                    observed_at=observed_at,
                ),
                *evaluate_policy_deviations(
                    context.request,
                    policy,
                    execution_id=execution_id,
                    observed_at=observed_at,
                ),
                *evaluate_historical_patterns(
                    context.history,
                    execution_id=execution_id,
                    observed_at=observed_at,
                ),
            )
            if policy.status is RetrievalStatus.INSUFFICIENT_EVIDENCE:
                evidence_status: Literal["complete", "partial", "insufficient"] = (
                    "partial" if findings else "insufficient"
                )
            elif policy.status is RetrievalStatus.CONFLICTING_SOURCES:
                evidence_status = "partial"
            else:
                evidence_status = "complete"
            response = build_risk_response(
                execution_id=execution_id,
                request_id=request_id,
                request_version=context.request.request_version,
                findings=tuple(findings),
                evidence_status=evidence_status,
            )

            latest = await resolver.resolve_risk_context(
                request_id=request_id,
                cookie_header=cookie,
                origin=origin,
                csrf_token=csrf_token,
            )
            if not _context_is_current(latest, request_id) or _context_fingerprint(
                latest
            ) != _context_fingerprint(context):
                repository.fail(execution_id, "request_context_changed")
                raise RiskApiFailure(
                    409,
                    "REQUEST_CONTEXT_CHANGED",
                    "Request context changed during analysis; retry the request",
                )
            return repository.complete(response)
        except RiskApiFailure:
            raise
        except ResolverClientError as error:
            try:
                repository.fail(execution_id, "request_context_unavailable")
            except Exception:
                pass
            _raise_resolver_failure(error)
        except Exception:
            try:
                repository.fail(execution_id, "analysis_failed")
            except Exception:
                pass
            raise RiskApiFailure(
                503, "RISK_ANALYSIS_UNAVAILABLE", "Risk analysis is unavailable"
            ) from None

    return router
