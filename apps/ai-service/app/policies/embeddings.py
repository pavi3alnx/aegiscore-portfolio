"""Deterministic synthetic vectors for development and retrieval mechanics.

This module deliberately provides no network client and makes no semantic
quality claim. A production embedding provider is outside this phase.
"""

from __future__ import annotations

import hashlib
import math
import re
import unicodedata
from collections import defaultdict
from collections.abc import Sequence
from typing import Protocol

EMBEDDING_PROFILE_KEY = "synthetic-v1"
EMBEDDING_MODEL_VERSION = "deterministic-v1"
EMBEDDING_DIMENSIONS = 8
_TOKEN_PATTERN = re.compile(r"[\w]+", flags=re.UNICODE)
_GENERIC_TOKENS = frozenset(
    {
        "a",
        "an",
        "and",
        "are",
        "as",
        "at",
        "be",
        "by",
        "for",
        "from",
        "including",
        "in",
        "is",
        "may",
        "must",
        "of",
        "on",
        "or",
        "policy",
        "policies",
        "procedure",
        "process",
        "require",
        "required",
        "requires",
        "shall",
        "should",
        "subject",
        "the",
        "to",
        "under",
        "within",
        "with",
    }
)


class EmbeddingError(ValueError):
    """An embedding does not match the immutable synthetic profile."""


class EmbeddingProvider(Protocol):
    """A bounded in-process provider interface; no tools or network access."""

    def embed(self, texts: Sequence[str]) -> tuple[tuple[float, ...], ...]: ...


def validate_vector(
    values: Sequence[float], *, dimensions: int = EMBEDDING_DIMENSIONS
) -> tuple[float, ...]:
    """Validate a finite, non-zero vector before it reaches PostgreSQL."""

    if len(values) != dimensions:
        raise EmbeddingError("embedding dimension does not match its profile")
    result: list[float] = []
    for value in values:
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            raise EmbeddingError("embedding values must be numeric")
        converted = float(value)
        if not math.isfinite(converted):
            raise EmbeddingError("embedding values must be finite")
        result.append(converted)
    if not any(result):
        raise EmbeddingError("zero vectors cannot be embedded or queried")
    return tuple(result)


class SyntheticEmbeddingProvider:
    """Stable feature hashing into eight dimensions for synthetic fixtures."""

    profile_key = EMBEDDING_PROFILE_KEY
    model_version = EMBEDDING_MODEL_VERSION
    dimensions = EMBEDDING_DIMENSIONS

    def embed(self, texts: Sequence[str]) -> tuple[tuple[float, ...], ...]:
        if len(texts) > 1000:
            raise EmbeddingError("embedding batch exceeds its fixed limit")
        return tuple(self._embed_one(text) for text in texts)

    @staticmethod
    def _embed_one(text: str) -> tuple[float, ...]:
        if not isinstance(text, str) or not text or len(text) > 20_000:
            raise EmbeddingError("embedding text is outside its fixed bounds")
        normalized = unicodedata.normalize("NFC", text).casefold()
        tokens = _TOKEN_PATTERN.findall(normalized)
        if not tokens:
            raise EmbeddingError("embedding text has no searchable tokens")

        values = [0.0] * EMBEDDING_DIMENSIONS
        weights: defaultdict[str, float] = defaultdict(float)
        for token in tokens:
            weights[f"u:{token}"] += 1.0
        for left, right in zip(tokens, tokens[1:], strict=False):
            weights[f"b:{left}\u001f{right}"] += 0.5

        for feature, weight in weights.items():
            digest = hashlib.sha256(feature.encode("utf-8")).digest()
            index = int.from_bytes(digest[:4], "big") % EMBEDDING_DIMENSIONS
            sign = 1.0 if digest[4] & 1 else -1.0
            values[index] += sign * weight

        magnitude = math.sqrt(sum(value * value for value in values))
        if magnitude == 0 or not math.isfinite(magnitude):
            raise EmbeddingError("synthetic embedding could not be normalized")
        return validate_vector(tuple(value / magnitude for value in values))


def synthetic_has_content_overlap(query: str, text: str) -> bool:
    """Require an exact non-generic term match for the non-semantic stub."""

    query_tokens = set(
        _TOKEN_PATTERN.findall(unicodedata.normalize("NFC", query).casefold())
    )
    text_tokens = set(
        _TOKEN_PATTERN.findall(unicodedata.normalize("NFC", text).casefold())
    )
    return bool((query_tokens - _GENERIC_TOKENS) & (text_tokens - _GENERIC_TOKENS))


def vector_literal(values: Sequence[float]) -> str:
    """Render a validated vector as a parameter value for pgvector casts."""

    vector = validate_vector(values)
    return "[" + ",".join(format(value, ".17g") for value in vector) + "]"
