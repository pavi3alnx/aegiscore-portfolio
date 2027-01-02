"""Versioned synthetic scoring and response assembly for deterministic findings."""

from __future__ import annotations

from typing import Literal
from uuid import UUID

from app.risk.financial import RISK_RULESET_VERSION
from app.risk.models import RiskAnalysisResponse, RiskFinding, RiskLevel

RISK_SCORING_VERSION = "risk-score-v1"
RISK_EXECUTION_VERSION = f"{RISK_RULESET_VERSION}+{RISK_SCORING_VERSION}"

_POINTS = {
    RiskLevel.LOW: 10,
    RiskLevel.MEDIUM: 25,
    RiskLevel.HIGH: 55,
}
_HIGH_SCORE = 70
_MEDIUM_SCORE = 25


def build_risk_response(
    *,
    execution_id: UUID,
    request_id: UUID,
    request_version: int,
    findings: tuple[RiskFinding, ...],
    evidence_status: Literal["complete", "partial", "insufficient"],
) -> RiskAnalysisResponse:
    """Aggregate bounded rule findings; values are synthetic defaults, not odds."""

    codes = [finding.code for finding in findings]
    if len(codes) != len(set(codes)):
        raise ValueError("risk finding codes must be unique within one execution")
    if any(finding.execution_id != execution_id for finding in findings):
        raise ValueError("risk finding execution ID does not match response")

    score = min(100, sum(_POINTS[finding.level] for finding in findings))
    if any(finding.level is RiskLevel.HIGH for finding in findings):
        level = RiskLevel.HIGH
    elif score >= _HIGH_SCORE:
        level = RiskLevel.HIGH
    elif any(finding.level is RiskLevel.MEDIUM for finding in findings):
        level = RiskLevel.MEDIUM
    elif score >= _MEDIUM_SCORE:
        level = RiskLevel.MEDIUM
    else:
        level = RiskLevel.LOW

    return RiskAnalysisResponse(
        executionId=execution_id,
        requestId=request_id,
        requestVersion=request_version,
        rulesetVersion=RISK_EXECUTION_VERSION,
        riskLevel=level,
        score=score,
        evidenceStatus=evidence_status,
        advisory=True,
        findings=findings,
    )
