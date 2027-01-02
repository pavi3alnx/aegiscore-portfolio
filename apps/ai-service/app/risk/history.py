"""Deterministic patterns over Express-authorized aggregate history only."""

from __future__ import annotations

from datetime import datetime
from uuid import UUID

from app.risk.financial import RISK_RULESET_VERSION
from app.risk.models import (
    HistoricalAggregate,
    RiskEvidence,
    RiskEvidenceKind,
    RiskFinding,
    RiskLevel,
)


def _aggregate_evidence(
    history: HistoricalAggregate,
    *,
    field_name: str,
    value: int,
) -> RiskEvidence:
    return RiskEvidence(
        kind=RiskEvidenceKind.HISTORY_AGGREGATE,
        reference=(
            f"requester-history:{history.lookback_days}d:"
            f"{history.window_start.isoformat()}:{history.window_end.isoformat()}"
        ),
        observedAt=history.window_end,
        value=(
            f"{field_name}={value}; sample_count={history.sample_count}; "
            f"sample_truncated={str(history.sample_truncated).lower()}"
        ),
    )


def evaluate_historical_patterns(
    history: HistoricalAggregate,
    *,
    execution_id: UUID,
    observed_at: datetime,
) -> tuple[RiskFinding, ...]:
    """Return bounded repeat-pattern indicators without disclosing history rows."""

    if history.sample_count == 0:
        return ()
    repeated_amount = history.same_amount_count > 0
    repeated_reason = history.exact_reason_match_count > 0
    if not repeated_amount and not repeated_reason:
        return ()

    findings: list[RiskFinding] = []
    if repeated_amount and repeated_reason:
        findings.append(
            RiskFinding(
                code="history.possible_duplicate_pattern",
                ruleVersion=RISK_RULESET_VERSION,
                level=RiskLevel.MEDIUM,
                reason=(
                    "The authorized same-category history contains an exact "
                    "amount match and a normalized reason match. This may be "
                    "a repeated pattern; it does not establish a duplicate or "
                    "improper request."
                ),
                evidence=(
                    _aggregate_evidence(
                        history,
                        field_name="same_amount_count",
                        value=history.same_amount_count,
                    ),
                    _aggregate_evidence(
                        history,
                        field_name="exact_reason_match_count",
                        value=history.exact_reason_match_count,
                    ),
                ),
                executionId=execution_id,
                observedAt=observed_at,
            )
        )
    elif repeated_amount:
        findings.append(
            RiskFinding(
                code="history.repeated_amount_pattern",
                ruleVersion=RISK_RULESET_VERSION,
                level=RiskLevel.LOW,
                reason=(
                    "The submitted amount matches one or more earlier requests "
                    "in the same requester, type, and exact category scope. "
                    "This is a pattern indicator, not a duplicate decision."
                ),
                evidence=(
                    _aggregate_evidence(
                        history,
                        field_name="same_amount_count",
                        value=history.same_amount_count,
                    ),
                ),
                executionId=execution_id,
                observedAt=observed_at,
            )
        )
    else:
        findings.append(
            RiskFinding(
                code="history.repeated_reason_pattern",
                ruleVersion=RISK_RULESET_VERSION,
                level=RiskLevel.LOW,
                reason=(
                    "A normalized reason match exists in the same requester, "
                    "type, and exact category scope. Historical reason text "
                    "is not included in this finding."
                ),
                evidence=(
                    _aggregate_evidence(
                        history,
                        field_name="exact_reason_match_count",
                        value=history.exact_reason_match_count,
                    ),
                ),
                executionId=execution_id,
                observedAt=observed_at,
            )
        )
    return tuple(findings)
