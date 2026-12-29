"""Lease-fenced persistence for the synthetic policy embedding profile."""

from __future__ import annotations

import hashlib
from dataclasses import dataclass
from typing import Any, cast
from uuid import UUID, uuid4

from psycopg import Connection

from app.policies.embeddings import (
    EMBEDDING_MODEL_VERSION,
    EMBEDDING_PROFILE_KEY,
    EmbeddingError,
    validate_vector,
    vector_literal,
)


class EmbeddingStateConflict(RuntimeError):
    """The version or processing run is not in an embeddable state."""


class StaleEmbeddingRun(EmbeddingStateConflict):
    """The supplied embedding lease or source fence is no longer current."""


class EmbeddingReplayConflict(EmbeddingStateConflict):
    """A completed run does not match deterministic replay output."""


@dataclass(frozen=True)
class EmbeddingSourceChunk:
    chunk_id: UUID
    chunk_sha256: bytes
    text: str


@dataclass(frozen=True)
class EmbeddingRunClaim:
    run_id: UUID
    policy_version_id: UUID
    profile_id: UUID
    source_sha256: bytes
    tool_version: str
    fencing_token: int
    attempt: int
    max_attempts: int
    lease_seconds: int
    chunks: tuple[EmbeddingSourceChunk, ...]


@dataclass(frozen=True)
class EmbeddingCommitResult:
    run_id: UUID
    embedded_count: int
    replayed: bool


