"""Strict data contracts for deterministic request-risk analysis."""

from __future__ import annotations

import re
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from enum import StrEnum
from typing import Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, StrictInt, StrictStr, model_validator

_DECIMAL = re.compile(r"^(0|[1-9]\d{0,15})(\.\d{1,2})?$")
_CODE = re.compile(r"^[a-z][a-z0-9_.-]{2,79}$")
_SHA256 = re.compile(r"^[a-f0-9]{64}$")


class RiskLevel(StrEnum):
    LOW = "LOW"
    MEDIUM = "MEDIUM"
    HIGH = "HIGH"


class RiskEvidenceKind(StrEnum):
    REQUEST_FIELD = "REQUEST_FIELD"
    HISTORY_AGGREGATE = "HISTORY_AGGREGATE"
    POLICY_CHUNK = "POLICY_CHUNK"
    POLICY_CONFLICT = "POLICY_CONFLICT"


class RiskRequestContext(BaseModel):
    """Short-lived, Express-authorized request projection."""

    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)

    request_id: UUID = Field(alias="requestId")
    requester_id: UUID = Field(alias="requesterId")
    request_version: int = Field(alias="requestVersion", ge=1)
    status: Literal["PENDING"]
    request_type: Literal["EXPENSE", "ACCESS"] = Field(alias="type")
    category: StrictStr = Field(min_length=1, max_length=100)
    reason: StrictStr = Field(min_length=1, max_length=2000)
    amount: StrictStr = Field(pattern=r"^(0|[1-9]\d{0,15})(\.\d{1,2})?$")
    submitted_at: datetime = Field(alias="submittedAt")
    valid_until: datetime = Field(alias="validUntil")

    @model_validator(mode="after")
    def validate_context(self) -> RiskRequestContext:
        now = datetime.now(UTC)
        if (
            not _DECIMAL.fullmatch(self.amount)
            or Decimal(self.amount) <= 0
            or now >= self.valid_until
            or self.valid_until > now + timedelta(seconds=30)
        ):
            raise ValueError("risk request context is invalid or expired")
        for value in (self.submitted_at, self.valid_until):
            if value.tzinfo is None or value.utcoffset() != UTC.utcoffset(value):
                raise ValueError("risk context timestamps must be UTC")
        return self


class HistoricalAggregate(BaseModel):
    """Minimized same-requester, same-type/category aggregate from Express."""

    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)

    lookback_days: StrictInt = Field(ge=1, le=3650, alias="lookbackDays")
    sample_count: StrictInt = Field(ge=0, le=500, alias="sampleCount")
    comparable_amount_count: StrictInt = Field(
        ge=0, le=500, alias="comparableAmountCount"
    )
    same_amount_count: StrictInt = Field(ge=0, le=500, alias="sameAmountCount")
    exact_reason_match_count: StrictInt = Field(
        ge=0, le=500, alias="exactReasonMatchCount"
    )
    sample_truncated: bool = Field(alias="sampleTruncated")
    median_amount: StrictStr | None = Field(default=None, alias="medianAmount")
    maximum_amount: StrictStr | None = Field(default=None, alias="maximumAmount")
    window_start: datetime = Field(alias="windowStart")
    window_end: datetime = Field(alias="windowEnd")

    @model_validator(mode="after")
    def validate_summary(self) -> HistoricalAggregate:
        if self.comparable_amount_count > self.sample_count:
            raise ValueError("comparable count exceeds history sample count")
        if self.same_amount_count > self.comparable_amount_count:
            raise ValueError("same-amount count exceeds comparable count")
        for amount in (self.median_amount, self.maximum_amount):
            if amount is not None and not _DECIMAL.fullmatch(amount):
                raise ValueError("historical amounts must be decimal strings")
        if (
            self.window_start.tzinfo is None
            or self.window_start.utcoffset() != UTC.utcoffset(self.window_start)
            or self.window_end.tzinfo is None
            or self.window_end.utcoffset() != UTC.utcoffset(self.window_end)
        ):
            raise ValueError("history window must be UTC")
        if self.exact_reason_match_count > self.sample_count:
            raise ValueError("reason-match count exceeds history sample count")
        if self.sample_truncated and self.sample_count != 500:
            raise ValueError("truncated history must contain the full bounded sample")
        if self.window_end <= self.window_start:
            raise ValueError("history window is invalid")
        return self


