"""Exact, SQL-scoped policy evidence retrieval over synthetic vectors.

Callers must supply scope derived from an authenticated, authorized server
context. This module is not a public API and does not authorize browser input.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime
from enum import StrEnum
from typing import Any, cast
from uuid import UUID

from psycopg import Connection

from app.policies.embeddings import (
    EMBEDDING_MODEL_VERSION,
    EMBEDDING_PROFILE_KEY,
    SyntheticEmbeddingProvider,
    synthetic_has_content_overlap,
    vector_literal,
)

MAX_TOP_K = 20
MAX_PER_DOCUMENT = 5
MAX_CONTEXT_BYTES = 24_000
MAX_ALLOWED_AUDIENCES = 16
MIN_SYNTHETIC_SIMILARITY = 0.10


class RetrievalError(ValueError):
    """A request is outside the bounded retrieval contract."""


class RetrievalStatus(StrEnum):
    SUPPORTED = "supported"
    INSUFFICIENT_EVIDENCE = "insufficient_evidence"
    CONFLICTING_SOURCES = "conflicting_sources"


@dataclass(frozen=True)
class RetrievalLimits:
    top_k: int = 5
    per_document: int = 2
    context_bytes: int = MAX_CONTEXT_BYTES

    def __post_init__(self) -> None:
        if not 1 <= self.top_k <= MAX_TOP_K:
            raise RetrievalError("top-k is outside the server limit")
        if not 1 <= self.per_document <= MAX_PER_DOCUMENT:
            raise RetrievalError(
                "per-document result limit is outside the server limit"
            )
        if not 20_000 <= self.context_bytes <= MAX_CONTEXT_BYTES:
            raise RetrievalError("retrieval context limit is outside the server limit")


@dataclass(frozen=True)
class RetrievalScope:
    category: str
    allowed_audiences: tuple[str, ...]
    as_of: datetime

    def __post_init__(self) -> None:
        if not self.category.strip() or len(self.category) > 160:
            raise RetrievalError("policy category is invalid")
        if (
            not self.allowed_audiences
            or len(self.allowed_audiences) > MAX_ALLOWED_AUDIENCES
            or any(
                not audience.strip() or len(audience) > 128
                for audience in self.allowed_audiences
            )
        ):
            raise RetrievalError("authorized policy audience is invalid")
        if len(set(self.allowed_audiences)) != len(self.allowed_audiences):
            raise RetrievalError("authorized policy audiences must be unique")
        if self.as_of.tzinfo is None or self.as_of.utcoffset() is None:
            raise RetrievalError("policy effective time must include a UTC offset")

    @property
    def as_of_utc(self) -> datetime:
        return self.as_of.astimezone(UTC)


@dataclass(frozen=True)
class EvidenceCitation:
    policy_document_id: UUID
    document_name: str
    policy_version_id: UUID
    policy_version: int
    source_sha256: str
    chunk_id: UUID
    chunk_sha256: str
    section_path: str
    page_start: int | None
    page_end: int | None
    source_start: int | None
    source_end: int | None
    authoritative: bool
    text: str


@dataclass(frozen=True)
class RetrievalResult:
    status: RetrievalStatus
    citations: tuple[EvidenceCitation, ...]
    conflict_ids: tuple[UUID, ...] = ()


class PolicyRetrievalRepository:
    """Apply authorization and lifecycle predicates before exact scoring."""

    def __init__(self, connection: Connection[Any]) -> None:
        self._connection = connection

    def retrieve(
        self,
        query: str,
        scope: RetrievalScope,
        *,
        limits: RetrievalLimits | None = None,
    ) -> RetrievalResult:
        if not query.strip() or len(query) > 2000:
            raise RetrievalError("policy query is outside the supported bounds")
        effective_limits = limits or RetrievalLimits()
        query_vector = SyntheticEmbeddingProvider().embed((query,))[0]
        with self._connection.transaction():
            conflicts = self._active_conflicts(scope, effective_limits.context_bytes)
            if conflicts is not None:
                return conflicts
            rows = self._ranked_candidates(
                vector_literal(query_vector), scope, effective_limits
            )

        citations: list[EvidenceCitation] = []
        consumed_bytes = 0
        for row in rows:
            similarity = 1.0 - float(row[14])
            if similarity < MIN_SYNTHETIC_SIMILARITY:
                continue
            citation = _citation_from_row(row)
            if not synthetic_has_content_overlap(query, citation.text):
                continue
            size = len(citation.text.encode("utf-8"))
            if consumed_bytes + size > effective_limits.context_bytes:
                break
            citations.append(citation)
            consumed_bytes += size
        if not citations:
            return RetrievalResult(RetrievalStatus.INSUFFICIENT_EVIDENCE, ())
        return RetrievalResult(RetrievalStatus.SUPPORTED, tuple(citations))

    def _active_conflicts(
        self, scope: RetrievalScope, context_bytes: int
    ) -> RetrievalResult | None:
        with self._connection.cursor() as cursor:
            cursor.execute(
                """
                SELECT c.id, pair.side, d.id, v.display_filename, v.id, v.version,
                    encode(v.source_sha256, 'hex'), ch.id,
                    encode(ch.chunk_sha256, 'hex'), ch.section_path,
                    ch.page_start, ch.page_end, ch.source_start, ch.source_end,
                    aa.authoritative, ch.chunk_text
                FROM ai.policy_category_conflict AS c
                CROSS JOIN LATERAL (
                    VALUES
                        (1, c.policy_version_a_id, c.evidence_chunk_a_id),
                        (2, c.policy_version_b_id, c.evidence_chunk_b_id)
                ) AS pair(side, policy_version_id, chunk_id)
                JOIN ai.policy_document_version AS v
                  ON v.id = pair.policy_version_id
                JOIN ai.policy_document AS d ON d.id = v.document_id
                JOIN ai.policy_chunk AS ch
                  ON ch.id = pair.chunk_id AND ch.policy_version_id = v.id
                JOIN ai.policy_category_assignment AS aa
                  ON aa.policy_version_id = v.id AND aa.category = c.category
                    AND aa.authoritative
                WHERE c.status = 'UNRESOLVED' AND c.category = %s
                    AND c.effective_from <= %s
                    AND (c.effective_until IS NULL OR c.effective_until > %s)
                    AND NOT EXISTS (
                        SELECT 1 FROM ai.policy_category_conflict AS resolution
                        WHERE resolution.resolves_conflict_id = c.id
                            AND resolution.status = 'RESOLUTION'
                    )
                    AND NOT EXISTS (
                        SELECT 1
                        FROM (VALUES (c.policy_version_a_id),
                                     (c.policy_version_b_id)) AS member(version_id)
                        WHERE NOT EXISTS (
                            SELECT 1
                            FROM ai.policy_document_version AS member_version
                            JOIN ai.policy_category_assignment AS member_assignment
                              ON member_assignment.policy_version_id = member_version.id
                                AND member_assignment.category = c.category
                                AND member_assignment.authoritative
                            WHERE member_version.id = member.version_id
                                AND member_version.status = 'PUBLISHED'
                                AND member_version.audience = ANY(%s::text[])
                                AND member_version.effective_from <= %s
                                AND (member_version.effective_until IS NULL
                                     OR member_version.effective_until > %s)
                                AND NOT EXISTS (
                                    SELECT 1 FROM ai.policy_admin_event AS ma
                                    WHERE ma.document_id = member_version.document_id
                                        AND ma.action = 'ARCHIVE'
                                )
                        )
                    )
                    AND v.status = 'PUBLISHED'
                    AND v.audience = ANY(%s::text[])
                    AND v.effective_from <= %s
                    AND (v.effective_until IS NULL OR v.effective_until > %s)
                    AND NOT EXISTS (
                        SELECT 1 FROM ai.policy_admin_event AS archived
                        WHERE archived.document_id = v.document_id
                            AND archived.action = 'ARCHIVE'
                    )
                ORDER BY c.id, pair.side
                LIMIT 2
                """,
                (
                    scope.category,
                    scope.as_of_utc,
                    scope.as_of_utc,
                    list(scope.allowed_audiences),
                    scope.as_of_utc,
                    scope.as_of_utc,
                    list(scope.allowed_audiences),
                    scope.as_of_utc,
                    scope.as_of_utc,
                ),
            )
            rows = cursor.fetchall()
        if not rows:
            return None
        citations: list[EvidenceCitation] = []
        conflict_ids: list[UUID] = []
        consumed = 0
        for row in rows:
            conflict_id = cast(UUID, row[0])
            if conflict_id not in conflict_ids:
                conflict_ids.append(conflict_id)
            citation = _citation_from_row(row, offset=2)
            size = len(citation.text.encode("utf-8"))
            if consumed + size > context_bytes:
                break
            citations.append(citation)
            consumed += size
        return RetrievalResult(
            RetrievalStatus.CONFLICTING_SOURCES,
            tuple(citations),
            tuple(conflict_ids),
        )

    def _ranked_candidates(
        self,
        vector: str,
        scope: RetrievalScope,
        limits: RetrievalLimits,
    ) -> list[tuple[Any, ...]]:
        with self._connection.cursor() as cursor:
            cursor.execute(
                """
                WITH eligible AS (
                    SELECT d.id AS document_id, v.display_filename,
                        v.id AS version_id, v.version, v.source_sha256,
                        c.id AS chunk_id, c.chunk_sha256, c.section_path,
                        c.page_start, c.page_end, c.source_start, c.source_end,
                        aa.authoritative, c.chunk_text,
                        ai.cosine_distance(e.embedding, %s::ai.vector) AS distance
                    FROM ai.policy_document_version AS v
                    JOIN ai.policy_document AS d ON d.id = v.document_id
                    JOIN ai.policy_category_assignment AS aa
                      ON aa.policy_version_id = v.id AND aa.category = %s
                        AND aa.authoritative
                    JOIN ai.policy_chunk AS c
                      ON c.policy_version_id = v.id
                        AND c.source_sha256 = v.source_sha256
                    JOIN ai.policy_chunk_embedding AS e
                      ON e.policy_version_id = v.id AND e.chunk_id = c.id
                        AND e.profile_id = (
                            SELECT id FROM ai.embedding_profile
                            WHERE profile_key = %s AND dimensions = 8
                                AND distance_metric = 'cosine' AND synthetic
                        )
                        AND e.source_sha256 = v.source_sha256
                        AND e.chunk_sha256 = c.chunk_sha256
                    JOIN ai.policy_processing_run AS er
                      ON er.id = e.processing_run_id
                        AND er.policy_version_id = v.id
                        AND er.stage = 'EMBED' AND er.status = 'SUCCEEDED'
                        AND er.embedding_profile_id = e.profile_id
                        AND er.source_sha256 = v.source_sha256
                        AND er.tool_version = %s
                    WHERE v.status = 'PUBLISHED'
                        AND v.audience = ANY(%s::text[])
                        AND v.effective_from <= %s
                        AND (v.effective_until IS NULL OR v.effective_until > %s)
                        AND NOT EXISTS (
                            SELECT 1 FROM ai.policy_admin_event AS archived
                            WHERE archived.document_id = v.document_id
                                AND archived.action = 'ARCHIVE'
                        )
                ), ranked AS (
                    SELECT eligible.*,
                        row_number() OVER (
                            PARTITION BY document_id
                            ORDER BY distance, version_id, chunk_id
                        ) AS document_rank
                    FROM eligible
                )
                SELECT document_id, display_filename, version_id, version,
                    encode(source_sha256, 'hex'), chunk_id,
                    encode(chunk_sha256, 'hex'), section_path, page_start, page_end,
                    source_start, source_end, authoritative, chunk_text, distance
                FROM ranked
                WHERE document_rank <= %s
                ORDER BY distance, document_id, version, chunk_id
                LIMIT %s
                """,
                (
                    vector,
                    scope.category,
                    EMBEDDING_PROFILE_KEY,
                    EMBEDDING_MODEL_VERSION,
                    list(scope.allowed_audiences),
                    scope.as_of_utc,
                    scope.as_of_utc,
                    limits.per_document,
                    limits.top_k,
                ),
            )
            return cast(list[tuple[Any, ...]], cursor.fetchall())


def _citation_from_row(row: tuple[Any, ...], *, offset: int = 0) -> EvidenceCitation:
    return EvidenceCitation(
        policy_document_id=cast(UUID, row[offset]),
        document_name=str(row[offset + 1]),
        policy_version_id=cast(UUID, row[offset + 2]),
        policy_version=int(row[offset + 3]),
        source_sha256=str(row[offset + 4]),
        chunk_id=cast(UUID, row[offset + 5]),
        chunk_sha256=str(row[offset + 6]),
        section_path=str(row[offset + 7]),
        page_start=None if row[offset + 8] is None else int(row[offset + 8]),
        page_end=None if row[offset + 9] is None else int(row[offset + 9]),
        source_start=None if row[offset + 10] is None else int(row[offset + 10]),
        source_end=None if row[offset + 11] is None else int(row[offset + 11]),
        authoritative=row[offset + 12] is True,
        text=str(row[offset + 13]),
    )
