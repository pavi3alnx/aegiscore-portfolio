"""Transactional persistence for authenticated policy administration."""

from __future__ import annotations

import hashlib
import json
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any, cast
from uuid import UUID, uuid4

from psycopg import Connection
from psycopg.types.json import Jsonb

from app.policies.api_models import CategoryAssignment
from app.policies.chunking import PolicyChunk
from app.policies.parser import validate_sha256
from app.policies.repository import _chunk_from_row


class PolicyAdminError(RuntimeError):
    """Base for safe, content-free policy administration errors."""


class PolicyNotFound(PolicyAdminError):
    """The requested policy object does not exist."""


class PolicyStateConflict(PolicyAdminError):
    """The expected immutable policy or lifecycle state changed."""


class PolicyReplayConflict(PolicyAdminError):
    """A client request ID was reused with different input."""


class PolicyRateLimited(PolicyAdminError):
    """The actor reached the configured policy upload limit."""


@dataclass(frozen=True)
class PolicyUpload:
    document_id: UUID
    version_id: UUID
    version: int
    status: str
    source_sha256: str
    parser_version: str
    chunker_version: str
    original_bytes: bytes
    media_type: str
    display_filename: str


def _fingerprint(operation: str, payload: Mapping[str, object]) -> bytes:
    data = json.dumps(
        {"operation": operation, "payload": payload},
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    ).encode("utf-8")
    return hashlib.sha256(data).digest()


def _event(
    cursor: Any,
    *,
    actor_id: UUID,
    action: str,
    document_id: UUID | None = None,
    policy_version_id: UUID | None = None,
    source_sha256: bytes | None = None,
    metadata: Mapping[str, object] | None = None,
) -> UUID:
    event_id = uuid4()
    cursor.execute(
        """
        INSERT INTO ai.policy_admin_event (
            id, actor_id, action, document_id, policy_version_id,
            source_sha256, metadata
        ) VALUES (%s, %s, %s, %s, %s, %s, %s)
        """,
        (
            event_id,
            actor_id,
            action,
            document_id,
            policy_version_id,
            source_sha256,
            Jsonb(dict(metadata or {})),
        ),
    )
    return event_id


def _request_replay(
    cursor: Any,
    *,
    actor_id: UUID,
    operation: str,
    client_request_id: UUID,
    fingerprint: bytes,
) -> Mapping[str, object] | None:
    if not operation or len(operation) > 80 or len(fingerprint) != 32:
        raise ValueError("policy request replay identity is invalid")
    cursor.execute(
        "SELECT pg_advisory_xact_lock(hashtextextended(%s, 0))",
        (f"policy:{actor_id}:{operation}:{client_request_id}",),
    )
    cursor.execute(
        """
        SELECT request_fingerprint, status, response, expires_at > clock_timestamp()
        FROM ai.client_request_replay
        WHERE owner_id = %s AND operation = %s AND client_request_id = %s
        FOR UPDATE
        """,
        (actor_id, operation, client_request_id),
    )
    existing = cursor.fetchone()
    if existing is not None and existing[3] is True:
        if bytes(existing[0]) != fingerprint:
            raise PolicyReplayConflict(
                "client request ID was reused with different input"
            )
        if existing[1] != "COMPLETED" or not isinstance(existing[2], dict):
            raise PolicyStateConflict("the policy operation is still in progress")
        return cast(Mapping[str, object], existing[2])
    if existing is None:
        cursor.execute(
            """
            INSERT INTO ai.client_request_replay (
                id, owner_id, operation, client_request_id, request_fingerprint,
                status, response, created_at, expires_at
            ) VALUES (%s, %s, %s, %s, %s, 'IN_PROGRESS', NULL,
                clock_timestamp(), clock_timestamp() + interval '1 day')
            """,
            (uuid4(), actor_id, operation, client_request_id, fingerprint),
        )
    else:
        cursor.execute(
            """
            UPDATE ai.client_request_replay
            SET request_fingerprint = %s, status = 'IN_PROGRESS', response = NULL,
                created_at = clock_timestamp(),
                expires_at = clock_timestamp() + interval '1 day'
            WHERE owner_id = %s AND operation = %s AND client_request_id = %s
            """,
            (fingerprint, actor_id, operation, client_request_id),
        )
    return None


def _finish_replay(
    cursor: Any,
    *,
    actor_id: UUID,
    operation: str,
    client_request_id: UUID,
    fingerprint: bytes,
    response: Mapping[str, object],
) -> None:
    cursor.execute(
        """
        UPDATE ai.client_request_replay
        SET status = 'COMPLETED', response = %s,
            expires_at = clock_timestamp() + interval '1 day'
        WHERE owner_id = %s AND operation = %s AND client_request_id = %s
            AND request_fingerprint = %s AND status = 'IN_PROGRESS'
        """,
        (Jsonb(dict(response)), actor_id, operation, client_request_id, fingerprint),
    )


def _lock_policy_document(cursor: Any, document_id: UUID) -> None:
    """Serialize document-level lifecycle changes without UPDATE privileges.

    Policy document rows are immutable after creation. PostgreSQL requires an
    UPDATE privilege for ``SELECT ... FOR UPDATE`` even when a caller only
    wants a lock, so use a transaction-scoped advisory lock for operations that
    coordinate version creation, archive, or deletion requests.
    """

    cursor.execute(
        "SELECT pg_advisory_xact_lock(hashtextextended(%s, 0))",
        (f"policy-document:{document_id}",),
    )
    if cursor.rowcount != 1:
        raise PolicyStateConflict("the client replay reservation changed")


def _safe_filename(value: str) -> str:
    basename = value.replace("\\", "/").rsplit("/", 1)[-1]
    clean = "".join(
        character
        for character in basename
        if character.isprintable() and character not in ("/", "\\")
    ).strip()
    if not clean or len(clean) > 255 or clean in (".", ".."):
        raise ValueError("policy filename is invalid")
    return clean


