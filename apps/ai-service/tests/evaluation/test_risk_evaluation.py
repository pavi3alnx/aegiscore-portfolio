"""Locked synthetic evaluations for the deterministic Phase 4 risk rules."""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, Literal
from uuid import NAMESPACE_URL, uuid5

import pytest

from app.policies.retrieval import EvidenceCitation, RetrievalResult, RetrievalStatus
from app.risk.financial import evaluate_financial_indicators
from app.risk.history import evaluate_historical_patterns
from app.risk.models import (
    HistoricalAggregate,
    RiskAnalysisResponse,
    RiskRequestContext,
)
from app.risk.policy import evaluate_policy_deviations
from app.risk.scoring import build_risk_response

_DATASET = Path(__file__).parents[1] / "fixtures" / "risk-v1" / "locked-evaluation.json"
_CASES: dict[str, Any] = json.loads(_DATASET.read_text(encoding="utf-8"))


def _citation(index: int) -> EvidenceCitation:
    return EvidenceCitation(
        policy_document_id=uuid5(NAMESPACE_URL, f"synthetic-risk-policy-{index}"),
        document_name=f"synthetic-risk-policy-{index}.txt",
        policy_version_id=uuid5(NAMESPACE_URL, f"synthetic-risk-version-{index}"),
        policy_version=1,
        source_sha256=f"{index + 1:x}" * 64,
        chunk_id=uuid5(NAMESPACE_URL, f"synthetic-risk-chunk-{index}"),
        chunk_sha256=f"{index + 3:x}" * 64,
        section_path=f"Synthetic section {index + 1}",
        page_start=1,
        page_end=1,
        source_start=None,
        source_end=None,
        authoritative=True,
        text=f"Synthetic policy evidence source {index + 1}.",
    )


def _evaluate(case: dict[str, Any]) -> RiskAnalysisResponse:
    now = datetime.now(UTC)
    observed_at = datetime(2027, 1, 2, 12, 0, tzinfo=UTC)
    request_id = uuid5(NAMESPACE_URL, case["id"])
    execution_id = uuid5(NAMESPACE_URL, f"{case['id']}:execution")
    context = RiskRequestContext.model_validate(
        {
            "requestId": request_id,
            "requesterId": uuid5(NAMESPACE_URL, f"{case['id']}:requester"),
            "requestVersion": 1,
            "status": "PENDING",
            "type": case["request_type"],
            "category": "Synthetic category",
            "reason": "Synthetic evaluation reason",
            "amount": case["amount"],
            "submittedAt": observed_at - timedelta(days=1),
            "validUntil": now + timedelta(seconds=10),
        }
    )
    sample_count = case["comparable_amount_count"]
    history = HistoricalAggregate.model_validate(
        {
            "lookbackDays": 365,
            "sampleCount": sample_count,
            "comparableAmountCount": sample_count,
            "sameAmountCount": case["same_amount_count"],
            "exactReasonMatchCount": case["exact_reason_match_count"],
            "sampleTruncated": False,
            "medianAmount": case["median_amount"],
            "maximumAmount": case["median_amount"],
            "windowStart": observed_at - timedelta(days=365),
            "windowEnd": observed_at - timedelta(hours=1),
        }
    )
    status = RetrievalStatus(case["policy_status"])
    citations = (
        (_citation(1), _citation(2))
        if status is RetrievalStatus.CONFLICTING_SOURCES
        else ()
    )
    retrieval = RetrievalResult(status, citations)
    findings = (
        *evaluate_financial_indicators(
            context, history, execution_id=execution_id, observed_at=observed_at
        ),
        *evaluate_policy_deviations(
            context, retrieval, execution_id=execution_id, observed_at=observed_at
        ),
        *evaluate_historical_patterns(
            history, execution_id=execution_id, observed_at=observed_at
        ),
    )
    if status is RetrievalStatus.INSUFFICIENT_EVIDENCE:
        evidence_status: Literal["complete", "partial", "insufficient"] = (
            "partial" if findings else "insufficient"
        )
    elif status is RetrievalStatus.CONFLICTING_SOURCES:
        evidence_status = "partial"
    else:
        evidence_status = "complete"
    return build_risk_response(
        execution_id=execution_id,
        request_id=request_id,
        request_version=1,
        findings=tuple(findings),
        evidence_status=evidence_status,
    )


def test_locked_risk_dataset_is_versioned_synthetic_and_has_unique_cases() -> None:
    assert _CASES["dataset_version"] == "phase4-deterministic-risk-v1"
    assert _CASES["split"] == "locked-evaluation"
    assert _CASES["synthetic_only"] is True
    case_ids = [case["id"] for case in _CASES["cases"]]
    assert len(case_ids) >= 4
    assert len(case_ids) == len(set(case_ids))


@pytest.mark.parametrize("case", _CASES["cases"], ids=lambda case: case["id"])
def test_locked_case_matches_findings_levels_and_evidence(case: dict[str, Any]) -> None:
    first = _evaluate(case)
    second = _evaluate(case)
    assert first.execution_id == second.execution_id
    assert first.request_id == second.request_id
    assert first.risk_level.value == case["expected_risk_level"]
    assert first.evidence_status == case["expected_evidence_status"]
    assert sorted(finding.code for finding in first.findings) == sorted(
        case["expected_finding_codes"]
    )
    assert first.advisory is True
    assert all(finding.evidence for finding in first.findings)
    assert all(finding.execution_id == first.execution_id for finding in first.findings)
    assert all(
        not any(word in finding.reason.lower() for word in ("fraud", "fraudulent"))
        for finding in first.findings
    )
    assert first.score == second.score
    assert first.findings == second.findings
