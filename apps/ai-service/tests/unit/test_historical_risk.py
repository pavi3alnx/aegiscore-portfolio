from __future__ import annotations

from datetime import UTC, datetime, timedelta
from uuid import uuid4

from app.risk.history import evaluate_historical_patterns
from app.risk.models import HistoricalAggregate, RiskLevel


def _history(*, same_amount: int = 0, same_reason: int = 0) -> HistoricalAggregate:
    now = datetime.now(UTC)
    return HistoricalAggregate.model_validate(
        {
            "lookbackDays": 365,
            "sampleCount": 5,
            "comparableAmountCount": 5,
            "sameAmountCount": same_amount,
            "exactReasonMatchCount": same_reason,
            "sampleTruncated": False,
            "medianAmount": "100.00",
            "maximumAmount": "250.00",
            "windowStart": now - timedelta(days=365),
            "windowEnd": now,
        }
    )


def test_repeated_amount_is_low_and_does_not_claim_duplicate() -> None:
    execution_id = uuid4()
    at = datetime.now(UTC)
    finding = evaluate_historical_patterns(
        _history(same_amount=1), execution_id=execution_id, observed_at=at
    )[0]
    assert finding.level is RiskLevel.LOW
    assert finding.execution_id == execution_id
    assert finding.observed_at == at
    assert "not a duplicate decision" in finding.reason
    assert finding.evidence[0].value == (
        "same_amount_count=1; sample_count=5; sample_truncated=false"
    )


def test_combined_amount_and_reason_match_is_a_neutral_possible_pattern() -> None:
    finding = evaluate_historical_patterns(
        _history(same_amount=2, same_reason=1),
        execution_id=uuid4(),
        observed_at=datetime.now(UTC),
    )[0]
    assert finding.code == "history.possible_duplicate_pattern"
    assert finding.level is RiskLevel.MEDIUM
    assert len(finding.evidence) == 2
    assert all(
        "Synthetic travel request" not in str(item.value) for item in finding.evidence
    )


def test_exact_reason_match_does_not_disclose_prior_reason_text() -> None:
    finding = evaluate_historical_patterns(
        _history(same_reason=1),
        execution_id=uuid4(),
        observed_at=datetime.now(UTC),
    )[0]
    assert finding.code == "history.repeated_reason_pattern"
    assert "Historical reason text" in finding.reason
    assert all(
        item.value is None or "Synthetic" not in item.value for item in finding.evidence
    )


def test_no_historical_matches_produces_no_finding() -> None:
    assert (
        evaluate_historical_patterns(
            _history(), execution_id=uuid4(), observed_at=datetime.now(UTC)
        )
        == ()
    )
