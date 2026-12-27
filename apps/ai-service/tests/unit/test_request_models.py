"""Strict request model, evidence, conflict, and payload tests."""

from uuid import UUID

import pytest
from pydantic import ValidationError

from app.conversations.models import (
    DraftFields,
    EvidenceRef,
    FieldCandidate,
    FieldName,
    FieldSlot,
    MessageRole,
    Provenance,
    RequestType,
    SourceMessage,
)
from app.conversations.validation import (
    DraftValidationError,
    resolve_field,
    to_express_submission,
    validate_amount,
    verify_candidate_evidence,
    verify_evidence,
)

MESSAGE_ID = UUID("5fd09dd9-80de-41cb-9941-99d355dfdc01")
EDIT_ID = UUID("f3866639-58e7-4a20-9d39-ccfb049502a3")


def extracted[T](value: T, text: str, start: int = 0) -> FieldCandidate[T]:
    return FieldCandidate(
        value=value,
        provenance=Provenance.MODEL_EXTRACTION,
        evidence=(
            EvidenceRef(
                message_id=MESSAGE_ID,
                start_offset=start,
                end_offset=start + len(text),
            ),
        ),
    )


def test_extra_fields_are_rejected() -> None:
    with pytest.raises(ValidationError):
        DraftFields.model_validate({"type": {"unexpected": "EXPENSE"}})


@pytest.mark.parametrize("value", ["1", "0.01", "10000.00", "9999999999999999.99"])
def test_existing_amount_grammar_accepts_positive_decimal_strings(value: str) -> None:
    assert validate_amount(value) == value


@pytest.mark.parametrize(
    "value", ["0", "0.00", "01.00", "1.234", "-1", "1e2", "10000000000000000"]
)
def test_amount_grammar_rejects_invalid_values(value: str) -> None:
    with pytest.raises(DraftValidationError):
        validate_amount(value)


def test_evidence_is_checked_against_exact_canonical_message_span() -> None:
    evidence = EvidenceRef(message_id=MESSAGE_ID, start_offset=2, end_offset=8)

    assert verify_evidence(evidence, {MESSAGE_ID: "x amount 2"}) == "amount"
    with pytest.raises(DraftValidationError):
        verify_evidence(evidence, {MESSAGE_ID: "short"})
    with pytest.raises(DraftValidationError):
        verify_evidence(evidence, {})


def test_evidence_ranges_cannot_be_empty() -> None:
    with pytest.raises(ValidationError):
        EvidenceRef(message_id=MESSAGE_ID, start_offset=3, end_offset=3)


def test_candidate_value_must_match_cited_source_span() -> None:
    candidate = extracted("44.00", "45.00")

    with pytest.raises(DraftValidationError):
        verify_candidate_evidence(
            FieldName.AMOUNT,
            candidate,
            {
                MESSAGE_ID: SourceMessage(
                    message_id=MESSAGE_ID,
                    role=MessageRole.USER,
                    text="45.00",
                )
            },
        )


def test_assistant_messages_cannot_support_candidate_evidence() -> None:
    candidate = extracted("45.00", "45.00")

    with pytest.raises(DraftValidationError):
        verify_candidate_evidence(
            FieldName.AMOUNT,
            candidate,
            {
                MESSAGE_ID: SourceMessage(
                    message_id=MESSAGE_ID,
                    role=MessageRole.ASSISTANT,
                    text="45.00",
                )
            },
        )


def test_conflicting_candidates_are_preserved_and_block_selection() -> None:
    first = extracted("120", "120")
    second = FieldCandidate(
        value="240",
        provenance=Provenance.MODEL_EXTRACTION,
        evidence=(EvidenceRef(message_id=MESSAGE_ID, start_offset=5, end_offset=8),),
    )
    slot = FieldSlot[str](candidates=(first, second))

    assert slot.has_conflict
    assert slot.conflict_is_unresolved
    assert slot.selected is None
    assert len(slot.candidates) == 2


def test_direct_edit_resolves_without_discarding_evidence() -> None:
    first = extracted("120", "120")
    second = FieldCandidate(
        value="240",
        provenance=Provenance.MODEL_EXTRACTION,
        evidence=(EvidenceRef(message_id=MESSAGE_ID, start_offset=5, end_offset=8),),
    )
    unresolved = FieldSlot[str](candidates=(first, second))
    resolved = resolve_field(unresolved, "180", EDIT_ID)

    assert len(resolved.candidates) == 3
    assert resolved.has_conflict
    assert not resolved.conflict_is_unresolved
    assert resolved.selected is not None
    assert resolved.selected.value == "180"
    assert resolved.selected.provenance is Provenance.DIRECT_USER_EDIT


def test_request_type_is_limited_to_existing_enum() -> None:
    assert RequestType("EXPENSE") is RequestType.EXPENSE
    with pytest.raises(ValueError):
        RequestType("OTHER")  # type: ignore[arg-type]


def test_submission_mapping_has_exactly_the_existing_four_fields() -> None:
    fields = DraftFields(
        type=FieldSlot[RequestType](
            candidates=(extracted(RequestType.EXPENSE, "EXPENSE"),)
        ),
        category=FieldSlot[str](candidates=(extracted("Software", "Software"),)),
        reason=FieldSlot[str](candidates=(extracted("Need access", "Need access"),)),
        amount=FieldSlot[str](candidates=(extracted("45.00", "45.00"),)),
    )

    payload = to_express_submission(fields).model_dump(mode="json")

    assert payload == {
        "type": "EXPENSE",
        "category": "Software",
        "reason": "Need access",
        "amount": "45.00",
    }
    with pytest.raises(ValidationError):
        type(to_express_submission(fields)).model_validate(
            {**payload, "currency": "LKR"}
        )


def test_missing_or_unresolved_fields_cannot_be_submitted() -> None:
    with pytest.raises(DraftValidationError):
        to_express_submission(DraftFields())


def test_field_names_remain_the_existing_contract() -> None:
    assert tuple(name.value for name in FieldName) == (
        "type",
        "category",
        "reason",
        "amount",
    )
