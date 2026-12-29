"""Typed policy lifecycle values used by persistence and later API layers."""

from __future__ import annotations

from enum import StrEnum
from typing import Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict


class PolicyVersionStatus(StrEnum):
    UPLOADED = "UPLOADED"
    PROCESSING = "PROCESSING"
    REVIEW_REQUIRED = "REVIEW_REQUIRED"
    PROCESSING_FAILED = "PROCESSING_FAILED"
    REJECTED = "REJECTED"
    PUBLISHED = "PUBLISHED"
    WITHDRAWN = "WITHDRAWN"


class PolicyProcessingStage(StrEnum):
    PARSE = "PARSE"
    CHUNK = "CHUNK"
    EMBED = "EMBED"


class PolicyProcessingStatus(StrEnum):
    QUEUED = "QUEUED"
    RUNNING = "RUNNING"
    RETRYABLE_FAILED = "RETRYABLE_FAILED"
    SUCCEEDED = "SUCCEEDED"
    FAILED = "FAILED"
    CANCELLED = "CANCELLED"


class SyntheticEmbeddingProfile(BaseModel):
    """The one fixed synthetic profile allowed by the Phase 3 baseline."""

    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)

    id: UUID
    profile_key: Literal["synthetic-v1"]
    provider: Literal["synthetic"]
    model_version: Literal["deterministic-v1"]
    dimensions: Literal[8]
    distance_metric: Literal["cosine"]
    synthetic: Literal[True]
