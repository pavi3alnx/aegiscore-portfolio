"""Deterministic provider-free extraction used for synthetic Phase 2 work."""

from __future__ import annotations

import re

from app.conversations.models import (
    ClarificationAction,
    EvidenceRef,
    ExtractionRequest,
    ExtractionResult,
    FieldCandidate,
    FieldName,
    FieldProposal,
    MessageRole,
    Provenance,
    RequestType,
)
from app.conversations.validation import (
    add_model_candidates,
    validate_amount,
    verify_candidate_evidence,
)

_TYPE = re.compile(r"(?<![\w])(?P<value>expense|access)(?![\w])", re.IGNORECASE)
_CATEGORY = re.compile(
    r"\bcategory\s*(?:is|:|=)\s*(?P<value>.*?)(?=\s+\b"
    r"(?:reason|because|amount|cost|price|budget|spending?)\b|[.!?\n,;]|$)",
    re.IGNORECASE,
)
_REASON = re.compile(
    r"\b(?:reason\s*(?:is|:|=)|because)\s*(?:because\s+)?"
    r"(?P<value>.*?)(?=\s+\b"
    r"(?:amount|cost|price|budget|spending?)\b|[.!?\n]|$)",
    re.IGNORECASE,
)
_AMOUNT = re.compile(
    r"\b(?:amount|cost|price|budget|spend(?:ing)?)\s*"
    r"(?:is|of|:|=)?\s*(?P<value>(?:0|[1-9]\d{0,15})(?:\.\d{1,2})?)"
    r"(?![\d.])",
    re.IGNORECASE,
)
_PATTERNS: tuple[tuple[FieldName, re.Pattern[str]], ...] = (
    (FieldName.TYPE, _TYPE),
    (FieldName.CATEGORY, _CATEGORY),
    (FieldName.REASON, _REASON),
    (FieldName.AMOUNT, _AMOUNT),
)

_QUESTION = {
    FieldName.TYPE: "Is this an EXPENSE or ACCESS request?",
    FieldName.CATEGORY: "What category should I use?",
    FieldName.REASON: "What is the reason for this request?",
    FieldName.AMOUNT: "What positive amount should I use?",
}


class StubExtractor:
    """Extract only explicit labeled facts; never infers currency or defaults."""

    def extract(self, request: ExtractionRequest) -> ExtractionResult:
        proposals: list[FieldProposal] = []
        canonical = {message.message_id: message for message in request.messages}
        for message in request.messages:
            if message.role is not MessageRole.USER:
                continue
            for field_name, pattern in _PATTERNS:
                for match in pattern.finditer(message.text):
                    if field_name is FieldName.TYPE:
                        value = match.group("value").upper()
                    else:
                        value = match.group("value").strip()
                    if not value:
                        continue
                    if field_name is FieldName.CATEGORY and len(value) > 100:
                        continue
                    if field_name is FieldName.REASON and len(value) > 2000:
                        continue
                    if field_name is FieldName.AMOUNT:
                        try:
                            validate_amount(value)
                        except ValueError:
                            continue
                    start, end = match.span("value")
                    evidence = EvidenceRef(
                        message_id=message.message_id,
                        start_offset=start,
                        end_offset=end,
                    )
                    proposals.append(
                        FieldProposal(field=field_name, value=value, evidence=evidence)
                    )

        additions: dict[FieldName, tuple[FieldCandidate[object], ...]] = {}
        for field_name in FieldName:
            matching = tuple(
                proposal for proposal in proposals if proposal.field is field_name
            )
            if not matching:
                continue
            candidates: list[FieldCandidate[object]] = []
            for proposal in matching:
                candidate_value: object = proposal.value
                if field_name is FieldName.TYPE:
                    candidate_value = RequestType(proposal.value)
                candidate = FieldCandidate[object](
                    value=candidate_value,
                    provenance=Provenance.MODEL_EXTRACTION,
                    evidence=(proposal.evidence,),
                )
                verify_candidate_evidence(field_name, candidate, canonical)
                candidates.append(candidate)
            additions[field_name] = tuple(candidates)

        fields = add_model_candidates(request.current_fields, additions)
        missing = fields.missing_fields()
        conflicts = fields.conflicting_fields()
        needs_question = bool(missing or conflicts)
        question_field = (
            conflicts[0] if conflicts else (missing[0] if missing else None)
        )
        return ExtractionResult(
            run_id=request.run_id,
            proposals=tuple(proposals),
            fields=fields,
            missing_fields=missing,
            conflicting_fields=conflicts,
            next_action=(
                ClarificationAction.ASK_CLARIFICATION
                if needs_question
                else ClarificationAction.SHOW_REVIEW
            ),
            clarification_question=(
                _QUESTION[question_field] if question_field is not None else None
            ),
        )
