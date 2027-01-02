"""Strict, bounded contracts shared by the API and parser worker."""

from __future__ import annotations

import hashlib
import json
import re
from typing import Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, model_validator

MediaType = Literal[
    "application/pdf",
    "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
    "text/plain",
]
UnitKind = Literal["page", "paragraph", "line"]
ParserFailureCode = Literal[
    "UNSUPPORTED_MEDIA",
    "INVALID_SIGNATURE",
    "ENCRYPTED_DOCUMENT",
    "MALFORMED_DOCUMENT",
    "LIMIT_EXCEEDED",
    "NO_TEXT",
    "TIMEOUT",
    "WORKER_ERROR",
]
SpoolDisposition = Literal["ACCEPTED", "DISCARDED"]
_SHA256 = re.compile(r"^[a-f0-9]{64}$")


class ParserTask(BaseModel):
    """Immutable task envelope; it contains no caller-selected path."""

    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)

    run_id: UUID
    policy_version_id: UUID
    source_sha256: str = Field(pattern=r"^[a-f0-9]{64}$")
    parser_version: Literal["policy-parser-v1"]
    stage: Literal["PARSE"]
    fencing_token: int = Field(ge=1, le=2**63 - 1)
    media_type: MediaType


class ParsedUnit(BaseModel):
    """One page, paragraph, or line with stable source-location metadata."""

    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)

    kind: UnitKind
    source_index: int = Field(ge=1, le=100_000)
    section_path: str = Field(default="", max_length=1000)
    text: str = Field(min_length=1, max_length=5_242_880)
    source_start: int | None = Field(default=None, ge=0)
    source_end: int | None = Field(default=None, ge=1)

    @model_validator(mode="after")
    def validate_source_offsets(self) -> ParsedUnit:
        if (self.source_start is None) != (self.source_end is None):
            raise ValueError("source offsets must be provided as a pair")
        if (
            self.source_start is not None
            and self.source_end is not None
            and self.source_end <= self.source_start
        ):
            raise ValueError("source_end must be greater than source_start")
        if self.kind != "line" and self.source_start is not None:
            raise ValueError("only text line units may contain character offsets")
        return self


def units_digest(units: tuple[ParsedUnit, ...]) -> str:
    body = json.dumps(
        [unit.model_dump(mode="json") for unit in units],
        ensure_ascii=False,
        separators=(",", ":"),
        sort_keys=True,
    ).encode("utf-8")
    return hashlib.sha256(body).hexdigest()


class ParserResult(BaseModel):
    """Bounded worker output bound to the exact input and lease fence."""

    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)

    run_id: UUID
    policy_version_id: UUID
    source_sha256: str = Field(pattern=r"^[a-f0-9]{64}$")
    parser_version: Literal["policy-parser-v1"]
    stage: Literal["PARSE"]
    fencing_token: int = Field(ge=1, le=2**63 - 1)
    status: Literal["SUCCEEDED", "FAILED"]
    failure_code: ParserFailureCode | None = None
    units: tuple[ParsedUnit, ...] = Field(max_length=100_000)
    output_sha256: str = Field(pattern=r"^[a-f0-9]{64}$")

    @model_validator(mode="after")
    def validate_result(self) -> ParserResult:
        if self.output_sha256 != units_digest(self.units):
            raise ValueError("parser output digest does not match its units")
        if self.status == "SUCCEEDED":
            if self.failure_code is not None or not self.units:
                raise ValueError("successful parser output requires text units")
        elif self.failure_code is None or self.units:
            raise ValueError("failed parser output requires a safe code and no units")
        return self


class ParserAcknowledgement(BaseModel):
    """API-to-worker cleanup notice written after the DB decision is durable."""

    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)

    run_id: UUID
    policy_version_id: UUID
    source_sha256: str = Field(pattern=r"^[a-f0-9]{64}$")
    parser_version: Literal["policy-parser-v1"]
    stage: Literal["PARSE"]
    fencing_token: int = Field(ge=1, le=2**63 - 1)
    disposition: SpoolDisposition


def validate_task_result(task: ParserTask, result: ParserResult) -> None:
    """Reject stale or cross-run output before the caller checks its DB lease."""

    if (
        result.run_id != task.run_id
        or result.policy_version_id != task.policy_version_id
        or result.source_sha256 != task.source_sha256
        or result.parser_version != task.parser_version
        or result.stage != task.stage
        or result.fencing_token != task.fencing_token
    ):
        raise ValueError("parser output does not match the submitted task")


def validate_sha256(value: str) -> None:
    if _SHA256.fullmatch(value) is None:
        raise ValueError("source digest must be lowercase SHA-256 hex")
