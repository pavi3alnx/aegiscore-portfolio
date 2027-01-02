"""Lease-fenced parse/chunk orchestration persistence."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, cast
from uuid import UUID, uuid4

from psycopg import Connection

from app.policies.parser import ParsedUnit, ParserTask


class IngestionStateConflict(RuntimeError):
    """An ingestion run is not in the expected database state."""


@dataclass(frozen=True)
class PolicyStageClaim:
    run_id: UUID
    policy_version_id: UUID
    source_sha256: str
    tool_version: str
    fencing_token: int
    attempt: int
    max_attempts: int
    status: str
    lease_active: bool
    source_bytes: bytes
    media_type: str

    def parser_task(self) -> ParserTask:
        return ParserTask(
            run_id=self.run_id,
            policy_version_id=self.policy_version_id,
            source_sha256=self.source_sha256,
            parser_version="policy-parser-v1",
            stage="PARSE",
            fencing_token=self.fencing_token,
            media_type=self.media_type,  # type: ignore[arg-type]
        )


class PolicyIngestionRepository:
    def __init__(self, connection: Connection[Any]) -> None:
        self._connection = connection

    def claim_parse(
        self, version_id: UUID, *, lease_seconds: int
    ) -> PolicyStageClaim | None:
        with self._connection.transaction():
            with self._connection.cursor() as cursor:
                cursor.execute(
                    """
                    SELECT r.id, r.policy_version_id, encode(r.source_sha256, 'hex'),
                        r.tool_version, r.fencing_token, r.attempt, r.max_attempts,
                        r.status, r.lease_expires_at > clock_timestamp(),
                        v.original_bytes, v.media_type
                    FROM ai.policy_processing_run AS r
                    JOIN ai.policy_document_version AS v ON v.id = r.policy_version_id
                    WHERE r.policy_version_id = %s AND r.stage = 'PARSE'
                    FOR UPDATE OF r
                    """,
                    (version_id,),
                )
                row = cursor.fetchone()
                if row is None:
                    raise IngestionStateConflict("policy parser run is unavailable")
                value = cast(tuple[Any, ...], row)
                attempt = int(value[5])
                max_attempts = int(value[6])
                status = value[7]
                lease_active = value[8] is True
                if status == "SUCCEEDED":
                    return None
                if status == "RUNNING" and lease_active:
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
                        (value[0],),
                    )
                    cursor.execute(
                        """
                        UPDATE ai.policy_document_version
                        SET status = 'PROCESSING_FAILED'
                        WHERE id = %s AND status = 'PROCESSING'
                        """,
                        (version_id,),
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
                    RETURNING fencing_token, attempt, max_attempts
                    """,
                    (lease_seconds, value[0]),
                )
                claim = cursor.fetchone()
                if claim is None:
                    raise IngestionStateConflict("policy parser lease was not claimed")
                return PolicyStageClaim(
                    run_id=value[0],
                    policy_version_id=value[1],
                    source_sha256=value[2],
                    tool_version=value[3],
                    fencing_token=int(claim[0]),
                    attempt=int(claim[1]),
                    max_attempts=int(claim[2]),
                    status="RUNNING",
                    lease_active=True,
                    source_bytes=bytes(value[9]),
                    media_type=value[10],
                )

    def parse_state(self, version_id: UUID) -> PolicyStageClaim:
        with self._connection.cursor() as cursor:
            cursor.execute(
                """
                SELECT r.id, r.policy_version_id, encode(r.source_sha256, 'hex'),
                    r.tool_version, r.fencing_token, r.attempt, r.max_attempts,
                    r.status, r.lease_expires_at > clock_timestamp(),
                    v.original_bytes, v.media_type
                FROM ai.policy_processing_run AS r
                JOIN ai.policy_document_version AS v ON v.id = r.policy_version_id
                WHERE r.policy_version_id = %s AND r.stage = 'PARSE'
                """,
                (version_id,),
            )
            row = cursor.fetchone()
        if row is None:
            raise IngestionStateConflict("policy parser run is unavailable")
        value = cast(tuple[Any, ...], row)
        return PolicyStageClaim(
            run_id=value[0],
            policy_version_id=value[1],
            source_sha256=value[2],
            tool_version=value[3],
            fencing_token=int(value[4]),
            attempt=int(value[5]),
            max_attempts=int(value[6]),
            status=value[7],
            lease_active=value[8] is True,
            source_bytes=bytes(value[9]),
            media_type=value[10],
        )

    def finish_parse_success(
        self, task: ParserTask, units: tuple[ParsedUnit, ...]
    ) -> UUID:
        with self._connection.transaction():
            with self._connection.cursor() as cursor:
                cursor.execute(
                    """
                    SELECT status, fencing_token, lease_expires_at > clock_timestamp()
                    FROM ai.policy_processing_run WHERE id = %s
                        AND policy_version_id = %s AND stage = 'PARSE'
                        AND source_sha256 = decode(%s, 'hex')
                        AND tool_version = %s FOR UPDATE
                    """,
                    (
                        task.run_id,
                        task.policy_version_id,
                        task.source_sha256,
                        task.parser_version,
                    ),
                )
                row = cursor.fetchone()
                if (
                    row is None
                    or row[0] != "RUNNING"
                    or int(row[1]) != task.fencing_token
                    or row[2] is not True
                ):
                    raise IngestionStateConflict("parser lease is stale")
                for unit in units:
                    cursor.execute(
                        """
                        INSERT INTO ai.policy_extracted_unit (
                            id, policy_version_id, processing_run_id, fencing_token,
                            source_sha256, source_index, unit_kind, section_path,
                            unit_text, source_start, source_end
                        ) VALUES (%s, %s, %s, %s, decode(%s, 'hex'), %s, %s, %s,
                            %s, %s, %s)
                        """,
                        (
                            uuid4(),
                            task.policy_version_id,
                            task.run_id,
                            task.fencing_token,
                            task.source_sha256,
                            unit.source_index,
                            unit.kind,
                            unit.section_path,
                            unit.text,
                            unit.source_start,
                            unit.source_end,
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
                    (task.run_id, task.fencing_token),
                )
                if cursor.fetchone() is None:
                    raise IngestionStateConflict("parser run changed before commit")
                cursor.execute(
                    """
                    SELECT chunker_version FROM ai.policy_document_version
                    WHERE id = %s
                    """,
                    (task.policy_version_id,),
                )
                version = cursor.fetchone()
                if version is None:
                    raise IngestionStateConflict("policy version is unavailable")
                chunker_version = version[0]
                chunk_run_id = uuid4()
                cursor.execute(
                    """
                    INSERT INTO ai.policy_processing_run (
                        id, policy_version_id, stage, idempotency_key,
                        source_sha256, tool_version
                    ) VALUES (%s, %s, 'CHUNK', %s, decode(%s, 'hex'), %s)
                    ON CONFLICT (policy_version_id, stage, source_sha256,
                        tool_version, embedding_profile_id) DO NOTHING
                    """,
                    (
                        chunk_run_id,
                        task.policy_version_id,
                        f"chunk-{task.policy_version_id}-{task.source_sha256}-{chunker_version}",
                        task.source_sha256,
                        chunker_version,
                    ),
                )
                cursor.execute(
                    """
                    SELECT id FROM ai.policy_processing_run
                    WHERE policy_version_id = %s AND stage = 'CHUNK'
                        AND source_sha256 = decode(%s, 'hex') AND tool_version = %s
                    """,
                    (task.policy_version_id, task.source_sha256, chunker_version),
                )
                row = cursor.fetchone()
                if row is None:
                    raise IngestionStateConflict("policy chunk run is unavailable")
                return cast(UUID, row[0])

    def finish_parse_failure(
        self, task: ParserTask, failure_code: str, *, retryable: bool
    ) -> bool:
        with self._connection.transaction():
            with self._connection.cursor() as cursor:
                cursor.execute(
                    """
                    SELECT status, attempt, max_attempts, fencing_token,
                        lease_expires_at > clock_timestamp()
                    FROM ai.policy_processing_run WHERE id = %s FOR UPDATE
                    """,
                    (task.run_id,),
                )
                row = cursor.fetchone()
                if (
                    row is None
                    or row[0] != "RUNNING"
                    or int(row[3]) != task.fencing_token
                    or row[4] is not True
                ):
                    raise IngestionStateConflict("parser lease is stale")
                will_retry = retryable and int(row[1]) < int(row[2])
                status = "RETRYABLE_FAILED" if will_retry else "FAILED"
                cursor.execute(
                    """
                    UPDATE ai.policy_processing_run
                    SET status = %s, lease_expires_at = NULL,
                        safe_failure_code = %s, completed_at = clock_timestamp(),
                        updated_at = clock_timestamp()
                    WHERE id = %s AND status = 'RUNNING' AND fencing_token = %s
                    """,
                    (status, failure_code, task.run_id, task.fencing_token),
                )
                if cursor.rowcount != 1:
                    raise IngestionStateConflict("parser run changed before commit")
                if not will_retry:
                    cursor.execute(
                        """
                        UPDATE ai.policy_document_version
                        SET status = 'PROCESSING_FAILED'
                        WHERE id = %s AND status = 'PROCESSING'
                        """,
                        (task.policy_version_id,),
                    )
                return will_retry

    def load_units(self, version_id: UUID) -> tuple[ParsedUnit, ...]:
        with self._connection.cursor() as cursor:
            cursor.execute(
                """
                SELECT unit_kind, source_index, section_path, unit_text,
                    source_start, source_end
                FROM ai.policy_extracted_unit
                WHERE policy_version_id = %s ORDER BY source_index
                """,
                (version_id,),
            )
            rows = cursor.fetchall()
        return tuple(
            ParsedUnit(
                kind=row[0],
                source_index=int(row[1]),
                section_path=row[2],
                text=row[3],
                source_start=row[4],
                source_end=row[5],
            )
            for row in rows
        )

    def claim_chunk(
        self, version_id: UUID, *, lease_seconds: int
    ) -> tuple[UUID, int] | None:
        with self._connection.transaction():
            with self._connection.cursor() as cursor:
                cursor.execute(
                    """
                    SELECT id, status, attempt, max_attempts, fencing_token,
                        lease_expires_at > clock_timestamp()
                    FROM ai.policy_processing_run
                    WHERE policy_version_id = %s AND stage = 'CHUNK'
                    FOR UPDATE
                    """,
                    (version_id,),
                )
                row = cursor.fetchone()
                if row is None:
                    raise IngestionStateConflict("policy chunk run is unavailable")
                if row[1] == "SUCCEEDED":
                    return None
                if row[1] == "RUNNING" and row[5] is True:
                    return None
                if row[1] not in ("QUEUED", "RETRYABLE_FAILED", "RUNNING"):
                    return None
                if int(row[2]) >= int(row[3]):
                    cursor.execute(
                        """
                        UPDATE ai.policy_processing_run
                        SET status = 'FAILED', safe_failure_code = 'RETRY_EXHAUSTED',
                            lease_expires_at = NULL, completed_at = clock_timestamp(),
                            updated_at = clock_timestamp()
                        WHERE id = %s
                        """,
                        (row[0],),
                    )
                    cursor.execute(
                        "UPDATE ai.policy_document_version "
                        "SET status = 'PROCESSING_FAILED' "
                        "WHERE id = %s AND status = 'PROCESSING'",
                        (version_id,),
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
                    WHERE id = %s RETURNING id, fencing_token
                    """,
                    (lease_seconds, row[0]),
                )
                claim = cursor.fetchone()
                if claim is None:
                    raise IngestionStateConflict("policy chunk lease was not claimed")
                return claim[0], int(claim[1])

    def finish_chunk_failure(
        self, version_id: UUID, run_id: UUID, fence: int, code: str
    ) -> None:
        with self._connection.transaction():
            with self._connection.cursor() as cursor:
                cursor.execute(
                    """
                    UPDATE ai.policy_processing_run
                    SET status = 'FAILED', safe_failure_code = %s,
                        lease_expires_at = NULL, completed_at = clock_timestamp(),
                        updated_at = clock_timestamp()
                    WHERE id = %s AND policy_version_id = %s AND status = 'RUNNING'
                        AND fencing_token = %s AND lease_expires_at > clock_timestamp()
                    """,
                    (code, run_id, version_id, fence),
                )
                if cursor.rowcount != 1:
                    raise IngestionStateConflict("policy chunk lease is stale")
                cursor.execute(
                    "UPDATE ai.policy_document_version "
                    "SET status = 'PROCESSING_FAILED' "
                    "WHERE id = %s AND status = 'PROCESSING'",
                    (version_id,),
                )

    def finish_review_ready(self, version_id: UUID) -> bool:
        with self._connection.transaction():
            with self._connection.cursor() as cursor:
                cursor.execute(
                    """
                    UPDATE ai.policy_document_version
                    SET status = 'REVIEW_REQUIRED'
                    WHERE id = %s AND status = 'PROCESSING'
                        AND EXISTS (
                            SELECT 1 FROM ai.policy_processing_run
                            WHERE policy_version_id = %s AND stage = 'PARSE'
                                AND status = 'SUCCEEDED'
                        )
                        AND EXISTS (
                            SELECT 1 FROM ai.policy_processing_run AS r
                            JOIN ai.policy_chunk AS c
                              ON c.policy_version_id = r.policy_version_id
                            WHERE r.policy_version_id = %s AND r.stage = 'CHUNK'
                                AND r.status = 'SUCCEEDED'
                        )
                    RETURNING id
                    """,
                    (version_id, version_id, version_id),
                )
                return cursor.fetchone() is not None
