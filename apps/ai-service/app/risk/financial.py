"""Pure deterministic financial indicators over authorized Express aggregates."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal, InvalidOperation
from uuid import UUID

from app.risk.models import (
    HistoricalAggregate,
    RiskEvidence,
    RiskEvidenceKind,
    RiskFinding,
    RiskLevel,
    RiskRequestContext,
)

RISK_RULESET_VERSION = "risk-rules-v1"


@dataclass(frozen=True)
class FinancialRuleConfig:
    """Synthetic-only defaults; production thresholds require owner approval."""

    minimum_history_count: int = 3
    relative_median_multiple: Decimal = Decimal("3")

    def __post_init__(self) -> None:
        if self.minimum_history_count < 3:
            raise ValueError("financial history minimum cannot be below three")
        if self.relative_median_multiple <= 1:
            raise ValueError("relative median multiple must be greater than one")


def evaluate_financial_indicators(
    context: RiskRequestContext,
    history: HistoricalAggregate | None,
    *,
    execution_id: UUID,
    observed_at: datetime,
    config: FinancialRuleConfig = FinancialRuleConfig(),
) -> tuple[RiskFinding, ...]:
    """Return a neutral relative outlier signal, never an intent conclusion."""

    if context.request_type != "EXPENSE" or history is None:
        return ()
    if history.comparable_amount_count < config.minimum_history_count:
        return ()
    if history.median_amount is None:
        return ()
    try:
        requested = Decimal(context.amount)
        median = Decimal(history.median_amount)
    except InvalidOperation:
        return ()
    if median <= 0 or requested < median * config.relative_median_multiple:
        return ()

    history_value = (
        f"same type/category sample={history.comparable_amount_count}; "
        f"median={history.median_amount}; lookback_days={history.lookback_days}"
    )
    evidence = (
        RiskEvidence(
            kind=RiskEvidenceKind.REQUEST_FIELD,
            reference="request.amount",
            observedAt=context.submitted_at,
            value=context.amount,
        ),
        RiskEvidence(
            kind=RiskEvidenceKind.HISTORY_AGGREGATE,
            reference=(
                f"requester-history:{history.lookback_days}d:"
                f"{history.window_start.isoformat()}:{history.window_end.isoformat()}"
            ),
            observedAt=history.window_end,
            value=history_value,
        ),
    )
    finding = RiskFinding(
        code="financial.amount.relative_outlier",
        ruleVersion=RISK_RULESET_VERSION,
        level=RiskLevel.MEDIUM,
        reason=(
            f"The submitted amount {context.amount} is at least "
            f"{config.relative_median_multiple} times the median "
            f"{history.median_amount} among {history.comparable_amount_count} "
            "earlier same-requester requests with the same type and exact "
            "category. Amount units and currency are unspecified; this is a "
            "relative indicator only and does not imply misconduct."
        ),
        evidence=evidence,
        executionId=execution_id,
        observedAt=observed_at,
    )
    return (finding,)
