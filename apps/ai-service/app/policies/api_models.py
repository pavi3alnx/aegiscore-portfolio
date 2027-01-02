"""Strict HTTP contracts for policy administration."""

from __future__ import annotations

from datetime import datetime
from typing import Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, StrictBool, StrictInt, StrictStr


class StrictRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)


class StartProcessingRequest(StrictRequest):
    expected_version: StrictInt = Field(alias="expectedVersion", ge=1)


class CategoryAssignment(StrictRequest):
    category: StrictStr = Field(min_length=1, max_length=160)
    authoritative: StrictBool


class AssignCategoriesRequest(StrictRequest):
    expected_version: StrictInt = Field(alias="expectedVersion", ge=1)
    categories: tuple[CategoryAssignment, ...] = Field(min_length=1, max_length=50)


class ReviewPolicyRequest(StrictRequest):
    expected_version: StrictInt = Field(alias="expectedVersion", ge=1)
    expected_source_sha256: str = Field(
        alias="expectedSourceSha256", pattern=r"^[a-f0-9]{64}$"
    )
    expected_review_token: str = Field(
        alias="expectedReviewToken", pattern=r"^[a-f0-9]{64}$"
    )
    decision: Literal["APPROVE", "REJECT"]
    rationale: StrictStr | None = Field(default=None, max_length=2000)


class PublishPolicyRequest(StrictRequest):
    expected_version: StrictInt = Field(alias="expectedVersion", ge=1)
    expected_source_sha256: str = Field(
        alias="expectedSourceSha256", pattern=r"^[a-f0-9]{64}$"
    )
    expected_review_token: str = Field(
        alias="expectedReviewToken", pattern=r"^[a-f0-9]{64}$"
    )
    effective_from: datetime = Field(alias="effectiveFrom")
    effective_until: datetime | None = Field(default=None, alias="effectiveUntil")


class WithdrawPolicyRequest(StrictRequest):
    expected_version: StrictInt = Field(alias="expectedVersion", ge=1)
    expected_source_sha256: str = Field(
        alias="expectedSourceSha256", pattern=r"^[a-f0-9]{64}$"
    )


class ResolvePolicyConflictRequest(StrictRequest):
    expected_policy_version_a_id: UUID = Field(alias="expectedPolicyVersionAId")
    expected_evidence_chunk_a_id: UUID = Field(alias="expectedEvidenceChunkAId")
    expected_policy_version_b_id: UUID = Field(alias="expectedPolicyVersionBId")
    expected_evidence_chunk_b_id: UUID = Field(alias="expectedEvidenceChunkBId")
    rationale: StrictStr = Field(min_length=1, max_length=2000)


def validate_utc_interval(
    effective_from: datetime, effective_until: datetime | None
) -> None:
    if effective_from.tzinfo is None or effective_from.utcoffset() is None:
        raise ValueError("effectiveFrom must include a UTC offset")
    if effective_until is not None:
        if effective_until.tzinfo is None or effective_until.utcoffset() is None:
            raise ValueError("effectiveUntil must include a UTC offset")
        if effective_until <= effective_from:
            raise ValueError("effectiveUntil must be after effectiveFrom")
