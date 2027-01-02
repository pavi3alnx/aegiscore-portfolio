from __future__ import annotations

from datetime import UTC, datetime, timedelta
from uuid import uuid4

import pytest

from app.policies.retrieval import EvidenceCitation, RetrievalResult, RetrievalStatus
from app.risk.models import RiskLevel, RiskRequestContext
from app.risk.policy import evaluate_policy_deviations, parse_explicit_policy_rule


def _context(
    *, request_type: str = "EXPENSE", amount: str = "150"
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
            "reason": "Synthetic travel request",
            "amount": amount,
            "submittedAt": now,
            "validUntil": now + timedelta(seconds=10),
        }
    )


def _citation(text: str, *, authoritative: bool = True) -> EvidenceCitation:
    return EvidenceCitation(
        policy_document_id=uuid4(),
        document_name="synthetic-policy.txt",
        policy_version_id=uuid4(),
        policy_version=1,
        source_sha256="a" * 64,
        chunk_id=uuid4(),
        chunk_sha256="b" * 64,
        section_path="Limits",
        page_start=1,
        page_end=1,
        source_start=None,
        source_end=None,
        authoritative=authoritative,
        text=text,
    )


def _rule(limit: str, request_type: str = "EXPENSE") -> str:
    return (
        f"AegisCore-Risk-Rule/1; type={request_type}; amount-max={limit}; "
        "amount-unit=request-payload-unit"
    )


def test_policy_rule_parser_accepts_only_the_exact_supported_grammar() -> None:
    assert parse_explicit_policy_rule(_citation(_rule("100.00"))) is not None
    assert parse_explicit_policy_rule(_citation("Maximum amount is 100.00")) is None
    assert (
        parse_explicit_policy_rule(_citation(_rule("100.00"), authoritative=False))
        is None
    )
    assert (
        parse_explicit_policy_rule(_citation(_rule("100.00") + "\n" + _rule("200.00")))
        is None
    )


def test_amount_limit_finding_cites_request_amount_and_exact_policy_line() -> None:
    context = _context(amount="150")
    citation = _citation(_rule("100"))
    execution_id = uuid4()
    at = datetime.now(UTC)
    findings = evaluate_policy_deviations(
        context,
        RetrievalResult(RetrievalStatus.SUPPORTED, (citation,)),
        execution_id=execution_id,
        observed_at=at,
    )
    assert len(findings) == 1
    finding = findings[0]
    assert finding.code == "policy.amount.explicit_limit_exceeded"
    assert finding.level is RiskLevel.MEDIUM
    assert finding.execution_id == execution_id
    assert [item.value for item in finding.evidence] == ["150", _rule("100")]
    assert finding.evidence[1].chunk_id == citation.chunk_id


def test_policy_rule_evaluation_skips_nonmatching_or_unstructured_evidence() -> None:
    context = _context(amount="150")
    unrelated = _citation(_rule("100", "ACCESS"))
    prose = _citation("Expenses above 100 may require further review.")
    result = RetrievalResult(RetrievalStatus.SUPPORTED, (unrelated, prose))
    assert (
        evaluate_policy_deviations(
            context,
            result,
            execution_id=uuid4(),
            observed_at=datetime.now(UTC),
        )
        == ()
    )


def test_conflicting_policy_evidence_is_reported_without_selecting_a_limit() -> None:
    citations = (_citation(_rule("100")), _citation(_rule("200")))
    finding = evaluate_policy_deviations(
        _context(),
        RetrievalResult(RetrievalStatus.CONFLICTING_SOURCES, citations),
        execution_id=uuid4(),
        observed_at=datetime.now(UTC),
    )[0]
    assert finding.code == "policy.authoritative_sources.conflict"
    assert len(finding.evidence) == 2
    assert "human review is required" in finding.reason


def test_insufficient_evidence_has_no_policy_finding() -> None:
    assert (
        evaluate_policy_deviations(
            _context(),
            RetrievalResult(RetrievalStatus.INSUFFICIENT_EVIDENCE, ()),
            execution_id=uuid4(),
            observed_at=datetime.now(UTC),
        )
        == ()
    )


def test_invalid_retrieval_result_fails_closed() -> None:
    with pytest.raises(ValueError):
        evaluate_policy_deviations(
            _context(),
            RetrievalResult(
                RetrievalStatus.CONFLICTING_SOURCES, (_citation(_rule("100")),)
            ),
            execution_id=uuid4(),
            observed_at=datetime.now(UTC),
        )