class ResolvedRiskContext(BaseModel):
    """One short-lived request projection and its Express-authorized summary."""

    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)

    request: RiskRequestContext
    history: HistoricalAggregate


class RiskEvidence(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)

    kind: RiskEvidenceKind
    reference: StrictStr = Field(min_length=1, max_length=256)
    observed_at: datetime = Field(alias="observedAt")
    value: StrictStr | None = Field(default=None, max_length=1000)
    policy_document_id: UUID | None = Field(default=None, alias="policyDocumentId")
    policy_version_id: UUID | None = Field(default=None, alias="policyVersionId")
    policy_version: StrictInt | None = Field(default=None, alias="policyVersion", ge=1)
    source_sha256: StrictStr | None = Field(default=None, alias="sourceSha256")
    chunk_id: UUID | None = Field(default=None, alias="chunkId")
    chunk_sha256: StrictStr | None = Field(default=None, alias="chunkSha256")
    section: StrictStr | None = Field(default=None, max_length=512)
    page_start: StrictInt | None = Field(default=None, alias="pageStart", ge=1)
    page_end: StrictInt | None = Field(default=None, alias="pageEnd", ge=1)

    @model_validator(mode="after")
    def validate_provenance(self) -> RiskEvidence:
        if (
            self.observed_at.tzinfo is None
            or self.observed_at.utcoffset() != UTC.utcoffset(self.observed_at)
        ):
            raise ValueError("evidence timestamp must be UTC")
        if self.kind in (
            RiskEvidenceKind.POLICY_CHUNK,
            RiskEvidenceKind.POLICY_CONFLICT,
        ):
            if (
                self.policy_document_id is None
                or self.policy_version_id is None
                or self.policy_version is None
                or self.chunk_id is None
                or self.section is None
                or self.source_sha256 is None
                or self.chunk_sha256 is None
                or not _SHA256.fullmatch(self.source_sha256)
                or not _SHA256.fullmatch(self.chunk_sha256)
            ):
                raise ValueError("policy evidence requires an exact citation")
        return self


class RiskFinding(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)

    code: StrictStr = Field(pattern=_CODE.pattern)
    rule_version: StrictStr = Field(alias="ruleVersion", min_length=1, max_length=80)
    level: RiskLevel
    reason: StrictStr = Field(min_length=1, max_length=1000)
    evidence: tuple[RiskEvidence, ...] = Field(min_length=1, max_length=8)
    execution_id: UUID = Field(alias="executionId")
    observed_at: datetime = Field(alias="observedAt")

    @model_validator(mode="after")
    def validate_timestamp(self) -> RiskFinding:
        if (
            self.observed_at.tzinfo is None
            or self.observed_at.utcoffset() != UTC.utcoffset(self.observed_at)
        ):
            raise ValueError("finding timestamp must be UTC")
        return self


class RiskAnalysisResponse(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)

    execution_id: UUID = Field(alias="executionId")
    request_id: UUID = Field(alias="requestId")
    request_version: StrictInt = Field(alias="requestVersion", ge=1)
    ruleset_version: StrictStr = Field(
        alias="rulesetVersion", min_length=1, max_length=80
    )
    risk_level: RiskLevel = Field(alias="riskLevel")
    score: StrictInt = Field(ge=0, le=100)
    advisory: Literal[True]
    evidence_status: Literal["complete", "partial", "insufficient"] = Field(
        alias="evidenceStatus"
    )
    findings: tuple[RiskFinding, ...] = Field(max_length=30)

    @model_validator(mode="after")
    def findings_belong_to_execution(self) -> RiskAnalysisResponse:
        if any(finding.execution_id != self.execution_id for finding in self.findings):
            raise ValueError("finding execution ID does not match response")
        return self
