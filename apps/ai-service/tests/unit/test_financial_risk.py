from __future__ import annotations

from datetime import UTC, datetime, timedelta
from decimal import Decimal
from uuid import uuid4

import pytest

from app.risk.financial import FinancialRuleConfig, evaluate_financial_indicators
from app.risk.models import HistoricalAggregate, RiskLevel, RiskRequestContext


def _context(
    *, request_type: str = "EXPENSE", amount: str = "300"
) -> RiskRequestContext:
    now = datetime.now(UTC)
    return RiskRequestContext.model_validate(
        {
            "requestId": uuid4(),
            "requesterId": uuid4(),
            "requestVersion": 1,
            "status": "PENDING",
            "type": request_type,
            "category": "Synthetic Travel",
            "reason": "Synthetic conference travel request",
            "amount": amount,
            "submittedAt": now,
            "validUntil": now + timedelta(seconds=10),
        }
    )


def _history(*, count: int = 4, median: str | None = "100") -> HistoricalAggregate:
    now = datetime.now(UTC)
    return HistoricalAggregate.model_validate(
        {
            "lookbackDays": 365,
            "sampleCount": count,
            "comparableAmountCount": count,
            "sameAmountCount": 0,
            "exactReasonMatchCount": 0,
            "sampleTruncated": False,
            "medianAmount": median,
            "maximumAmount": "250",
            "windowStart": now - timedelta(days=365),
            "windowEnd": now,
        }
    )


def test_relative_outlier_is_evidence_backed_and_neutral() -> None:
    context = _context()
    execution_id = uuid4()
    at = datetime.now(UTC)
    findings = evaluate_financial_indicators(
        context, _history(), execution_id=execution_id, observed_at=at
    )
    assert len(findings) == 1
    finding = findings[0]
    assert finding.level is RiskLevel.MEDIUM
    assert finding.execution_id == execution_id
    assert finding.observed_at == at
    assert {item.kind.value for item in finding.evidence} == {
        "REQUEST_FIELD",
        "HISTORY_AGGREGATE",
    }
    assert "does not imply misconduct" in finding.reason
    assert "currency are unspecified" in finding.reason


@pytest.mark.parametrize(
    ("request_type", "amount", "history", "expected"),
    [
        ("ACCESS", "300", _history(), 0),
        ("EXPENSE", "299.99", _history(), 0),
        ("EXPENSE", "300", _history(count=2), 0),
        ("EXPENSE", "300", _history(median=None), 0),
        ("EXPENSE", "300", None, 0),
        ("EXPENSE", "300", _history(count=3), 1),
    ],
)
def test_rule_fails_closed_for_incomparable_or_insufficient_history(
    request_type: str,
    amount: str,
    history: HistoricalAggregate | None,
    expected: int,
) -> None:
    findings = evaluate_financial_indicators(
        _context(request_type=request_type, amount=amount),
        history,
        execution_id=uuid4(),
        observed_at=datetime.now(UTC),
    )
    assert len(findings) == expected


def test_rule_is_reproducible_for_identical_authorized_inputs() -> None:
    context = _context()
    history = _history()
    execution_id = uuid4()
    at = datetime.now(UTC)
    first = evaluate_financial_indicators(
        context, history, execution_id=execution_id, observed_at=at
    )
    second = evaluate_financial_indicators(
        context, history, execution_id=execution_id, observed_at=at
    )
    assert first == second


def test_financial_rule_config_rejects_weak_sample_or_non_outlier_ratio() -> None:
    with pytest.raises(ValueError):
        FinancialRuleConfig(minimum_history_count=2)
    with pytest.raises(ValueError):
        FinancialRuleConfig(relative_median_multiple=Decimal("1"))
