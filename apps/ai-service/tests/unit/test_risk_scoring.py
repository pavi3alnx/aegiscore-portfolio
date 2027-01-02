from __future__ import annotations

from datetime import UTC, datetime
from uuid import UUID, uuid4

import pytest

from app.risk.models import RiskEvidence, RiskEvidenceKind, RiskFinding, RiskLevel
from app.risk.scoring import RISK_EXECUTION_VERSION, build_risk_response


def _finding(level: RiskLevel, execution_id: UUID, suffix: int = 0) -> RiskFinding:
    now = datetime.now(UTC)
    return RiskFinding(
        code=f"test.{level.value.lower()}.finding.{suffix}",
        ruleVersion="risk-rules-v1",
        level=level,
        reason="Synthetic, deterministic test finding.",
        evidence=(
            RiskEvidence(
                kind=RiskEvidenceKind.REQUEST_FIELD,
                reference="request.status",
                observedAt=now,
                value="PENDING",
            ),
        ),
        executionId=execution_id,
        observedAt=now,
    )


def test_score_is_stable_versioned_and_advisory() -> None:
    execution_id = uuid4()
    request_id = uuid4()
    findings = (
        _finding(RiskLevel.LOW, execution_id),
        _finding(RiskLevel.MEDIUM, execution_id),
    )
    first = build_risk_response(
        execution_id=execution_id,
        request_id=request_id,
        request_version=2,
        findings=findings,
        evidence_status="complete",
    )
    second = build_risk_response(
        execution_id=execution_id,
        request_id=request_id,
        request_version=2,
        findings=findings,
        evidence_status="complete",
    )
    assert first == second
    assert first.ruleset_version == RISK_EXECUTION_VERSION
    assert first.score == 35
    assert first.risk_level is RiskLevel.MEDIUM
    assert first.advisory is True


def test_empty_insufficient_evidence_is_not_a_clearance_signal() -> None:
    response = build_risk_response(
        execution_id=uuid4(),
        request_id=uuid4(),
        request_version=1,
        findings=(),
        evidence_status="insufficient",
    )
    assert response.score == 0
    assert response.risk_level is RiskLevel.LOW
    assert response.evidence_status == "insufficient"
    assert response.findings == ()


def test_high_findings_and_saturation_never_reduce_severity() -> None:
    execution_id = uuid4()
    findings = (
        _finding(RiskLevel.HIGH, execution_id, 1),
        _finding(RiskLevel.HIGH, execution_id, 2),
    )
    response = build_risk_response(
        execution_id=execution_id,
        request_id=uuid4(),
        request_version=1,
        findings=findings,
        evidence_status="partial",
    )
    assert response.score == 100
    assert response.risk_level is RiskLevel.HIGH


def test_duplicate_codes_and_wrong_execution_are_rejected() -> None:
    execution_id = uuid4()
    finding = _finding(RiskLevel.LOW, execution_id)
    with pytest.raises(ValueError, match="codes must be unique"):
        build_risk_response(
            execution_id=execution_id,
            request_id=uuid4(),
            request_version=1,
            findings=(finding, finding),
            evidence_status="complete",
        )
    with pytest.raises(ValueError, match="execution ID"):
        build_risk_response(
            execution_id=uuid4(),
            request_id=uuid4(),
            request_version=1,
            findings=(finding,),
            evidence_status="complete",
        )
