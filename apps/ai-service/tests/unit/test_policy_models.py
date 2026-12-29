from __future__ import annotations

from uuid import UUID

import pytest
from pydantic import ValidationError

from app.policies.models import (
    PolicyProcessingStage,
    PolicyProcessingStatus,
    PolicyVersionStatus,
    SyntheticEmbeddingProfile,
)


def test_policy_lifecycle_values_match_database_contract() -> None:
    assert {status.value for status in PolicyVersionStatus} == {
        "UPLOADED",
        "PROCESSING",
        "REVIEW_REQUIRED",
        "PROCESSING_FAILED",
        "REJECTED",
        "PUBLISHED",
        "WITHDRAWN",
    }
    assert {stage.value for stage in PolicyProcessingStage} == {
        "PARSE",
        "CHUNK",
        "EMBED",
    }
    assert {status.value for status in PolicyProcessingStatus} == {
        "QUEUED",
        "RUNNING",
        "RETRYABLE_FAILED",
        "SUCCEEDED",
        "FAILED",
        "CANCELLED",
    }


def test_synthetic_embedding_profile_is_fixed_and_strict() -> None:
    profile = SyntheticEmbeddingProfile.model_validate(
        {
            "id": UUID("00000000-0000-4000-8000-000000000008"),
            "profile_key": "synthetic-v1",
            "provider": "synthetic",
            "model_version": "deterministic-v1",
            "dimensions": 8,
            "distance_metric": "cosine",
            "synthetic": True,
        }
    )
    assert profile.id == UUID("00000000-0000-4000-8000-000000000008")

    with pytest.raises(ValidationError):
        SyntheticEmbeddingProfile.model_validate(
            {
                "id": UUID("00000000-0000-4000-8000-000000000008"),
                "profile_key": "synthetic-v1",
                "provider": "synthetic",
                "model_version": "deterministic-v1",
                "dimensions": 7,
                "distance_metric": "cosine",
                "synthetic": True,
            }
        )

    with pytest.raises(ValidationError):
        SyntheticEmbeddingProfile.model_validate(
            {
                "id": UUID("00000000-0000-4000-8000-000000000008"),
                "profile_key": "synthetic-v1",
                "provider": "synthetic",
                "model_version": "deterministic-v1",
                "dimensions": 8,
                "distance_metric": "cosine",
                "synthetic": True,
                "api_key": "must-not-be-a-model-field",
            }
        )
