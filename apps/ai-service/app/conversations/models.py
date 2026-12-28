"""Strict domain models for synthetic conversational request drafting."""

from __future__ import annotations

from enum import StrEnum
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, model_validator


class RequestType(StrEnum):
    EXPENSE = "EXPENSE"
    ACCESS = "ACCESS"


class ConversationStatus(StrEnum):
    ACTIVE = "ACTIVE"
    SUBMITTED = "SUBMITTED"
    CANCELLED = "CANCELLED"
    EXPIRED = "EXPIRED"


class DraftStatus(StrEnum):
    COLLECTING = "COLLECTING"
    READY = "READY"
    SUBMITTING = "SUBMITTING"
    SUBMISSION_UNKNOWN = "SUBMISSION_UNKNOWN"
    SUBMITTED = "SUBMITTED"
    REJECTED = "REJECTED"


class FieldName(StrEnum):
    TYPE = "type"
    CATEGORY = "category"
    REASON = "reason"
    AMOUNT = "amount"


class Provenance(StrEnum):
    DIRECT_USER_EDIT = "direct_user_edit"
    MODEL_EXTRACTION = "model_extraction"


class MessageRole(StrEnum):
    USER = "user"
    ASSISTANT = "assistant"


class EvidenceRef(BaseModel):
    """Exact character range in one canonical, owned user message."""

    model_config = ConfigDict(extra="forbid", strict=True, frozen=True)

    message_id: UUID
    start_offset: int = Field(ge=0)
    end_offset: int = Field(gt=0)

    @model_validator(mode="after")
    def validate_range(self) -> EvidenceRef:
        if self.end_offset <= self.start_offset:
            raise ValueError("evidence range must be non-empty")
        return self


class FieldCandidate[T](BaseModel):
    """A proposed value with explicit origin and verifiable source."""

    model_config = ConfigDict(extra="forbid", strict=True, frozen=True)

    value: T
    provenance: Provenance
    evidence: tuple[EvidenceRef, ...] = Field(default=(), max_length=8)
    edit_operation_id: UUID | None = None

    @model_validator(mode="after")
    def validate_provenance(self) -> FieldCandidate[T]:
        if self.provenance is Provenance.MODEL_EXTRACTION:
            if not self.evidence or self.edit_operation_id is not None:
                raise ValueError(
                    "model-extracted candidates require evidence and no edit ID"
                )
        elif self.evidence or self.edit_operation_id is None:
            raise ValueError(
                "direct edits require an edit operation ID and no message evidence"
            )
        return self


class FieldSlot[T](BaseModel):
    """Preserved candidates plus an optional explicit requester resolution."""

    model_config = ConfigDict(extra="forbid", strict=True, frozen=True)

    candidates: tuple[FieldCandidate[T], ...] = Field(default=(), max_length=32)
    conflict_resolution: FieldCandidate[T] | None = None

    @model_validator(mode="after")
    def validate_resolution(self) -> FieldSlot[T]:
        if self.conflict_resolution is not None:
            if self.conflict_resolution.provenance is not Provenance.DIRECT_USER_EDIT:
                raise ValueError("conflicts can only be resolved by a direct user edit")
            if self.conflict_resolution not in self.candidates:
                raise ValueError("conflict resolution must remain in candidate history")
        return self

    @property
    def has_conflict(self) -> bool:
        return len({candidate.value for candidate in self.candidates}) > 1

    @property
    def conflict_is_unresolved(self) -> bool:
        return self.has_conflict and self.conflict_resolution is None

    @property
    def selected(self) -> FieldCandidate[T] | None:
        if self.conflict_resolution is not None:
            return self.conflict_resolution
        unique = {candidate.value: candidate for candidate in self.candidates}
        if len(unique) == 1:
            return next(iter(unique.values()))
        return None


class DraftFields(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, frozen=True)

    type: FieldSlot[RequestType] = Field(default_factory=FieldSlot[RequestType])
    category: FieldSlot[str] = Field(default_factory=FieldSlot[str])
    reason: FieldSlot[str] = Field(default_factory=FieldSlot[str])
    amount: FieldSlot[str] = Field(default_factory=FieldSlot[str])

    def missing_fields(self) -> tuple[FieldName, ...]:
        return tuple(
            name for name in FieldName if getattr(self, name.value).selected is None
        )

    def conflicting_fields(self) -> tuple[FieldName, ...]:
        return tuple(
            name
            for name in FieldName
            if getattr(self, name.value).conflict_is_unresolved
        )


class ExpressSubmission(BaseModel):
    """The only payload shape allowed to cross into Express."""

    model_config = ConfigDict(extra="forbid", strict=True, frozen=True)

    type: RequestType
    category: str = Field(min_length=1, max_length=100)
    reason: str = Field(min_length=1, max_length=2000)
    amount: str


class SourceMessage(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, frozen=True)

    message_id: UUID
    role: MessageRole
    text: str = Field(min_length=1, max_length=4000)


class ExtractionRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, frozen=True)

    run_id: UUID
    messages: tuple[SourceMessage, ...] = Field(min_length=1, max_length=12)
    current_fields: DraftFields = Field(default_factory=DraftFields)


class FieldProposal(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, frozen=True)

    field: FieldName
    value: str = Field(min_length=1, max_length=2000)
    evidence: EvidenceRef


class ClarificationAction(StrEnum):
    ASK_CLARIFICATION = "ask_clarification"
    SHOW_REVIEW = "show_review"
    CONTINUE = "continue"


class ExtractionResult(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, frozen=True)

    schema_version: str = "request-extraction-v1"
    run_id: UUID
    proposals: tuple[FieldProposal, ...] = Field(max_length=32)
    fields: DraftFields
    missing_fields: tuple[FieldName, ...] = Field(max_length=4)
    conflicting_fields: tuple[FieldName, ...] = Field(max_length=4)
    next_action: ClarificationAction
    clarification_question: str | None = Field(default=None, max_length=200)

    @model_validator(mode="after")
    def validate_action(self) -> ExtractionResult:
        needs_clarification = bool(self.missing_fields or self.conflicting_fields)
        if (
            needs_clarification
            and self.next_action is not ClarificationAction.ASK_CLARIFICATION
        ):
            raise ValueError("missing or conflicting fields require clarification")
        if self.next_action is ClarificationAction.ASK_CLARIFICATION:
            if not self.clarification_question:
                raise ValueError("clarification action requires a question")
        elif self.clarification_question is not None:
            raise ValueError("question is only valid for clarification action")
        return self
