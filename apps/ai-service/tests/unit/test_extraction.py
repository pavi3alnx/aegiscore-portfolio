"""Deterministic extraction and conflict-preservation tests."""

from uuid import UUID

from app.conversations.extraction import StubExtractor
from app.conversations.models import (
    ClarificationAction,
    DraftFields,
    EvidenceRef,
    ExtractionRequest,
    FieldCandidate,
    FieldSlot,
    MessageRole,
    Provenance,
    SourceMessage,
)

RUN_ID = UUID("2655072c-c712-49e2-a829-19a115c0a1ca")
FIRST_ID = UUID("5fd09dd9-80de-41cb-9941-99d355dfdc01")
SECOND_ID = UUID("75e1d9d6-7061-47f6-bb18-e88403d43c0e")


def test_stub_extracts_only_explicit_supported_fields_deterministically() -> None:
    request = ExtractionRequest(
        run_id=RUN_ID,
        messages=(
            SourceMessage(
                message_id=FIRST_ID,
                role=MessageRole.USER,
                text=(
                    "EXPENSE category: software reason: because annual renewal "
                    "amount 45.00"
                ),
            ),
        ),
    )
    extractor = StubExtractor()

    first = extractor.extract(request)
    second = extractor.extract(request)

    assert first == second
    assert first.fields.type.selected is not None
    assert first.fields.type.selected.value.value == "EXPENSE"
    assert first.fields.category.selected is not None
    assert first.fields.category.selected.value == "software"
    assert first.fields.reason.selected is not None
    assert first.fields.reason.selected.value == "annual renewal"
    assert not first.fields.reason.has_conflict
    assert first.fields.amount.selected is not None
    assert first.fields.amount.selected.value == "45.00"
    assert first.next_action is ClarificationAction.SHOW_REVIEW


def test_unknown_facts_stay_missing_and_stub_asks_deterministic_question() -> None:
    result = StubExtractor().extract(
        ExtractionRequest(
            run_id=RUN_ID,
            messages=(
                SourceMessage(
                    message_id=FIRST_ID,
                    role=MessageRole.USER,
                    text="Please help with this.",
                ),
            ),
        )
    )

    assert result.fields.type.selected is None
    assert result.fields.amount.selected is None
    assert result.missing_fields
    assert result.next_action is ClarificationAction.ASK_CLARIFICATION
    assert result.clarification_question is not None


def test_conflicting_amounts_remain_unresolved_with_both_evidence_spans() -> None:
    result = StubExtractor().extract(
        ExtractionRequest(
            run_id=RUN_ID,
            messages=(
                SourceMessage(
                    message_id=FIRST_ID,
                    role=MessageRole.USER,
                    text="amount: 45.00",
                ),
                SourceMessage(
                    message_id=SECOND_ID,
                    role=MessageRole.USER,
                    text="amount: 75.00",
                ),
            ),
        )
    )

    assert result.fields.amount.conflict_is_unresolved
    assert result.fields.amount.selected is None
    assert [candidate.value for candidate in result.fields.amount.candidates] == [
        "45.00",
        "75.00",
    ]
    assert len(result.fields.amount.candidates[0].evidence) == 1
    assert len(result.fields.amount.candidates[1].evidence) == 1


def test_later_conflict_invalidates_prior_resolution() -> None:
    resolution = FieldCandidate[str](
        value="60.00",
        provenance=Provenance.DIRECT_USER_EDIT,
        edit_operation_id=UUID("f3866639-58e7-4a20-9d39-ccfb049502a3"),
    )
    current = DraftFields(
        amount=FieldSlot[str](
            candidates=(resolution,),
            conflict_resolution=resolution,
        )
    )
    result = StubExtractor().extract(
        ExtractionRequest(
            run_id=RUN_ID,
            messages=(
                SourceMessage(
                    message_id=FIRST_ID,
                    role=MessageRole.USER,
                    text="amount: 90.00",
                ),
            ),
            current_fields=current,
        )
    )

    assert result.fields.amount.has_conflict
    assert result.fields.amount.conflict_is_unresolved
    assert result.fields.amount.conflict_resolution is None


def test_evidence_offsets_point_to_exact_extracted_value() -> None:
    text = "please set amount: 25.50"
    result = StubExtractor().extract(
        ExtractionRequest(
            run_id=RUN_ID,
            messages=(
                SourceMessage(
                    message_id=FIRST_ID,
                    role=MessageRole.USER,
                    text=text,
                ),
            ),
        )
    )
    candidate = result.fields.amount.candidates[0]
    reference: EvidenceRef = candidate.evidence[0]

    assert text[reference.start_offset : reference.end_offset] == "25.50"


def test_assistant_text_cannot_become_requester_evidence() -> None:
    result = StubExtractor().extract(
        ExtractionRequest(
            run_id=RUN_ID,
            messages=(
                SourceMessage(
                    message_id=FIRST_ID,
                    role=MessageRole.ASSISTANT,
                    text="EXPENSE category: invented reason: invented amount: 999.00",
                ),
            ),
        )
    )

    assert not result.proposals
    assert result.fields.missing_fields()
