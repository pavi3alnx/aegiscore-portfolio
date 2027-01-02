"""Idempotent persistence for minimized deterministic risk executions."""

from __future__ import annotations

import hashlib
import json
import re
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any, cast
from uuid import UUID, uuid4

from psycopg import Connection
from psycopg.types.json import Jsonb

from app.policies.retrieval import RetrievalResult
from app.risk.models import (
    ResolvedRiskContext,
    RiskAnalysisResponse,
    RiskEvidence,
    RiskEvidenceKind,
    RiskFinding,
    RiskLevel,
)
from app.risk.scoring import RISK_EXECUTION_VERSION

_FAILURE_CODE = re.compile(r"^[a-z][a-z0-9._-]{2,79}$")


class RiskRepositoryError(RuntimeError):
    """Base for safe, content-free persistence errors."""


class RiskExecutionInProgress(RiskRepositoryError):
    """An identical authorized analysis already has a running execution."""


class RiskExecutionConflict(RiskRepositoryError):
    """The execution identity or state cannot be safely reused."""


@dataclass(frozen=True)
class RiskExecutionClaim:
    execution_id: UUID
    input_sha256: str
    replay: RiskAnalysisResponse | None


def risk_input_sha256(context: ResolvedRiskContext, policy: RetrievalResult) -> str:
    """Hash stable authorized inputs without persisting message or chunk text."""

    request_payload = context.request.model_dump(mode="json", by_alias=True)
    # Resolver validity is a short lease and changes on every safe replay.
    request_payload.pop("validUntil", None)
    citations = sorted(
        (
            {
                "policyDocumentId": str(citation.policy_document_id),
                "policyVersionId": str(citation.policy_version_id),
                "policyVersion": citation.policy_version,
                "sourceSha256": citation.source_sha256,
                "chunkId": str(citation.chunk_id),
                "chunkSha256": citation.chunk_sha256,
                "section": citation.section_path,
                "pageStart": citation.page_start,
                "pageEnd": citation.page_end,
                "sourceStart": citation.source_start,
                "sourceEnd": citation.source_end,
                "authoritative": citation.authoritative,
                "textSha256": hashlib.sha256(citation.text.encode("utf-8")).hexdigest(),
            }
            for citation in policy.citations
        ),
        key=lambda citation: (citation["policyVersionId"], citation["chunkId"]),
    )
    payload = {
        "request": request_payload,
        "history": context.history.model_dump(mode="json", by_alias=True),
        "policy": {
            "status": policy.status.value,
            "conflictIds": sorted(str(item) for item in policy.conflict_ids),
            "citations": citations,
        },
        "rulesetVersion": RISK_EXECUTION_VERSION,
    }
    canonical = json.dumps(
        payload, ensure_ascii=False, sort_keys=True, separators=(",", ":")
    ).encode("utf-8")
    return hashlib.sha256(canonical).hexdigest()


