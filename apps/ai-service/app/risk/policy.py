"""Deterministic policy rule evaluation over Phase 3 exact citations."""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal
from uuid import UUID

from app.policies.retrieval import EvidenceCitation, RetrievalResult, RetrievalStatus
from app.risk.financial import RISK_RULESET_VERSION
from app.risk.models import (
    RiskEvidence,
    RiskEvidenceKind,
    RiskFinding,
    RiskLevel,
    RiskRequestContext,
)

_RULE = re.compile(
    r"^AegisCore-Risk-Rule/1; type=(EXPENSE|ACCESS); "
    r"amount-max=(0|[1-9]\d{0,15}(?:\.\d{1,2})?); "
    r"amount-unit=request-payload-unit$"
)


@dataclass(frozen=True)
class ParsedPolicyRule:
    request_type: str
    maximum_amount: Decimal
    exact_line: str


def parse_explicit_policy_rule(citation: EvidenceCitation) -> ParsedPolicyRule | None:
    """Accept only one exact, reviewed, authoritative rule line per citation."""

    if not citation.authoritative:
        return None
    matches = [
        match
        for line in citation.text.splitlines()
        if (match := _RULE.fullmatch(line.strip())) is not None
    ]
    if len(matches) != 1:
        return None
    match = matches[0]
    return ParsedPolicyRule(
        request_type=match.group(1),
        maximum_amount=Decimal(match.group(2)),
        exact_line=match.group(0),
    )


def _citation_evidence(
    citation: EvidenceCitation,
    *,
    observed_at: datetime,
    exact_value: str | None = None,
    kind: RiskEvidenceKind = RiskEvidenceKind.POLICY_CHUNK,
) -> RiskEvidence:
    return RiskEvidence(
        kind=kind,
        reference=f"policy-chunk:{citation.chunk_id}",
        observedAt=observed_at,
        value=exact_value,
        policyDocumentId=citation.policy_document_id,
        policyVersionId=citation.policy_version_id,
        policyVersion=citation.policy_version,
        sourceSha256=citation.source_sha256,
        chunkId=citation.chunk_id,
        chunkSha256=citation.chunk_sha256,
        section=citation.section_path,
        pageStart=citation.page_start,
        pageEnd=citation.page_end,
    )


def evaluate_policy_deviations(
    context: RiskRequestContext,
    result: RetrievalResult,
    *,
    execution_id: UUID,
    observed_at: datetime,
) -> tuple[RiskFinding, ...]:
    """Evaluate exact, scoped Phase 3 citations; ignore unstructured prose."""

    if result.status is RetrievalStatus.INSUFFICIENT_EVIDENCE:
        if result.citations:
            raise ValueError("insufficient retrieval must not carry citations")
        return ()
    if not result.citations:
        raise ValueError("supported or conflicting retrieval requires citations")
    if any(
        not citation.authoritative
        or not citation.document_name.strip()
        or not citation.section_path.strip()
        or not citation.text.strip()
        or not re.fullmatch(r"[a-f0-9]{64}", citation.source_sha256)
        or not re.fullmatch(r"[a-f0-9]{64}", citation.chunk_sha256)
        for citation in result.citations
    ):
        raise ValueError("policy retrieval returned invalid or unauthorized evidence")

    if result.status is RetrievalStatus.CONFLICTING_SOURCES:
        if len(result.citations) < 2:
            raise ValueError("policy conflict requires both cited sources")
        return (
            RiskFinding(
                code="policy.authoritative_sources.conflict",
                ruleVersion=RISK_RULESET_VERSION,
                level=RiskLevel.MEDIUM,
                reason=(
                    "Phase 3 retrieval returned competing authoritative policy "
                    "evidence. The available citations do not establish which "
                    "source controls; human review is required."
                ),
                evidence=tuple(
                    _citation_evidence(
                        citation,
                        observed_at=observed_at,
                        kind=RiskEvidenceKind.POLICY_CONFLICT,
                    )
                    for citation in result.citations[:8]
                ),
                executionId=execution_id,
                observedAt=observed_at,
            ),
        )

    parsed = [
        (citation, rule)
        for citation in result.citations
        if (rule := parse_explicit_policy_rule(citation)) is not None
        and rule.request_type == context.request_type
    ]
    distinct_limits = {rule.maximum_amount for _, rule in parsed}
    if len(distinct_limits) > 1:
        evidence = tuple(
            _citation_evidence(
                citation,
                observed_at=observed_at,
                exact_value=rule.exact_line,
                kind=RiskEvidenceKind.POLICY_CONFLICT,
            )
            for citation, rule in parsed[:8]
        )
        return (
            RiskFinding(
                code="policy.explicit_rules.conflict",
                ruleVersion=RISK_RULESET_VERSION,
                level=RiskLevel.MEDIUM,
                reason=(
                    "Retrieved authoritative citations contain different "
                    "machine-readable amount limits for the same request "
                    "type. No limit was selected automatically."
                ),
                evidence=evidence,
                executionId=execution_id,
                observedAt=observed_at,
            ),
        )
    if not parsed:
        return ()

    maximum = parsed[0][1].maximum_amount
    requested = Decimal(context.amount)
    if requested <= maximum:
        return ()
    return (
        RiskFinding(
            code="policy.amount.explicit_limit_exceeded",
            ruleVersion=RISK_RULESET_VERSION,
            level=RiskLevel.MEDIUM,
            reason=(
                f"The submitted amount {context.amount} exceeds the explicit "
                f"retrieved policy limit {maximum}. The comparison uses the "
                "policy's declared request-payload unit; this is advisory and "
                "does not decide the request."
            ),
            evidence=(
                RiskEvidence(
                    kind=RiskEvidenceKind.REQUEST_FIELD,
                    reference="request.amount",
                    observedAt=context.submitted_at,
                    value=context.amount,
                ),
                *(
                    _citation_evidence(
                        citation,
                        observed_at=observed_at,
                        exact_value=rule.exact_line,
                    )
                    for citation, rule in parsed[:7]
                ),
            ),
            executionId=execution_id,
            observedAt=observed_at,
        ),
    )
