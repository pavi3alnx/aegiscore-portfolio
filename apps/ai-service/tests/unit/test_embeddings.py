from __future__ import annotations

import math

import pytest

from app.policies.embeddings import (
    EMBEDDING_DIMENSIONS,
    EmbeddingError,
    SyntheticEmbeddingProvider,
    synthetic_has_content_overlap,
    validate_vector,
    vector_literal,
)


def test_synthetic_embedding_is_repeatable_and_has_fixed_dimension() -> None:
    provider = SyntheticEmbeddingProvider()
    text = "Synthetic travel policy requires a receipt and approval."

    first = provider.embed((text,))[0]
    replay = provider.embed((text,))[0]

    assert first == replay
    assert len(first) == EMBEDDING_DIMENSIONS
    assert all(math.isfinite(value) for value in first)
    assert sum(value * value for value in first) == pytest.approx(1.0)
    assert provider.profile_key == "synthetic-v1"
    assert provider.model_version == "deterministic-v1"


@pytest.mark.parametrize(
    "values",
    (
        (0.0,) * 8,
        (float("nan"),) + (0.0,) * 7,
        (float("inf"),) + (0.0,) * 7,
        (True,) + (0.0,) * 7,
        (1.0, 0.0),
    ),
)
def test_vector_validation_rejects_invalid_dimension_or_values(
    values: tuple[object, ...],
) -> None:
    with pytest.raises(EmbeddingError):
        validate_vector(values)  # type: ignore[arg-type]


def test_synthetic_provider_rejects_empty_and_unbounded_inputs() -> None:
    provider = SyntheticEmbeddingProvider()

    with pytest.raises(EmbeddingError, match="no searchable tokens"):
        provider.embed((" !!! ",))
    with pytest.raises(EmbeddingError, match="fixed bounds"):
        provider.embed(("x" * 20_001,))
    with pytest.raises(EmbeddingError, match="batch exceeds"):
        provider.embed(("x",) * 1001)


def test_vector_literal_is_fixed_and_validated() -> None:
    assert vector_literal((1.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0)) == (
        "[1,0,0,0,0,0,0,0]"
    )


def test_synthetic_stub_requires_a_non_generic_exact_term_overlap() -> None:
    assert synthetic_has_content_overlap(
        "travel reimbursement", "Travel airfare receipt and reimbursement policy"
    )
    assert not synthetic_has_content_overlap(
        "unrelated quantum aardvark", "Travel airfare receipt and reimbursement policy"
    )
    assert not synthetic_has_content_overlap(
        "the and with", "Travel policy and receipt"
    )
    assert not synthetic_has_content_overlap(
        "private treasury requires custody", "travel reimbursement requires a receipt"
    )