class RiskAnalysisRepository:
    """Persist only validated findings and exact evidence references in ``ai``."""

    def __init__(self, connection: Connection[Any]) -> None:
        self._connection = connection

    def begin_or_replay(
        self,
        context: ResolvedRiskContext,
        policy: RetrievalResult,
        *,
        requested_by: UUID,
    ) -> RiskExecutionClaim:
        input_hash = risk_input_sha256(context, policy)
        execution_id = uuid4()
        with self._connection.transaction():
            with self._connection.cursor() as cursor:
                cursor.execute(
                    """
                    INSERT INTO ai.risk_analysis_run (
                        id, request_id, requester_id, requested_by, request_version,
                        ruleset_version, input_sha256, status
                    ) VALUES (%s, %s, %s, %s, %s, %s, %s, 'RUNNING')
                    ON CONFLICT DO NOTHING
                    RETURNING id
                    """,
                    (
                        execution_id,
                        context.request.request_id,
                        context.request.requester_id,
                        requested_by,
                        context.request.request_version,
                        RISK_EXECUTION_VERSION,
                        input_hash,
                    ),
                )
                inserted = cursor.fetchone()
                if inserted is not None:
                    return RiskExecutionClaim(execution_id, input_hash, None)

                cursor.execute(
                    """
                    SELECT id, status
                    FROM ai.risk_analysis_run
                    WHERE request_id = %s AND request_version = %s
                        AND ruleset_version = %s AND input_sha256 = %s
                        AND status IN ('RUNNING', 'SUCCEEDED')
                    FOR UPDATE
                    """,
                    (
                        context.request.request_id,
                        context.request.request_version,
                        RISK_EXECUTION_VERSION,
                        input_hash,
                    ),
                )
                existing = cursor.fetchone()
                if existing is None:
                    raise RiskExecutionConflict(
                        "risk execution identity could not be claimed"
                    )
                existing_id = cast(UUID, existing[0])
                if existing[1] == "RUNNING":
                    raise RiskExecutionInProgress("risk execution is in progress")
                if existing[1] != "SUCCEEDED":
                    raise RiskExecutionConflict("risk execution state is invalid")
                replay = self._load_response(cursor, existing_id)
                return RiskExecutionClaim(existing_id, input_hash, replay)

    def complete(
        self, response: RiskAnalysisResponse, *, now: datetime | None = None
    ) -> RiskAnalysisResponse:
        completed_at = now or datetime.now(UTC)
        if completed_at.tzinfo is None or completed_at.utcoffset() != UTC.utcoffset(
            completed_at
        ):
            raise ValueError("completion time must be UTC")
        with self._connection.transaction():
            with self._connection.cursor() as cursor:
                cursor.execute(
                    """
                    SELECT request_id, request_version, ruleset_version, status
                    FROM ai.risk_analysis_run WHERE id = %s FOR UPDATE
                    """,
                    (response.execution_id,),
                )
                run = cursor.fetchone()
                if run is None:
                    raise RiskExecutionConflict("risk execution does not exist")
                if run[3] == "SUCCEEDED":
                    return self._load_response(cursor, response.execution_id)
                if (
                    run[3] != "RUNNING"
                    or run[0] != response.request_id
                    or run[1] != response.request_version
                    or run[2] != response.ruleset_version
                ):
                    raise RiskExecutionConflict("risk execution identity changed")

                for finding in response.findings:
                    if finding.execution_id != response.execution_id:
                        raise RiskExecutionConflict(
                            "finding execution identity does not match"
                        )
                    finding_id = uuid4()
                    cursor.execute(
                        """
                        INSERT INTO ai.risk_finding (
                            id, execution_id, finding_code, rule_version,
                            risk_level, reason, observed_at
                        ) VALUES (%s, %s, %s, %s, %s, %s, %s)
                        """,
                        (
                            finding_id,
                            response.execution_id,
                            finding.code,
                            finding.rule_version,
                            finding.level.value,
                            finding.reason,
                            finding.observed_at,
                        ),
                    )
                    for evidence in finding.evidence:
                        cursor.execute(
                            """
                            INSERT INTO ai.risk_evidence (
                                id, finding_id, evidence_kind, source_reference,
                                observed_at, safe_value, citation
                            ) VALUES (%s, %s, %s, %s, %s, %s, %s)
                            """,
                            (
                                uuid4(),
                                finding_id,
                                evidence.kind.value,
                                evidence.reference,
                                evidence.observed_at,
                                evidence.value,
                                Jsonb(self._citation_payload(evidence)),
                            ),
                        )
                cursor.execute(
                    """
                    UPDATE ai.risk_analysis_run SET status = 'SUCCEEDED',
                        risk_level = %s, score = %s, evidence_status = %s,
                        completed_at = %s
                    WHERE id = %s AND status = 'RUNNING'
                    """,
                    (
                        response.risk_level.value,
                        response.score,
                        response.evidence_status,
                        completed_at,
                        response.execution_id,
                    ),
                )
                if cursor.rowcount != 1:
                    raise RiskExecutionConflict("risk execution was already completed")
                return response

    def fail(
        self,
        execution_id: UUID,
        safe_failure_code: str,
        *,
        now: datetime | None = None,
    ) -> bool:
        if not _FAILURE_CODE.fullmatch(safe_failure_code):
            raise ValueError("safe risk failure code is invalid")
        completed_at = now or datetime.now(UTC)
        if completed_at.tzinfo is None or completed_at.utcoffset() != UTC.utcoffset(
            completed_at
        ):
            raise ValueError("completion time must be UTC")
        with self._connection.transaction():
            with self._connection.cursor() as cursor:
                cursor.execute(
                    """
                    UPDATE ai.risk_analysis_run SET status = 'FAILED',
                        safe_failure_code = %s, completed_at = %s
                    WHERE id = %s AND status = 'RUNNING'
                    """,
                    (safe_failure_code, completed_at, execution_id),
                )
                return cursor.rowcount == 1

    @staticmethod
    def _citation_payload(evidence: RiskEvidence) -> dict[str, object]:
        values: dict[str, object] = {}
        for key, value in (
            ("policyDocumentId", evidence.policy_document_id),
            ("policyVersionId", evidence.policy_version_id),
            ("policyVersion", evidence.policy_version),
            ("sourceSha256", evidence.source_sha256),
            ("chunkId", evidence.chunk_id),
            ("chunkSha256", evidence.chunk_sha256),
            ("section", evidence.section),
            ("pageStart", evidence.page_start),
            ("pageEnd", evidence.page_end),
        ):
            if value is not None:
                values[key] = str(value) if isinstance(value, UUID) else value
        return values

    @staticmethod
    def _load_response(cursor: Any, execution_id: UUID) -> RiskAnalysisResponse:
        cursor.execute(
            """
            SELECT request_id, request_version, ruleset_version, risk_level,
                score, evidence_status, status
            FROM ai.risk_analysis_run WHERE id = %s
            """,
            (execution_id,),
        )
        row = cursor.fetchone()
        if row is None or row[6] != "SUCCEEDED":
            raise RiskExecutionConflict("completed risk execution is unavailable")
        cursor.execute(
            """
            SELECT id, finding_code, rule_version, risk_level, reason, observed_at
            FROM ai.risk_finding WHERE execution_id = %s
            ORDER BY finding_code, id
            """,
            (execution_id,),
        )
        findings: list[RiskFinding] = []
        for finding_row in cursor.fetchall():
            finding_id = cast(UUID, finding_row[0])
            cursor.execute(
                """
                SELECT evidence_kind, source_reference, observed_at, safe_value,
                    citation
                FROM ai.risk_evidence WHERE finding_id = %s ORDER BY id
                """,
                (finding_id,),
            )
            evidence_rows = cursor.fetchall()
            evidence: list[RiskEvidence] = []
            for evidence_row in evidence_rows:
                citation = cast(dict[str, object], dict(evidence_row[4] or {}))
                for key in ("policyDocumentId", "policyVersionId", "chunkId"):
                    if key in citation:
                        citation[key] = UUID(str(citation[key]))
                evidence.append(
                    RiskEvidence.model_validate(
                        {
                            "kind": RiskEvidenceKind(evidence_row[0]),
                            "reference": evidence_row[1],
                            "observedAt": evidence_row[2],
                            "value": evidence_row[3],
                            **citation,
                        }
                    )
                )
            findings.append(
                RiskFinding(
                    code=finding_row[1],
                    ruleVersion=finding_row[2],
                    level=RiskLevel(finding_row[3]),
                    reason=finding_row[4],
                    evidence=tuple(evidence),
                    executionId=execution_id,
                    observedAt=finding_row[5],
                )
            )
        return RiskAnalysisResponse(
            executionId=execution_id,
            requestId=row[0],
            requestVersion=row[1],
            rulesetVersion=row[2],
            riskLevel=RiskLevel(row[3]),
            score=row[4],
            evidenceStatus=row[5],
            advisory=True,
            findings=tuple(findings),
        )
