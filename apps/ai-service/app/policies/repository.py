"""Lease-fenced persistence for immutable, source-mapped policy chunks."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, cast
from uuid import UUID

from psycopg import Connection

from app.policies.chunking import CHUNKER_VERSION, PolicyChunk
from app.policies.parser import validate_sha256


class ChunkPersistenceError(RuntimeError):
    """A chunk write cannot safely complete for the current processing run."""


class StaleChunkRun(ChunkPersistenceError):
    """The run is not owned by the supplied current lease and fencing token."""


class ChunkReplayConflict(ChunkPersistenceError):
    """A completed run was replayed with a different deterministic result."""


@dataclass(frozen=True)
class ChunkRunContext:
    run_id: UUID
    policy_version_id: UUID
    source_sha256: str
    fencing_token: int
    chunker_version: str = CHUNKER_VERSION


@dataclass(frozen=True)
class ChunkCommitResult:
    chunks: tuple[PolicyChunk, ...]
    replayed: bool


_CHUNK_COLUMNS = """
    id, policy_version_id, ordinal, source_sha256, chunker_version,
    source_unit_kind, source_unit_start, source_unit_end, section_path,
    page_start, page_end, source_start, source_end, chunk_text, chunk_sha256
"""


def _chunk_from_row(row: tuple[Any, ...]) -> PolicyChunk:
    return PolicyChunk(
        id=row[0],
        policy_version_id=row[1],
        ordinal=row[2],
        source_sha256=bytes(row[3]).hex(),
        chunker_version=row[4],
        source_unit_kind=row[5],
        source_unit_start=row[6],
        source_unit_end=row[7],
        section_path=row[8],
        page_start=row[9],
        page_end=row[10],
        source_start=row[11],
        source_end=row[12],
        text=row[13],
        chunk_sha256=bytes(row[14]).hex(),
    )


class PolicyChunkRepository:
    """Persist chunks only while the matching database lease is current.

    The supplied connection must already have passed the AI database identity
    guard. Authentication/authorization is enforced by the future route before
    this repository is called; this module is not an HTTP access-control layer.
    """

    def __init__(self, connection: Connection[Any]) -> None:
        self._connection = connection

    def persist(
        self, context: ChunkRunContext, chunks: tuple[PolicyChunk, ...]
    ) -> ChunkCommitResult:
        if not chunks:
            raise ChunkPersistenceError("empty chunk results cannot be persisted")
        if context.fencing_token < 1 or context.chunker_version != CHUNKER_VERSION:
            raise ChunkPersistenceError("chunk run context is invalid")
        try:
            validate_sha256(context.source_sha256)
        except ValueError as exc:
            raise ChunkPersistenceError("chunk source digest is invalid") from exc
        expected_source = bytes.fromhex(context.source_sha256)
        for ordinal, chunk in enumerate(chunks, start=1):
            if (
                chunk.policy_version_id != context.policy_version_id
                or chunk.source_sha256 != context.source_sha256
                or chunk.chunker_version != context.chunker_version
                or chunk.ordinal != ordinal
            ):
                raise ChunkPersistenceError(
                    "chunk batch does not match its source, version, or order"
                )

        with self._connection.transaction():
            with self._connection.cursor() as cursor:
                cursor.execute(
                    """
                    SELECT r.policy_version_id, r.stage, r.status,
                        r.source_sha256, r.tool_version, r.fencing_token,
                        r.lease_expires_at > clock_timestamp(),
                        v.source_sha256, v.chunker_version
                    FROM ai.policy_processing_run AS r
                    JOIN ai.policy_document_version AS v
                      ON v.id = r.policy_version_id
                    WHERE r.id = %s
                    FOR UPDATE OF r
                    """,
                    (context.run_id,),
                )
                run = cursor.fetchone()
                if run is None:
                    raise StaleChunkRun("chunk processing run is unavailable")
                row = cast(tuple[Any, ...], run)
                if (
                    row[0] != context.policy_version_id
                    or row[1] != "CHUNK"
                    or bytes(row[3]) != expected_source
                    or row[4] != context.chunker_version
                    or int(row[5]) != context.fencing_token
                    or bytes(row[7]) != expected_source
                    or row[8] != context.chunker_version
                ):
                    raise StaleChunkRun("chunk processing identity or fence is stale")

                if row[2] == "SUCCEEDED":
                    persisted = self._load_chunks(cursor, context.policy_version_id)
                    cursor.execute(
                        """
                        SELECT count(*) FROM ai.policy_chunk
                        WHERE policy_version_id = %s
                            AND (processing_run_id <> %s OR fencing_token <> %s)
                        """,
                        (
                            context.policy_version_id,
                            context.run_id,
                            context.fencing_token,
                        ),
                    )
                    foreign_rows = cursor.fetchone()
                    if (
                        persisted != chunks
                        or len(persisted) != len(chunks)
                        or foreign_rows is None
                        or foreign_rows[0] != 0
                    ):
                        raise ChunkReplayConflict(
                            "completed chunk run has a different result"
                        )
                    return ChunkCommitResult(chunks=persisted, replayed=True)
                if row[2] != "RUNNING" or row[6] is not True:
                    raise StaleChunkRun("chunk processing lease is not active")

                cursor.execute(
                    "SELECT EXISTS (SELECT 1 FROM ai.policy_chunk "
                    "WHERE policy_version_id = %s)",
                    (context.policy_version_id,),
                )
                if cursor.fetchone() != (False,):
                    raise ChunkReplayConflict(
                        "a chunk version already has immutable chunk rows"
                    )

                for chunk in chunks:
                    cursor.execute(
                        """
                        INSERT INTO ai.policy_chunk (
                            id, policy_version_id, processing_run_id,
                            fencing_token, source_sha256, ordinal,
                            source_unit_kind, source_unit_start, source_unit_end,
                            section_path, page_start, page_end, source_start,
                            source_end, chunk_text, chunk_sha256, chunker_version
                        ) VALUES (
                            %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s,
                            %s, %s, %s, %s, %s
                        )
                        """,
                        (
                            chunk.id,
                            chunk.policy_version_id,
                            context.run_id,
                            context.fencing_token,
                            expected_source,
                            chunk.ordinal,
                            chunk.source_unit_kind,
                            chunk.source_unit_start,
                            chunk.source_unit_end,
                            chunk.section_path,
                            chunk.page_start,
                            chunk.page_end,
                            chunk.source_start,
                            chunk.source_end,
                            chunk.text,
                            bytes.fromhex(chunk.chunk_sha256),
                            chunk.chunker_version,
                        ),
                    )
                cursor.execute(
                    """
                    UPDATE ai.policy_processing_run
                    SET status = 'SUCCEEDED', lease_expires_at = NULL,
                        completed_at = clock_timestamp(),
                        safe_failure_code = NULL, updated_at = clock_timestamp()
                    WHERE id = %s AND status = 'RUNNING' AND fencing_token = %s
                    RETURNING id
                    """,
                    (context.run_id, context.fencing_token),
                )
                if cursor.fetchone() is None:
                    raise StaleChunkRun("chunk lease changed before commit")
        return ChunkCommitResult(chunks=chunks, replayed=False)

    def load_chunks_for_admin_review(
        self, policy_version_id: UUID
    ) -> tuple[PolicyChunk, ...]:
        """Load complete immutable mappings after the caller authorizes an Admin.

        This method intentionally does not establish identity or authorize a
        caller. The future Admin API must resolve a fresh Express session and
        enforce current ADMIN before invoking it.
        """

        with self._connection.cursor() as cursor:
            cursor.execute(
                f"SELECT {_CHUNK_COLUMNS} FROM ai.policy_chunk "
                "WHERE policy_version_id = %s ORDER BY ordinal",
                (policy_version_id,),
            )
            rows = cursor.fetchall()
        return tuple(_chunk_from_row(cast(tuple[Any, ...], row)) for row in rows)

    @staticmethod
    def _load_chunks(cursor: Any, policy_version_id: UUID) -> tuple[PolicyChunk, ...]:
        cursor.execute(
            f"SELECT {_CHUNK_COLUMNS} FROM ai.policy_chunk "
            "WHERE policy_version_id = %s ORDER BY ordinal",
            (policy_version_id,),
        )
        rows = cursor.fetchall()
        return tuple(_chunk_from_row(cast(tuple[Any, ...], row)) for row in rows)