class PolicyAdminRepository:
    """Operate only on AI-owned rows after an admin session and DB guard."""

    def __init__(self, connection: Connection[Any]) -> None:
        self._connection = connection

    def create_upload(
        self,
        actor_id: UUID,
        client_request_id: UUID,
        *,
        filename: str,
        media_type: str,
        original_bytes: bytes,
        upload_limit_per_hour: int,
    ) -> tuple[Mapping[str, object], bool]:
        if not original_bytes or upload_limit_per_hour < 1:
            raise ValueError("policy upload is invalid")
        safe_name = _safe_filename(filename)
        source_hash = hashlib.sha256(original_bytes).digest()
        source_hex = source_hash.hex()
        operation = "policy-upload"
        fingerprint = _fingerprint(
            operation,
            {
                "filename": safe_name,
                "mediaType": media_type,
                "sourceSha256": source_hex,
            },
        )
        with self._connection.transaction():
            with self._connection.cursor() as cursor:
                replay = _request_replay(
                    cursor,
                    actor_id=actor_id,
                    operation=operation,
                    client_request_id=client_request_id,
                    fingerprint=fingerprint,
                )
                if replay is not None:
                    return replay, True
                cursor.execute(
                    "SELECT pg_advisory_xact_lock(hashtextextended(%s, 0))",
                    (f"policy-upload-rate:{actor_id}",),
                )
                cursor.execute(
                    """
                    SELECT count(*) FROM ai.policy_admin_event
                    WHERE actor_id = %s AND action = 'UPLOAD'
                        AND created_at > clock_timestamp() - interval '1 hour'
                    """,
                    (actor_id,),
                )
                count = cursor.fetchone()
                if count is None or int(count[0]) >= upload_limit_per_hour:
                    raise PolicyRateLimited("policy upload rate limit was reached")
                document_id = uuid4()
                version_id = uuid4()
                cursor.execute(
                    "INSERT INTO ai.policy_document (id, created_by) VALUES (%s, %s)",
                    (document_id, actor_id),
                )
                cursor.execute(
                    """
                    INSERT INTO ai.policy_document_version (
                        id, document_id, version, status, original_bytes,
                        display_filename, media_type, source_sha256, uploaded_by,
                        audience, parser_version, chunker_version
                    ) VALUES (
                        %s, %s, 1, 'UPLOADED', %s, %s, %s, %s, %s,
                        'synthetic-test-only', 'policy-parser-v1',
                        'policy-chunker-v1'
                    )
                    """,
                    (
                        version_id,
                        document_id,
                        original_bytes,
                        safe_name,
                        media_type,
                        source_hash,
                        actor_id,
                    ),
                )
                _event(
                    cursor,
                    actor_id=actor_id,
                    action="UPLOAD",
                    document_id=document_id,
                    policy_version_id=version_id,
                    source_sha256=source_hash,
                    metadata={
                        "mediaType": media_type,
                        "byteCount": len(original_bytes),
                    },
                )
                response = {
                    "documentId": str(document_id),
                    "versionId": str(version_id),
                    "version": 1,
                    "status": "UPLOADED",
                }
                _finish_replay(
                    cursor,
                    actor_id=actor_id,
                    operation=operation,
                    client_request_id=client_request_id,
                    fingerprint=fingerprint,
                    response=response,
                )
                return response, False

    def create_version(
        self,
        actor_id: UUID,
        client_request_id: UUID,
        *,
        document_id: UUID,
        expected_parent_version: int,
        filename: str,
        media_type: str,
        original_bytes: bytes,
        upload_limit_per_hour: int,
    ) -> tuple[Mapping[str, object], bool]:
        """Create a new immutable version under an existing logical document."""

        if (
            not original_bytes
            or upload_limit_per_hour < 1
            or expected_parent_version < 1
        ):
            raise ValueError("policy version upload is invalid")
        safe_name = _safe_filename(filename)
        source_hash = hashlib.sha256(original_bytes).digest()
        operation = f"policy-version-upload:{document_id}"
        fingerprint = _fingerprint(
            operation,
            {
                "expectedParentVersion": expected_parent_version,
                "filename": safe_name,
                "mediaType": media_type,
                "sourceSha256": source_hash.hex(),
            },
        )
        with self._connection.transaction():
            with self._connection.cursor() as cursor:
                replay = _request_replay(
                    cursor,
                    actor_id=actor_id,
                    operation=operation,
                    client_request_id=client_request_id,
                    fingerprint=fingerprint,
                )
                if replay is not None:
                    return replay, True
                _lock_policy_document(cursor, document_id)
                cursor.execute(
                    "SELECT id FROM ai.policy_document WHERE id = %s",
                    (document_id,),
                )
                if cursor.fetchone() is None:
                    raise PolicyNotFound("policy document was not found")
                cursor.execute(
                    """
                    SELECT EXISTS (
                        SELECT 1 FROM ai.policy_admin_event
                        WHERE document_id = %s AND action = 'ARCHIVE'
                    )
                    """,
                    (document_id,),
                )
                archived = cursor.fetchone()
                if archived == (True,):
                    raise PolicyStateConflict(
                        "archived policy cannot receive a version"
                    )
                cursor.execute(
                    """
                    SELECT id, version, status, audience, parser_version,
                        chunker_version
                    FROM ai.policy_document_version
                    WHERE document_id = %s ORDER BY version DESC LIMIT 1 FOR UPDATE
                    """,
                    (document_id,),
                )
                parent = cursor.fetchone()
                if parent is None:
                    raise PolicyStateConflict("policy document has no parent version")
                if int(parent[1]) != expected_parent_version:
                    raise PolicyStateConflict("policy version precondition failed")
                if parent[2] not in ("PUBLISHED", "WITHDRAWN", "REJECTED"):
                    raise PolicyStateConflict(
                        "the latest policy version is not in a terminal review state"
                    )
                cursor.execute(
                    "SELECT pg_advisory_xact_lock(hashtextextended(%s, 0))",
                    (f"policy-upload-rate:{actor_id}",),
                )
                cursor.execute(
                    "SELECT count(*) FROM ai.policy_admin_event "
                    "WHERE actor_id = %s AND action = 'UPLOAD' "
                    "AND created_at > clock_timestamp() - interval '1 hour'",
                    (actor_id,),
                )
                count = cursor.fetchone()
                if count is None or int(count[0]) >= upload_limit_per_hour:
                    raise PolicyRateLimited("policy upload rate limit was reached")
                version_id = uuid4()
                version = int(parent[1]) + 1
                cursor.execute(
                    """
                    INSERT INTO ai.policy_document_version (
                        id, document_id, version, parent_version_id, status,
                        original_bytes, display_filename, media_type,
                        source_sha256, uploaded_by, audience, parser_version,
                        chunker_version
                    ) VALUES (
                        %s, %s, %s, %s, 'UPLOADED', %s, %s, %s, %s, %s, %s,
                        %s, %s
                    )
                    """,
                    (
                        version_id,
                        document_id,
                        version,
                        parent[0],
                        original_bytes,
                        safe_name,
                        media_type,
                        source_hash,
                        actor_id,
                        parent[3],
                        parent[4],
                        parent[5],
                    ),
                )
                _event(
                    cursor,
                    actor_id=actor_id,
                    action="UPLOAD",
                    document_id=document_id,
                    policy_version_id=version_id,
                    source_sha256=source_hash,
                    metadata={
                        "mediaType": media_type,
                        "byteCount": len(original_bytes),
                        "parentVersion": expected_parent_version,
                    },
                )
                response = {
                    "documentId": str(document_id),
                    "versionId": str(version_id),
                    "version": version,
                    "status": "UPLOADED",
                }
                _finish_replay(
                    cursor,
                    actor_id=actor_id,
                    operation=operation,
                    client_request_id=client_request_id,
                    fingerprint=fingerprint,
                    response=response,
                )
                return response, False

    def get_upload(self, version_id: UUID) -> PolicyUpload:
        with self._connection.cursor() as cursor:
            cursor.execute(
                """
                SELECT document_id, id, version, status, encode(source_sha256, 'hex'),
                    parser_version, chunker_version, original_bytes, media_type,
                    display_filename
                FROM ai.policy_document_version WHERE id = %s
                """,
                (version_id,),
            )
            row = cursor.fetchone()
        if row is None:
            raise PolicyNotFound("policy version was not found")
        value = cast(tuple[Any, ...], row)
        return PolicyUpload(
            document_id=value[0],
            version_id=value[1],
            version=int(value[2]),
            status=value[3],
            source_sha256=value[4],
            parser_version=value[5],
            chunker_version=value[6],
            original_bytes=bytes(value[7]),
            media_type=value[8],
            display_filename=value[9],
        )

    def begin_processing(
        self,
        actor_id: UUID,
        client_request_id: UUID,
        *,
        version_id: UUID,
        expected_version: int,
    ) -> tuple[Mapping[str, object], bool]:
        operation = f"policy-process:{version_id}"
        fingerprint = _fingerprint(
            operation,
            {"versionId": str(version_id), "expectedVersion": expected_version},
        )
        with self._connection.transaction():
            with self._connection.cursor() as cursor:
                replay = _request_replay(
                    cursor,
                    actor_id=actor_id,
                    operation=operation,
                    client_request_id=client_request_id,
                    fingerprint=fingerprint,
                )
                if replay is not None:
                    return replay, True
                cursor.execute(
                    """
                    SELECT document_id, version, status, source_sha256,
                        parser_version, chunker_version
                    FROM ai.policy_document_version WHERE id = %s FOR UPDATE
                    """,
                    (version_id,),
                )
                version = cursor.fetchone()
                if version is None:
                    raise PolicyNotFound("policy version was not found")
                if int(version[1]) != expected_version:
                    raise PolicyStateConflict("policy version precondition failed")
                source = bytes(version[3])
                if version[2] == "UPLOADED":
                    cursor.execute(
                        "UPDATE ai.policy_document_version SET status = 'PROCESSING' "
                        "WHERE id = %s AND status = 'UPLOADED'",
                        (version_id,),
                    )
                    if cursor.rowcount != 1:
                        raise PolicyStateConflict("policy processing state changed")
                    run_id = uuid4()
                    cursor.execute(
                        """
                        INSERT INTO ai.policy_processing_run (
                            id, policy_version_id, stage, idempotency_key,
                            source_sha256, tool_version
                        ) VALUES (%s, %s, 'PARSE', %s, %s, %s)
                        """,
                        (
                            run_id,
                            version_id,
                            f"parse-{version_id}-{bytes(source).hex()}-{version[4]}",
                            source,
                            version[4],
                        ),
                    )
                elif version[2] == "PROCESSING":
                    cursor.execute(
                        """
                        SELECT id FROM ai.policy_processing_run
                        WHERE policy_version_id = %s AND stage = 'PARSE'
                        """,
                        (version_id,),
                    )
                    row = cursor.fetchone()
                    if row is None:
                        raise PolicyStateConflict("policy parse run is unavailable")
                    run_id = row[0]
                elif version[2] in ("REVIEW_REQUIRED", "PUBLISHED", "WITHDRAWN"):
                    response = {
                        "versionId": str(version_id),
                        "status": version[2],
                        "runId": None,
                    }
                    _finish_replay(
                        cursor,
                        actor_id=actor_id,
                        operation=operation,
                        client_request_id=client_request_id,
                        fingerprint=fingerprint,
                        response=response,
                    )
                    return response, False
                else:
                    raise PolicyStateConflict("policy version cannot be processed")
                response = {
                    "versionId": str(version_id),
                    "status": "PROCESSING",
                    "runId": str(run_id),
                }
                _finish_replay(
                    cursor,
                    actor_id=actor_id,
                    operation=operation,
                    client_request_id=client_request_id,
                    fingerprint=fingerprint,
                    response=response,
                )
                return response, False

    def list_documents(
        self, *, cursor_id: UUID | None, include_archived: bool, limit: int
    ) -> tuple[list[dict[str, object]], str | None]:
        with self._connection.cursor() as cursor:
            cursor.execute(
                """
                SELECT d.id, d.created_at,
                    EXISTS (
                        SELECT 1 FROM ai.policy_admin_event AS archived
                        WHERE archived.document_id = d.id
                            AND archived.action = 'ARCHIVE'
                    ) AS is_archived
                FROM ai.policy_document AS d
                WHERE (%s OR NOT EXISTS (
                    SELECT 1 FROM ai.policy_admin_event AS archived
                    WHERE archived.document_id = d.id AND archived.action = 'ARCHIVE'
                ))
                AND (%s::uuid IS NULL OR (d.created_at, d.id) < (
                    SELECT c.created_at, c.id FROM ai.policy_document AS c
                    WHERE c.id = %s::uuid
                ))
                ORDER BY d.created_at DESC, d.id DESC LIMIT %s
                """,
                (include_archived, cursor_id, cursor_id, limit + 1),
            )
            document_rows = cursor.fetchall()
            has_more = len(document_rows) > limit
            selected = document_rows[:limit]
            document_ids = [row[0] for row in selected]
            versions: dict[UUID, list[dict[str, object]]] = {
                item: [] for item in document_ids
            }
            if document_ids:
                cursor.execute(
                    """
                    SELECT id, document_id, version, status, display_filename,
                        media_type, encode(source_sha256, 'hex'), parser_version,
                        chunker_version, audience, effective_from, effective_until,
                        created_at
                    FROM ai.policy_document_version
                    WHERE document_id = ANY(%s)
                    ORDER BY document_id, version DESC
                    """,
                    (document_ids,),
                )
                for row in cursor.fetchall():
                    versions[row[1]].append(self._version_summary(row))
        documents = [
            {
                "id": str(row[0]),
                "createdAt": row[1].isoformat(),
                "archived": bool(row[2]),
                "versions": versions[row[0]],
            }
            for row in selected
        ]
        next_cursor = str(selected[-1][0]) if has_more and selected else None
        return documents, next_cursor

    @staticmethod
    def _version_summary(row: tuple[Any, ...]) -> dict[str, object]:
        return {
            "id": str(row[0]),
            "version": int(row[2]),
            "status": row[3],
            "displayFilename": row[4],
            "mediaType": row[5],
            "sourceSha256": row[6],
            "parserVersion": row[7],
            "chunkerVersion": row[8],
            "audience": row[9],
            "effectiveFrom": row[10].isoformat() if row[10] else None,
            "effectiveUntil": row[11].isoformat() if row[11] else None,
            "createdAt": row[12].isoformat(),
        }

    def get_document(self, document_id: UUID) -> dict[str, object]:
        with self._connection.cursor() as cursor:
            cursor.execute(
                """
                SELECT d.id, d.created_at, EXISTS (
                    SELECT 1 FROM ai.policy_admin_event AS e
                    WHERE e.document_id = d.id AND e.action = 'ARCHIVE'
                ) FROM ai.policy_document AS d WHERE d.id = %s
                """,
                (document_id,),
            )
            document = cursor.fetchone()
            if document is None:
                raise PolicyNotFound("policy document was not found")
            cursor.execute(
                """
                SELECT id, document_id, version, status, display_filename,
                    media_type, encode(source_sha256, 'hex'), parser_version,
                    chunker_version, audience, effective_from, effective_until,
                    created_at
                FROM ai.policy_document_version
                WHERE document_id = %s ORDER BY version DESC
                """,
                (document_id,),
            )
            versions = [self._version_summary(row) for row in cursor.fetchall()]
            cursor.execute(
                """
                SELECT id, action, actor_id, created_at, metadata
                FROM ai.policy_admin_event WHERE document_id = %s
                ORDER BY created_at, id
                """,
                (document_id,),
            )
            events = [
                {
                    "id": str(row[0]),
                    "action": row[1],
                    "actorId": str(row[2]),
                    "createdAt": row[3].isoformat(),
                    "metadata": row[4],
                }
                for row in cursor.fetchall()
            ]
        return {
            "document": {
                "id": str(document[0]),
                "createdAt": document[1].isoformat(),
                "archived": bool(document[2]),
                "versions": versions,
            },
            "events": events,
        }

    def get_processing_status(self, version_id: UUID) -> dict[str, object]:
        with self._connection.cursor() as cursor:
            cursor.execute(
                "SELECT status FROM ai.policy_document_version WHERE id = %s",
                (version_id,),
            )
            version = cursor.fetchone()
            if version is None:
                raise PolicyNotFound("policy version was not found")
            cursor.execute(
                """
                SELECT id, stage, status, attempt, safe_failure_code
                FROM ai.policy_processing_run WHERE policy_version_id = %s
                ORDER BY created_at, id
                """,
                (version_id,),
            )
            runs = [
                {
                    "id": str(row[0]),
                    "stage": row[1],
                    "status": row[2],
                    "attempt": int(row[3]),
                    "safeFailureCode": row[4],
                }
                for row in cursor.fetchall()
            ]
        return {"versionId": str(version_id), "status": version[0], "runs": runs}

    def get_extracted_units(
        self, version_id: UUID, *, after_source_index: int, limit: int
    ) -> tuple[list[dict[str, object]], int | None]:
        with self._connection.cursor() as cursor:
            cursor.execute(
                "SELECT status FROM ai.policy_document_version WHERE id = %s",
                (version_id,),
            )
            version = cursor.fetchone()
            if version is None:
                raise PolicyNotFound("policy version was not found")
            if version[0] not in ("REVIEW_REQUIRED", "PUBLISHED", "WITHDRAWN"):
                raise PolicyStateConflict("extracted content is not ready for review")
            cursor.execute(
                """
                SELECT source_index, unit_kind, section_path, unit_text,
                    source_start, source_end
                FROM ai.policy_extracted_unit
                WHERE policy_version_id = %s AND source_index > %s
                ORDER BY source_index LIMIT %s
                """,
                (version_id, after_source_index, limit + 1),
            )
            rows = cursor.fetchall()
        has_more = len(rows) > limit
        selected = rows[:limit]
        return (
            [
                {
                    "sourceIndex": int(row[0]),
                    "kind": row[1],
                    "sectionPath": row[2],
                    "text": row[3],
                    "sourceStart": row[4],
                    "sourceEnd": row[5],
                }
                for row in selected
            ],
            int(selected[-1][0]) if has_more and selected else None,
        )

    def get_chunks(
        self, version_id: UUID, *, after_ordinal: int, limit: int
    ) -> tuple[list[dict[str, object]], int | None, str | None]:
        with self._connection.cursor() as cursor:
            cursor.execute(
                "SELECT status, encode(source_sha256, 'hex') "
                "FROM ai.policy_document_version WHERE id = %s",
                (version_id,),
            )
            version = cursor.fetchone()
            if version is None:
                raise PolicyNotFound("policy version was not found")
            if version[0] not in ("REVIEW_REQUIRED", "PUBLISHED", "WITHDRAWN"):
                raise PolicyStateConflict("chunks are not ready for review")
            cursor.execute(
                """
                SELECT id, policy_version_id, ordinal, source_sha256,
                    chunker_version, source_unit_kind, source_unit_start,
                    source_unit_end, section_path, page_start, page_end,
                    source_start, source_end, chunk_text, chunk_sha256
                FROM ai.policy_chunk
                WHERE policy_version_id = %s AND ordinal > %s
                ORDER BY ordinal LIMIT %s
                """,
                (version_id, after_ordinal, limit + 1),
            )
            rows = cursor.fetchall()
        has_more = len(rows) > limit
        selected = rows[:limit]
        chunks = [
            self._chunk_view(_chunk_from_row(cast(tuple[Any, ...], row)))
            for row in selected
        ]
        next_cursor = int(selected[-1][2]) if has_more and selected else None
        return chunks, next_cursor, version[1]

    @staticmethod
    def _chunk_view(chunk: PolicyChunk) -> dict[str, object]:
        return {
            "id": str(chunk.id),
            "ordinal": chunk.ordinal,
            "sectionPath": chunk.section_path,
            "sourceUnitKind": chunk.source_unit_kind,
            "sourceUnitStart": chunk.source_unit_start,
            "sourceUnitEnd": chunk.source_unit_end,
            "pageStart": chunk.page_start,
            "pageEnd": chunk.page_end,
            "sourceStart": chunk.source_start,
            "sourceEnd": chunk.source_end,
            "text": chunk.text,
            "chunkSha256": chunk.chunk_sha256,
        }

    def review_token(self, version_id: UUID) -> str:
        with self._connection.transaction():
            with self._connection.cursor() as cursor:
                record = self._load_version_for_update(cursor, version_id)
                chunks = self._review_chunks(cursor, version_id)
                categories = self._categories(cursor, version_id)
            return _review_digest(bytes(record[3]).hex(), chunks, categories)

    def assign_categories(
        self,
        actor_id: UUID,
        client_request_id: UUID,
        *,
        version_id: UUID,
        expected_version: int,
        categories: Sequence[CategoryAssignment],
    ) -> tuple[Mapping[str, object], bool]:
        operation = f"policy-categories:{version_id}"
        normalized = [
            {"category": item.category, "authoritative": item.authoritative}
            for item in categories
        ]
        fingerprint = _fingerprint(
            operation,
            {"expectedVersion": expected_version, "categories": normalized},
        )
        with self._connection.transaction():
            with self._connection.cursor() as cursor:
                replay = _request_replay(
                    cursor,
                    actor_id=actor_id,
                    operation=operation,
                    client_request_id=client_request_id,
                    fingerprint=fingerprint,
                )
                if replay is not None:
                    return replay, True
                version = self._load_version_for_update(cursor, version_id)
                self._check_version(version, expected_version)
                if version[4] != "REVIEW_REQUIRED":
                    raise PolicyStateConflict(
                        "categories can be assigned only after processing"
                    )
                if self._has_approval_review(cursor, version_id):
                    raise PolicyStateConflict(
                        "review already fixed the category assignment"
                    )
                if not categories or len({item.category for item in categories}) != len(
                    categories
                ):
                    raise ValueError("category assignments are invalid")
                for item in categories:
                    if not item.category.strip():
                        raise ValueError("category assignments are invalid")
                    cursor.execute(
                        """
                        INSERT INTO ai.policy_category_assignment (
                            id, policy_version_id, category, authoritative, assigned_by
                        ) VALUES (%s, %s, %s, %s, %s)
                        """,
                        (
                            uuid4(),
                            version_id,
                            item.category,
                            item.authoritative,
                            actor_id,
                        ),
                    )
                _event(
                    cursor,
                    actor_id=actor_id,
                    action="CATEGORY_ASSIGN",
                    document_id=version[0],
                    policy_version_id=version_id,
                    source_sha256=bytes(version[3]),
                    metadata={"categories": normalized},
                )
                if any(item.authoritative for item in categories):
                    _event(
                        cursor,
                        actor_id=actor_id,
                        action="AUTHORITY_MARK",
                        document_id=version[0],
                        policy_version_id=version_id,
                        source_sha256=bytes(version[3]),
                        metadata={
                            "categories": [
                                item.category
                                for item in categories
                                if item.authoritative
                            ]
                        },
                    )
                response = {"versionId": str(version_id), "categories": normalized}
                _finish_replay(
                    cursor,
                    actor_id=actor_id,
                    operation=operation,
                    client_request_id=client_request_id,
                    fingerprint=fingerprint,
                    response=response,
                )
                return response, False

    def review(
        self,
        actor_id: UUID,
        client_request_id: UUID,
        *,
        version_id: UUID,
        expected_version: int,
        source_sha256: str,
        review_token: str,
        decision: str,
        rationale: str | None,
    ) -> tuple[Mapping[str, object], bool]:
        operation = f"policy-review:{version_id}"
        fingerprint = _fingerprint(
            operation,
            {
                "expectedVersion": expected_version,
                "sourceSha256": source_sha256,
                "reviewToken": review_token,
                "decision": decision,
                "rationale": rationale,
            },
        )
        with self._connection.transaction():
            with self._connection.cursor() as cursor:
                replay = _request_replay(
                    cursor,
                    actor_id=actor_id,
                    operation=operation,
                    client_request_id=client_request_id,
                    fingerprint=fingerprint,
                )
                if replay is not None:
                    return replay, True
                version = self._load_version_for_update(cursor, version_id)
                self._check_version(version, expected_version)
                actual_source = bytes(version[3]).hex()
                actual_token = _review_digest(
                    actual_source,
                    self._review_chunks(cursor, version_id),
                    self._categories(cursor, version_id),
                )
                if (
                    version[4] != "REVIEW_REQUIRED"
                    or actual_source != source_sha256
                    or actual_token != review_token
                ):
                    raise PolicyStateConflict("review content changed or is not ready")
                if decision == "REJECT":
                    cursor.execute(
                        "UPDATE ai.policy_document_version SET status = 'REJECTED' "
                        "WHERE id = %s AND status = 'REVIEW_REQUIRED'",
                        (version_id,),
                    )
                    if cursor.rowcount != 1:
                        raise PolicyStateConflict("policy review state changed")
                _event(
                    cursor,
                    actor_id=actor_id,
                    action="REVIEW",
                    document_id=version[0],
                    policy_version_id=version_id,
                    source_sha256=bytes(version[3]),
                    metadata={
                        "decision": decision,
                        "reviewToken": review_token,
                        "rationale": rationale,
                    },
                )
                response = {
                    "versionId": str(version_id),
                    "status": "REJECTED" if decision == "REJECT" else "REVIEW_REQUIRED",
                    "decision": decision,
                }
                _finish_replay(
                    cursor,
                    actor_id=actor_id,
                    operation=operation,
                    client_request_id=client_request_id,
                    fingerprint=fingerprint,
                    response=response,
                )
                return response, False

    def publish(
        self,
        actor_id: UUID,
        client_request_id: UUID,
        *,
        version_id: UUID,
        expected_version: int,
        source_sha256: str,
        review_token: str,
        effective_from: datetime,
        effective_until: datetime | None,
    ) -> tuple[Mapping[str, object], bool]:
        operation = f"policy-publish:{version_id}"
        fingerprint = _fingerprint(
            operation,
            {
                "expectedVersion": expected_version,
                "sourceSha256": source_sha256,
                "reviewToken": review_token,
                "effectiveFrom": effective_from.astimezone(UTC).isoformat(),
                "effectiveUntil": effective_until.astimezone(UTC).isoformat()
                if effective_until
                else None,
            },
        )
        with self._connection.transaction():
            with self._connection.cursor() as cursor:
                replay = _request_replay(
                    cursor,
                    actor_id=actor_id,
                    operation=operation,
                    client_request_id=client_request_id,
                    fingerprint=fingerprint,
                )
                if replay is not None:
                    return replay, True
                version = self._load_version_for_update(cursor, version_id)
                self._check_version(version, expected_version)
                actual_source = bytes(version[3]).hex()
                actual_token = _review_digest(
                    actual_source,
                    self._review_chunks(cursor, version_id),
                    self._categories(cursor, version_id),
                )
                if (
                    version[4] != "REVIEW_REQUIRED"
                    or source_sha256 != actual_source
                    or review_token != actual_token
                ):
                    raise PolicyStateConflict("publication precondition failed")
                cursor.execute(
                    """
                    SELECT actor_id, created_at FROM ai.policy_admin_event
                    WHERE policy_version_id = %s AND action = 'REVIEW'
                        AND metadata->>'decision' = 'APPROVE'
                        AND metadata->>'reviewToken' = %s
                    ORDER BY created_at DESC, id DESC LIMIT 1
                    """,
                    (version_id, review_token),
                )
                review = cursor.fetchone()
                if review is None:
                    raise PolicyStateConflict("an exact approval review is required")
                cursor.execute(
                    """
                    UPDATE ai.policy_document_version
                    SET status = 'PUBLISHED', effective_from = %s, effective_until = %s,
                        reviewed_by = %s, reviewed_at = %s,
                        published_at = clock_timestamp()
                    WHERE id = %s AND status = 'REVIEW_REQUIRED'
                    RETURNING published_at
                    """,
                    (effective_from, effective_until, review[0], review[1], version_id),
                )
                published = cursor.fetchone()
                if published is None:
                    raise PolicyStateConflict("policy publication state changed")
                _event(
                    cursor,
                    actor_id=actor_id,
                    action="PUBLISH",
                    document_id=version[0],
                    policy_version_id=version_id,
                    source_sha256=bytes(version[3]),
                    metadata={
                        "reviewToken": review_token,
                        "effectiveFrom": effective_from.astimezone(UTC).isoformat(),
                        "effectiveUntil": effective_until.astimezone(UTC).isoformat()
                        if effective_until
                        else None,
                    },
                )
                response = {
                    "versionId": str(version_id),
                    "status": "PUBLISHED",
                    "publishedAt": published[0].isoformat(),
                }
                _finish_replay(
                    cursor,
                    actor_id=actor_id,
                    operation=operation,
                    client_request_id=client_request_id,
                    fingerprint=fingerprint,
                    response=response,
                )
                return response, False

    def withdraw(
        self,
        actor_id: UUID,
        client_request_id: UUID,
        *,
        version_id: UUID,
        expected_version: int,
        source_sha256: str,
    ) -> tuple[Mapping[str, object], bool]:
        operation = f"policy-withdraw:{version_id}"
        fingerprint = _fingerprint(
            operation,
            {"expectedVersion": expected_version, "sourceSha256": source_sha256},
        )
        with self._connection.transaction():
            with self._connection.cursor() as cursor:
                replay = _request_replay(
                    cursor,
                    actor_id=actor_id,
                    operation=operation,
                    client_request_id=client_request_id,
                    fingerprint=fingerprint,
                )
                if replay is not None:
                    return replay, True
                version = self._load_version_for_update(cursor, version_id)
                self._check_version(version, expected_version)
                if (
                    version[4] != "PUBLISHED"
                    or bytes(version[3]).hex() != source_sha256
                ):
                    raise PolicyStateConflict("withdrawal precondition failed")
                cursor.execute(
                    """
                    UPDATE ai.policy_document_version SET status = 'WITHDRAWN',
                        withdrawn_at = clock_timestamp()
                    WHERE id = %s AND status = 'PUBLISHED' RETURNING withdrawn_at
                    """,
                    (version_id,),
                )
                result = cursor.fetchone()
                if result is None:
                    raise PolicyStateConflict("policy withdrawal state changed")
                _event(
                    cursor,
                    actor_id=actor_id,
                    action="WITHDRAW",
                    document_id=version[0],
                    policy_version_id=version_id,
                    source_sha256=bytes(version[3]),
                    metadata={"expectedVersion": expected_version},
                )
                response = {
                    "versionId": str(version_id),
                    "status": "WITHDRAWN",
                    "withdrawnAt": result[0].isoformat(),
                }
                _finish_replay(
                    cursor,
                    actor_id=actor_id,
                    operation=operation,
                    client_request_id=client_request_id,
                    fingerprint=fingerprint,
                    response=response,
                )
                return response, False

    def archive(
        self, actor_id: UUID, client_request_id: UUID, document_id: UUID
    ) -> tuple[Mapping[str, object], bool]:
        operation = f"policy-archive:{document_id}"
        fingerprint = _fingerprint(operation, {"documentId": str(document_id)})
        with self._connection.transaction():
            with self._connection.cursor() as cursor:
                replay = _request_replay(
                    cursor,
                    actor_id=actor_id,
                    operation=operation,
                    client_request_id=client_request_id,
                    fingerprint=fingerprint,
                )
                if replay is not None:
                    return replay, True
                _lock_policy_document(cursor, document_id)
                cursor.execute(
                    "SELECT id FROM ai.policy_document WHERE id = %s",
                    (document_id,),
                )
                if cursor.fetchone() is None:
                    raise PolicyNotFound("policy document was not found")
                cursor.execute(
                    "SELECT id FROM ai.policy_admin_event "
                    "WHERE document_id = %s AND action = 'ARCHIVE' LIMIT 1",
                    (document_id,),
                )
                if cursor.fetchone() is not None:
                    raise PolicyStateConflict("policy document is already archived")
                event_id = _event(
                    cursor,
                    actor_id=actor_id,
                    action="ARCHIVE",
                    document_id=document_id,
                    metadata={"archived": True},
                )
                response = {
                    "documentId": str(document_id),
                    "archived": True,
                    "eventId": str(event_id),
                }
                _finish_replay(
                    cursor,
                    actor_id=actor_id,
                    operation=operation,
                    client_request_id=client_request_id,
                    fingerprint=fingerprint,
                    response=response,
                )
                return response, False

    def request_deletion(
        self, actor_id: UUID, client_request_id: UUID, document_id: UUID
    ) -> tuple[Mapping[str, object], bool]:
        operation = f"policy-delete-request:{document_id}"
        fingerprint = _fingerprint(operation, {"documentId": str(document_id)})
        with self._connection.transaction():
            with self._connection.cursor() as cursor:
                replay = _request_replay(
                    cursor,
                    actor_id=actor_id,
                    operation=operation,
                    client_request_id=client_request_id,
                    fingerprint=fingerprint,
                )
                if replay is not None:
                    return replay, True
                _lock_policy_document(cursor, document_id)
                cursor.execute(
                    "SELECT id FROM ai.policy_document WHERE id = %s",
                    (document_id,),
                )
                if cursor.fetchone() is None:
                    raise PolicyNotFound("policy document was not found")
                cursor.execute(
                    """
                    SELECT EXISTS (
                        SELECT 1 FROM ai.policy_admin_event AS held
                        WHERE held.document_id = %s AND held.action = 'LEGAL_HOLD_SET'
                            AND NOT EXISTS (
                                SELECT 1 FROM ai.policy_admin_event AS released
                                WHERE released.document_id = held.document_id
                                    AND released.action = 'LEGAL_HOLD_RELEASE'
                                    AND released.created_at > held.created_at
                            )
                    )
                    """,
                    (document_id,),
                )
                held = cursor.fetchone()
                if held == (True,):
                    raise PolicyStateConflict("policy document is under legal hold")
                cursor.execute(
                    """
                    SELECT id FROM ai.policy_admin_event
                    WHERE document_id = %s AND action = 'DELETE'
                        AND metadata->>'state' = 'REQUESTED'
                    ORDER BY created_at DESC, id DESC LIMIT 1
                    """,
                    (document_id,),
                )
                existing = cursor.fetchone()
                event_id = (
                    existing[0]
                    if existing
                    else _event(
                        cursor,
                        actor_id=actor_id,
                        action="DELETE",
                        document_id=document_id,
                        metadata={"state": "REQUESTED", "dataRemoved": False},
                    )
                )
                response = {
                    "documentId": str(document_id),
                    "deletionRequestId": str(event_id),
                    "status": "REQUESTED",
                    "dataRemoved": False,
                }
                _finish_replay(
                    cursor,
                    actor_id=actor_id,
                    operation=operation,
                    client_request_id=client_request_id,
                    fingerprint=fingerprint,
                    response=response,
                )
                return response, existing is not None

    def list_conflicts(self, *, limit: int = 100) -> list[dict[str, object]]:
        with self._connection.cursor() as cursor:
            cursor.execute(
                """
                SELECT c.id, c.category, c.policy_version_a_id,
                    c.evidence_chunk_a_id, c.policy_version_b_id,
                    c.evidence_chunk_b_id, c.effective_from, c.effective_until,
                    c.created_at
                FROM ai.policy_category_conflict AS c
                WHERE c.status = 'UNRESOLVED' AND NOT EXISTS (
                    SELECT 1 FROM ai.policy_category_conflict AS resolution
                    WHERE resolution.resolves_conflict_id = c.id
                )
                ORDER BY c.created_at, c.id LIMIT %s
                """,
                (limit,),
            )
            return [
                {
                    "id": str(row[0]),
                    "category": row[1],
                    "policyVersionAId": str(row[2]),
                    "evidenceChunkAId": str(row[3]),
                    "policyVersionBId": str(row[4]),
                    "evidenceChunkBId": str(row[5]),
                    "effectiveFrom": row[6].isoformat(),
                    "effectiveUntil": row[7].isoformat() if row[7] else None,
                    "createdAt": row[8].isoformat(),
                }
                for row in cursor.fetchall()
            ]

    def resolve_conflict(
        self,
        actor_id: UUID,
        client_request_id: UUID,
        *,
        conflict_id: UUID,
        expected_version_a_id: UUID,
        expected_evidence_a_id: UUID,
        expected_version_b_id: UUID,
        expected_evidence_b_id: UUID,
        rationale: str,
    ) -> tuple[Mapping[str, object], bool]:
        operation = f"policy-conflict-resolve:{conflict_id}"
        payload = {
            "policyVersionAId": str(expected_version_a_id),
            "evidenceChunkAId": str(expected_evidence_a_id),
            "policyVersionBId": str(expected_version_b_id),
            "evidenceChunkBId": str(expected_evidence_b_id),
            "rationale": rationale,
        }
        fingerprint = _fingerprint(operation, payload)
        with self._connection.transaction():
            with self._connection.cursor() as cursor:
                replay = _request_replay(
                    cursor,
                    actor_id=actor_id,
                    operation=operation,
                    client_request_id=client_request_id,
                    fingerprint=fingerprint,
                )
                if replay is not None:
                    return replay, True
                cursor.execute(
                    """
                    SELECT category, policy_version_a_id, evidence_chunk_a_id,
                        policy_version_b_id, evidence_chunk_b_id, effective_from,
                        effective_until, status
                    FROM ai.policy_category_conflict WHERE id = %s FOR UPDATE
                    """,
                    (conflict_id,),
                )
                conflict = cursor.fetchone()
                if conflict is None:
                    raise PolicyNotFound("policy conflict was not found")
                expected = (
                    expected_version_a_id,
                    expected_evidence_a_id,
                    expected_version_b_id,
                    expected_evidence_b_id,
                )
                actual = tuple(conflict[index] for index in range(1, 5))
                if conflict[7] != "UNRESOLVED" or expected != actual:
                    raise PolicyStateConflict("policy conflict precondition failed")
                resolution_id = uuid4()
                cursor.execute(
                    """
                    INSERT INTO ai.policy_category_conflict (
                        id, category, policy_version_a_id, evidence_chunk_a_id,
                        policy_version_b_id, evidence_chunk_b_id, effective_from,
                        effective_until, status, resolves_conflict_id,
                        resolution_rationale, created_by
                    ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, 'RESOLUTION',
                        %s, %s, %s)
                    """,
                    (
                        resolution_id,
                        conflict[0],
                        conflict[1],
                        conflict[2],
                        conflict[3],
                        conflict[4],
                        conflict[5],
                        conflict[6],
                        conflict_id,
                        rationale,
                        actor_id,
                    ),
                )
                _event(
                    cursor,
                    actor_id=actor_id,
                    action="CONFLICT_RESOLVED",
                    policy_version_id=conflict[1],
                    metadata={
                        "conflictId": str(conflict_id),
                        "resolutionId": str(resolution_id),
                        **payload,
                    },
                )
                response = {
                    "conflictId": str(conflict_id),
                    "resolutionId": str(resolution_id),
                    "status": "RESOLVED",
                }
                _finish_replay(
                    cursor,
                    actor_id=actor_id,
                    operation=operation,
                    client_request_id=client_request_id,
                    fingerprint=fingerprint,
                    response=response,
                )
                return response, False

    def _load_version_for_update(
        self, cursor: Any, version_id: UUID, *, lock: bool = True
    ) -> tuple[Any, ...]:
        cursor.execute(
            """
            SELECT document_id, id, version, source_sha256, status
            FROM ai.policy_document_version WHERE id = %s
            """
            + (" FOR UPDATE" if lock else ""),
            (version_id,),
        )
        row = cursor.fetchone()
        if row is None:
            raise PolicyNotFound("policy version was not found")
        return cast(tuple[Any, ...], row)

    @staticmethod
    def _check_version(version: tuple[Any, ...], expected_version: int) -> None:
        if int(version[2]) != expected_version:
            raise PolicyStateConflict("policy version precondition failed")

    @staticmethod
    def _review_chunks(cursor: Any, version_id: UUID) -> list[tuple[str, str]]:
        cursor.execute(
            """
            SELECT id::text, encode(chunk_sha256, 'hex')
            FROM ai.policy_chunk WHERE policy_version_id = %s ORDER BY ordinal
            """,
            (version_id,),
        )
        return [(row[0], row[1]) for row in cursor.fetchall()]

    @staticmethod
    def _categories(cursor: Any, version_id: UUID) -> list[tuple[str, bool]]:
        cursor.execute(
            """
            SELECT category, authoritative FROM ai.policy_category_assignment
            WHERE policy_version_id = %s ORDER BY category
            """,
            (version_id,),
        )
        return [(row[0], bool(row[1])) for row in cursor.fetchall()]

    def _has_approval_review(self, cursor: Any, version_id: UUID) -> bool:
        cursor.execute(
            """
            SELECT EXISTS (
                SELECT 1 FROM ai.policy_admin_event
                WHERE policy_version_id = %s AND action = 'REVIEW'
                    AND metadata->>'decision' = 'APPROVE'
            )
            """,
            (version_id,),
        )
        row = cursor.fetchone()
        return row is not None and row[0] is True


def _review_digest(
    source_sha256: str,
    chunks: Sequence[tuple[str, str]],
    categories: Sequence[tuple[str, bool]],
) -> str:
    validate_sha256(source_sha256)
    material = json.dumps(
        {
            "sourceSha256": source_sha256,
            "chunks": list(chunks),
            "categories": list(categories),
        },
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    ).encode("utf-8")
    return hashlib.sha256(material).hexdigest()
