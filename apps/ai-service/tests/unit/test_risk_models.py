from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from uuid import uuid4

import pytest
from pydantic import ValidationError

from app.risk.models import (
    RiskEvidence,
    RiskEvidenceKind,
    RiskFinding,
    RiskLevel,
    RiskRequestContext,
)


def test_request_context_accepts_only_live_utc_express_projection() -> None:
    now = datetime.now(UTC)
    context = RiskRequestContext.model_validate_json(
        json.dumps(
            {
                "requestId": str(uuid4()),
                "requesterId": str(uuid4()),
                "requestVersion": 3,
                "status": "PENDING",
                "type": "EXPENSE",
                "category": "Travel",
                "reason": "Synthetic travel expense",
                "amount": "125.00",
                "submittedAt": now.isoformat(),
                "validUntil": (now + timedelta(seconds=10)).isoformat(),
            }
        )
    )
    assert context.amount == "125.00"
    with pytest.raises(ValidationError):
        RiskRequestContext.model_validate_json(
            json.dumps(
                {
                    "requestId": str(uuid4()),
                    "requesterId": str(uuid4()),
                    "requestVersion": 3,
                    "status": "PENDING",
                    "type": "EXPENSE",
                    "category": "Travel",
                    "reason": "Synthetic travel expense",
                    "amount": "125.00",
                    "submittedAt": now.isoformat(),
                    "validUntil": (now - timedelta(seconds=1)).isoformat(),
                    "requesterRole": "ADMIN",
                }
            )
        )


def test_policy_evidence_requires_a_complete_source_citation() -> None:
    now = datetime.now(UTC)
    with pytest.raises(ValidationError):
        RiskEvidence(
            kind=RiskEvidenceKind.POLICY_CHUNK,
            reference="chunk",
            observedAt=now,
        )


def test_finding_requires_evidence_and_execution_identity() -> None:
    now = datetime.now(UTC)
    execution_id = uuid4()
    evidence = RiskEvidence(
        kind=RiskEvidenceKind.REQUEST_FIELD,
        reference="amount",
        observedAt=now,
        value="125.00",
    )
    finding = RiskFinding(
        code="financial.amount.outlier",
        ruleVersion="risk-rules-v1",
        level=RiskLevel.MEDIUM,
        reason="Amount is outside the configured historical comparison range.",
        evidence=(evidence,),
        executionId=execution_id,
        observedAt=now,
    )
    assert finding.execution_id == execution_id
    with pytest.raises(ValidationError):
        RiskFinding(
            code="financial.amount.outlier",
            ruleVersion="risk-rules-v1",
            level=RiskLevel.MEDIUM,
            reason="There is no supporting evidence.",
            evidence=(),
            executionId=execution_id,
            observedAt=now,
        )