class PolicyEmbeddingRepository:
    """Store vectors only under the matching published source and live fence."""

    def __init__(self, connection: Connection[Any]) -> None:
        self._connection = connection

    def claim_version(
        self, policy_version_id: UUID, *, lease_seconds: int = 60
    ) -> EmbeddingRunClaim | None:
        if not 5 <= lease_seconds <= 300:
            raise ValueError("embedding lease is outside the supported range")
        with self._connection.transaction():
            with self._connection.cursor() as cursor:
                cursor.execute(
                    """
                    SELECT v.source_sha256, v.chunker_version, v.status,
                        EXISTS (
                            SELECT 1 FROM ai.policy_admin_event AS archived
                            WHERE archived.document_id = v.document_id
                                AND archived.action = 'ARCHIVE'
                        )
                    FROM ai.policy_document_version AS v
                    WHERE v.id = %s FOR UPDATE OF v
                    """,
                    (policy_version_id,),
                )
                version_row = cursor.fetchone()
                if version_row is None or version_row[2] != "PUBLISHED":
                    raise EmbeddingStateConflict(
                        "only a published policy version can be embedded"
                    )
                if version_row[3] is True:
                    raise EmbeddingStateConflict(
                        "an archived policy version cannot be embedded"
                    )
                source_sha256 = bytes(version_row[0])
                tool_version = EMBEDDING_MODEL_VERSION
                cursor.execute(
                    """
                    SELECT id FROM ai.embedding_profile
                    WHERE profile_key = %s AND dimensions = 8
                        AND distance_metric = 'cosine' AND synthetic
                    """,
                    (EMBEDDING_PROFILE_KEY,),
                )
                profile_row = cursor.fetchone()
                if profile_row is None:
                    raise EmbeddingStateConflict(
                        "the approved synthetic embedding profile is unavailable"
                    )
                profile_id = cast(UUID, profile_row[0])
                cursor.execute(
                    """
                    SELECT id, chunk_sha256, chunk_text
                    FROM ai.policy_chunk
                    WHERE policy_version_id = %s AND source_sha256 = %s
                        AND chunker_version = %s
                    ORDER BY ordinal
                    """,
                    (policy_version_id, source_sha256, version_row[1]),
                )
                chunks = tuple(
                    EmbeddingSourceChunk(
                        chunk_id=cast(UUID, row[0]),
                        chunk_sha256=bytes(row[1]),
                        text=str(row[2]),
                    )
                    for row in cursor.fetchall()
                )
                if not chunks:
                    raise EmbeddingStateConflict(
                        "a published policy version has no source-matched chunks"
                    )
                if any(
                    hashlib.sha256(item.text.encode("utf-8")).digest()
                    != item.chunk_sha256
                    for item in chunks
                ):
                    raise EmbeddingStateConflict("a policy chunk digest is invalid")

                run_id = uuid4()
                idempotency_key = (
                    f"embed:{policy_version_id}:{source_sha256.hex()}:"
                    f"{EMBEDDING_PROFILE_KEY}:{tool_version}"
                )
                cursor.execute(
                    """
                    INSERT INTO ai.policy_processing_run (
                        id, policy_version_id, stage, idempotency_key,
                        source_sha256, tool_version, embedding_profile_id
                    ) VALUES (%s, %s, 'EMBED', %s, %s, %s, %s)
                    ON CONFLICT (
                        policy_version_id, stage, source_sha256, tool_version,
                        embedding_profile_id
                    ) DO NOTHING
                    """,
                    (
                        run_id,
                        policy_version_id,
                        idempotency_key,
                        source_sha256,
                        tool_version,
                        profile_id,
                    ),
                )
                cursor.execute(
                    """
                    SELECT id, status, attempt, max_attempts, fencing_token,
                        lease_expires_at > clock_timestamp()
                    FROM ai.policy_processing_run
                    WHERE policy_version_id = %s AND stage = 'EMBED'
                        AND source_sha256 = %s AND tool_version = %s
                        AND embedding_profile_id = %s
                    FOR UPDATE
                    """,
                    (policy_version_id, source_sha256, tool_version, profile_id),
                )
                run_row = cursor.fetchone()
                if run_row is None:
                    raise EmbeddingStateConflict("embedding run is unavailable")
                run_id = cast(UUID, run_row[0])
                status = str(run_row[1])
                attempt = int(run_row[2])
                max_attempts = int(run_row[3])
                if status == "SUCCEEDED":
                    return None
                if status == "RUNNING" and run_row[5] is True:
                    return None
                if status not in ("QUEUED", "RETRYABLE_FAILED", "RUNNING"):
                    return None
                if attempt >= max_attempts:
                    cursor.execute(
                        """
                        UPDATE ai.policy_processing_run
                        SET status = 'FAILED', safe_failure_code = 'RETRY_EXHAUSTED',
                            lease_expires_at = NULL, completed_at = clock_timestamp(),
                            updated_at = clock_timestamp()
                        WHERE id = %s
                        """,
                        (run_id,),
                    )
                    return None
                cursor.execute(
                    """
                    UPDATE ai.policy_processing_run
                    SET status = 'RUNNING', attempt = attempt + 1,
                        fencing_token = fencing_token + 1,
                        lease_expires_at = clock_timestamp()
                            + (%s * interval '1 second'),
                        started_at = clock_timestamp(), completed_at = NULL,
                        safe_failure_code = NULL, updated_at = clock_timestamp()
                    WHERE id = %s
                    RETURNING fencing_token, attempt
                    """,
                    (lease_seconds, run_id),
                )
                claim_row = cursor.fetchone()
                if claim_row is None:
                    raise StaleEmbeddingRun("embedding lease was not claimed")
                return EmbeddingRunClaim(
                    run_id=run_id,
                    policy_version_id=policy_version_id,
                    profile_id=profile_id,
                    source_sha256=source_sha256,
                    tool_version=tool_version,
                    fencing_token=int(claim_row[0]),
                    attempt=int(claim_row[1]),
                    max_attempts=max_attempts,
                    lease_seconds=lease_seconds,
                    chunks=chunks,
                )

    def run_status(self, policy_version_id: UUID) -> tuple[str, UUID, int] | None:
        with self._connection.cursor() as cursor:
            cursor.execute(
                """
                SELECT r.status, r.id, count(e.id)
                FROM ai.policy_processing_run AS r
                LEFT JOIN ai.policy_chunk_embedding AS e
                  ON e.processing_run_id = r.id
                WHERE r.policy_version_id = %s AND r.stage = 'EMBED'
                    AND r.embedding_profile_id = (
                        SELECT id FROM ai.embedding_profile
                        WHERE profile_key = %s
                    )
                GROUP BY r.status, r.id
                """,
                (policy_version_id, EMBEDDING_PROFILE_KEY),
            )
            row = cursor.fetchone()
        if row is None:
            return None
        return str(row[0]), cast(UUID, row[1]), int(row[2])

    def complete(
        self,
        claim: EmbeddingRunClaim,
        vectors: tuple[tuple[float, ...], ...],
    ) -> EmbeddingCommitResult:
        if len(vectors) != len(claim.chunks):
            raise EmbeddingError("embedding count does not match source chunks")
        validated = tuple(validate_vector(vector) for vector in vectors)
        with self._connection.transaction():
            with self._connection.cursor() as cursor:
                cursor.execute(
                    """
                    SELECT status, source_sha256, tool_version, embedding_profile_id,
                        fencing_token, lease_expires_at > clock_timestamp()
                    FROM ai.policy_processing_run WHERE id = %s
                        AND policy_version_id = %s AND stage = 'EMBED' FOR UPDATE
                    """,
                    (claim.run_id, claim.policy_version_id),
                )
                run_row = cursor.fetchone()
                if (
                    run_row is None
                    or bytes(run_row[1]) != claim.source_sha256
                    or run_row[2] != claim.tool_version
                    or run_row[3] != claim.profile_id
                    or int(run_row[4]) != claim.fencing_token
                ):
                    raise StaleEmbeddingRun("embedding source or fence is stale")
                if run_row[0] == "SUCCEEDED":
                    persisted = self._load_vectors(cursor, claim)
                    if not self._vectors_match(persisted, claim.chunks, validated):
                        raise EmbeddingReplayConflict(
                            "completed embedding replay differs from stored vectors"
                        )
                    return EmbeddingCommitResult(
                        run_id=claim.run_id,
                        embedded_count=len(persisted),
                        replayed=True,
                    )
                if run_row[0] != "RUNNING" or run_row[5] is not True:
                    raise StaleEmbeddingRun("embedding lease is not active")

                cursor.execute(
                    """
                    SELECT id, chunk_sha256 FROM ai.policy_chunk
                    WHERE policy_version_id = %s AND source_sha256 = %s
                    ORDER BY ordinal
                    """,
                    (claim.policy_version_id, claim.source_sha256),
                )
                current_chunks = tuple(
                    (cast(UUID, row[0]), bytes(row[1])) for row in cursor.fetchall()
                )
                expected_chunks = tuple(
                    (item.chunk_id, item.chunk_sha256) for item in claim.chunks
                )
                if current_chunks != expected_chunks:
                    raise StaleEmbeddingRun("source chunks changed during embedding")

                for chunk, vector in zip(claim.chunks, validated, strict=True):
                    cursor.execute(
                        """
                        INSERT INTO ai.policy_chunk_embedding (
                            id, policy_version_id, chunk_id, profile_id,
                            processing_run_id, fencing_token, source_sha256,
                            chunk_sha256, embedding
                        ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s::ai.vector)
                        """,
                        (
                            uuid4(),
                            claim.policy_version_id,
                            chunk.chunk_id,
                            claim.profile_id,
                            claim.run_id,
                            claim.fencing_token,
                            claim.source_sha256,
                            chunk.chunk_sha256,
                            vector_literal(vector),
                        ),
                    )
                cursor.execute(
                    """
                    UPDATE ai.policy_processing_run
                    SET status = 'SUCCEEDED', lease_expires_at = NULL,
                        completed_at = clock_timestamp(), safe_failure_code = NULL,
                        updated_at = clock_timestamp()
                    WHERE id = %s AND status = 'RUNNING' AND fencing_token = %s
                    RETURNING id
                    """,
                    (claim.run_id, claim.fencing_token),
                )
                if cursor.fetchone() is None:
                    raise StaleEmbeddingRun("embedding lease changed before commit")
        return EmbeddingCommitResult(
            run_id=claim.run_id, embedded_count=len(validated), replayed=False
        )

    def fail(
        self, claim: EmbeddingRunClaim, *, retryable: bool, safe_code: str
    ) -> bool:
        if not safe_code or not safe_code.replace("_", "").isalnum():
            raise ValueError("embedding failure code is invalid")
        with self._connection.transaction():
            with self._connection.cursor() as cursor:
                cursor.execute(
                    """
                    SELECT status, attempt, max_attempts, fencing_token,
                        lease_expires_at > clock_timestamp()
                    FROM ai.policy_processing_run WHERE id = %s FOR UPDATE
                    """,
                    (claim.run_id,),
                )
                row = cursor.fetchone()
                if (
                    row is None
                    or row[0] != "RUNNING"
                    or int(row[3]) != claim.fencing_token
                    or row[4] is not True
                ):
                    raise StaleEmbeddingRun("embedding lease is stale")
                retry = retryable and int(row[1]) < int(row[2])
                cursor.execute(
                    """
                    UPDATE ai.policy_processing_run
                    SET status = %s, safe_failure_code = %s,
                        lease_expires_at = NULL, completed_at = clock_timestamp(),
                        updated_at = clock_timestamp()
                    WHERE id = %s AND status = 'RUNNING' AND fencing_token = %s
                    """,
                    (
                        "RETRYABLE_FAILED" if retry else "FAILED",
                        safe_code,
                        claim.run_id,
                        claim.fencing_token,
                    ),
                )
                if cursor.rowcount != 1:
                    raise StaleEmbeddingRun("embedding failure was not recorded")
                return retry

    @staticmethod
    def _load_vectors(
        cursor: Any, claim: EmbeddingRunClaim
    ) -> tuple[tuple[UUID, bytes, tuple[float, ...]], ...]:
        cursor.execute(
            """
            SELECT chunk_id, chunk_sha256, embedding::text
            FROM ai.policy_chunk_embedding
            WHERE processing_run_id = %s ORDER BY chunk_id
            """,
            (claim.run_id,),
        )
        return tuple(
            (
                cast(UUID, row[0]),
                bytes(row[1]),
                validate_vector(
                    tuple(float(part) for part in str(row[2]).strip("[]").split(","))
                ),
            )
            for row in cursor.fetchall()
        )

    @staticmethod
    def _vectors_match(
        persisted: tuple[tuple[UUID, bytes, tuple[float, ...]], ...],
        chunks: tuple[EmbeddingSourceChunk, ...],
        vectors: tuple[tuple[float, ...], ...],
    ) -> bool:
        expected = sorted(
            zip(
                (chunk.chunk_id for chunk in chunks),
                (chunk.chunk_sha256 for chunk in chunks),
                vectors,
                strict=True,
            ),
            key=lambda item: str(item[0]),
        )
        return len(persisted) == len(expected) and all(
            stored_id == expected_id
            and stored_hash == expected_hash
            and len(stored_vector) == len(expected_vector)
            and all(
                abs(a - b) <= 1e-6
                for a, b in zip(stored_vector, expected_vector, strict=True)
            )
            for (stored_id, stored_hash, stored_vector), (
                expected_id,
                expected_hash,
                expected_vector,
            ) in zip(persisted, expected, strict=True)
        )
