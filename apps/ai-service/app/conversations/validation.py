"""Deterministic field and evidence validation for request drafts."""

from __future__ import annotations

import re
from collections.abc import Mapping
from uuid import UUID

from app.conversations.models import (
    DraftFields,
    EvidenceRef,
    ExpressSubmission,
    FieldCandidate,
    FieldName,
    FieldSlot,
    MessageRole,
    Provenance,
    RequestType,
    SourceMessage,
)

AMOUNT_PATTERN = re.compile(r"^(0|[1-9]\d{0,15})(\.\d{1,2})?$")


class DraftValidationError(ValueError):
    """A safe domain validation error without provider or user text."""


def validate_text(value: str, field: FieldName, maximum: int) -> str:
    trimmed = value.strip()
    if (
        not trimmed
        or len(trimmed) > maximum
        or not any(char.isalnum() for char in trimmed)
    ):
        raise DraftValidationError(f"{field.value} is invalid")
    return trimmed


def validate_amount(value: str) -> str:
    if not AMOUNT_PATTERN.fullmatch(value):
        raise DraftValidationError("amount is invalid")
    whole, _, fraction = value.partition(".")
    if int(whole) == 0 and (not fraction or int(fraction) == 0):
        raise DraftValidationError("amount must be positive")
    return value


def verify_evidence(
    evidence: EvidenceRef, canonical_messages: Mapping[UUID, str]
) -> str:
    """Return the exact referenced span or reject missing/out-of-range evidence."""

    source = canonical_messages.get(evidence.message_id)
    if source is None or evidence.end_offset > len(source):
        raise DraftValidationError("evidence reference is invalid")
    span = source[evidence.start_offset : evidence.end_offset]
    if not span:
        raise DraftValidationError("evidence reference is empty")
    return span


def verify_candidate_evidence[T](
    field: FieldName,
    candidate: FieldCandidate[T],
    canonical_messages: Mapping[UUID, SourceMessage],
) -> None:
    """Require a candidate value to match every exact cited source span."""

    for evidence in candidate.evidence:
        source = canonical_messages.get(evidence.message_id)
        if source is None or source.role is not MessageRole.USER:
            raise DraftValidationError("evidence source is not a user message")
        span = verify_evidence(evidence, {source.message_id: source.text}).strip()
        if field is FieldName.TYPE:
            matches = isinstance(candidate.value, RequestType) and (
                span.casefold() == candidate.value.value.casefold()
            )
        else:
            matches = isinstance(candidate.value, str) and span == candidate.value
        if not matches:
            raise DraftValidationError("evidence does not support the candidate value")


def add_model_candidates(
    current: DraftFields,
    additions: Mapping[FieldName, tuple[FieldCandidate[object], ...]],
) -> DraftFields:
    """Append extracted candidates while preserving conflicts and old evidence."""

    updated: dict[str, FieldSlot[object]] = {}
    for name in FieldName:
        slot = getattr(current, name.value)
        added = additions.get(name, ())
        candidates = (*slot.candidates, *added)
        resolution = slot.conflict_resolution
        if resolution is not None and any(
            candidate.value != resolution.value for candidate in added
        ):
            resolution = None
        updated[name.value] = FieldSlot[object](
            candidates=candidates,
            conflict_resolution=resolution,
        )
    return DraftFields.model_validate(updated)


def resolve_field[T](
    slot: FieldSlot[T], value: T, edit_operation_id: UUID
) -> FieldSlot[T]:
    """Append an explicit direct edit without deleting contradictory evidence."""

    edit = FieldCandidate[T](
        value=value,
        provenance=Provenance.DIRECT_USER_EDIT,
        edit_operation_id=edit_operation_id,
    )
    return FieldSlot[T](
        candidates=(*slot.candidates, edit),
        conflict_resolution=edit,
    )


def to_express_submission(fields: DraftFields) -> ExpressSubmission:
    """Validate and map a resolved draft to the exact existing Express contract."""

    unresolved = fields.conflicting_fields()
    missing = fields.missing_fields()
    if unresolved or missing:
        raise DraftValidationError("request draft is incomplete or unresolved")
    request_type = fields.type.selected
    category = fields.category.selected
    reason = fields.reason.selected
    amount = fields.amount.selected
    if request_type is None or category is None or reason is None or amount is None:
        raise DraftValidationError("request draft is incomplete")
    return ExpressSubmission(
        type=request_type.value,
        category=validate_text(category.value, FieldName.CATEGORY, 100),
        reason=validate_text(reason.value, FieldName.REASON, 2000),
        amount=validate_amount(amount.value),
    )
