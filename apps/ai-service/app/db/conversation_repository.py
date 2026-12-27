"""Owner-scoped PostgreSQL repository for AI conversations and draft lifecycle."""

from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any, Literal, cast
from uuid import UUID, uuid4

from psycopg import Connection

from app.conversations.models import (
    ConversationStatus,
    DraftFields,
    DraftStatus,
    ExpressSubmission,
    MessageRole,
)
from app.conversations.validation import DraftValidationError, to_express_submission

_EXPRESS_KEY = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:-]{7,127}$")
_UNRESOLVED_ATTEMPTS = ("SUBMITTING", "SUBMISSION_UNKNOWN")


class RepositoryError(RuntimeError):
    """Base for safe, content-free repository failures."""


class NotOwned(RepositoryError):
    """The row does not exist for the authenticated owner."""


class InvalidTransition(RepositoryError):
    """A requested state transition is not permitted."""


class ReplayConflict(RepositoryError):
    """An idempotency identity was reused with different input."""


class ActiveConversationLimit(RepositoryError):
    """The owner has reached the configured active conversation limit."""


def _required_row(cursor: Any) -> tuple[Any, ...]:
    row = cursor.fetchone()
    if row is None:
        raise RepositoryError("database operation returned no row")
    return cast(tuple[Any, ...], row)


@dataclass(frozen=True)
class ConversationRecord:
    id: UUID
    owner_id: UUID
    status: ConversationStatus
    created_at: datetime
    idle_expires_at: datetime
    absolute_expires_at: datetime
    row_version: int


@dataclass(frozen=True)
class MessageRecord:
    id: UUID
    conversation_id: UUID
    sequence: int
    client_message_id: UUID
    role: MessageRole
    content: str
    created_at: datetime
    replayed: bool


@dataclass(frozen=True)
class DraftVersionRecord:
    id: UUID
    conversation_id: UUID
    version: int
    status: DraftStatus
    fields: Mapping[str, object]


@dataclass(frozen=True)
class RunRecord:
    id: UUID
    conversation_id: UUID
    message_id: UUID
    status: str
    fencing_token: int


@dataclass(frozen=True)
class SubmissionAttemptRecord:
    id: UUID
    draft_version_id: UUID
    express_idempotency_key: str
    exact_payload: bytes
    payload_sha256: bytes
    status: str


@dataclass(frozen=True)
class ClientReplayRecord:
    status: str
    response: Mapping[str, object] | None


@dataclass(frozen=True)
class ConversationSnapshot:
    conversation: ConversationRecord
    current_draft: DraftVersionRecord
    messages: tuple[MessageRecord, ...]


def _conversation(row: tuple[Any, ...]) -> ConversationRecord:
    return ConversationRecord(
        id=row[0],
        owner_id=row[1],
        status=ConversationStatus(row[2]),
        created_at=row[3],
        idle_expires_at=row[4],
        absolute_expires_at=row[5],
        row_version=row[6],
    )


class ConversationRepository:
    """Repository methods use caller-provided, already identity-checked connections."""

    def __init__(self, connection: Connection[Any]) -> None:
        self._connection = connection

    def create_conversation(
        self,
        owner_id: UUID,
        *,
        idle_ttl_seconds: int,
        absolute_ttl_seconds: int,
        active_limit: int = 5,
        now: datetime | None = None,
    ) -> tuple[ConversationRecord, DraftVersionRecord]:
        """Create one active conversation and its initial empty immutable draft."""

        if (
            idle_ttl_seconds < 1
            or absolute_ttl_seconds < idle_ttl_seconds
            or active_limit < 1
        ):
            raise ValueError("conversation limits are invalid")
        created_at = now or datetime.now(UTC)
        if created_at.tzinfo is None or created_at.utcoffset() is None:
            raise ValueError("conversation timestamps must be timezone-aware")
        absolute_expiry = created_at + timedelta(seconds=absolute_ttl_seconds)
        idle_expiry = min(
            created_at + timedelta(seconds=idle_ttl_seconds), absolute_expiry
        )
        conversation_id = uuid4()
        draft_id = uuid4()
        fields_json = json.dumps(
            DraftFields().model_dump(mode="json"),
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
        )

        with self._connection.transaction():
            with self._connection.cursor() as cursor:
                cursor.execute(
                    "SELECT pg_advisory_xact_lock(hashtextextended(%s, 0))",
                    (str(owner_id),),
                )
                cursor.execute(
                    """
                    SELECT count(*) FROM ai.conversation
                    WHERE owner_id = %s AND status = 'ACTIVE'
                        AND idle_expires_at > %s AND absolute_expires_at > %s
                    """,
                    (owner_id, created_at, created_at),
                )
                active_count = _required_row(cursor)[0]
                if active_count >= active_limit:
                    raise ActiveConversationLimit("active conversation limit reached")
                cursor.execute(
                    """
                    INSERT INTO ai.conversation
                        (id, owner_id, created_at, updated_at,
                         idle_expires_at, absolute_expires_at)
                    VALUES (%s, %s, %s, %s, %s, %s)
                    RETURNING id, owner_id, status, created_at,
                        idle_expires_at, absolute_expires_at, row_version
                    """,
                    (
                        conversation_id,
                        owner_id,
                        created_at,
                        created_at,
                        idle_expiry,
                        absolute_expiry,
                    ),
                )
                conversation = _conversation(_required_row(cursor))
                cursor.execute(
                    """
                    INSERT INTO ai.draft_version
                        (id, conversation_id, version, status, fields, created_by)
                    VALUES (%s, %s, 1, 'COLLECTING', %s::jsonb, 'system')
                    RETURNING id, conversation_id, version, status, fields
                    """,
                    (draft_id, conversation_id, fields_json),
                )
                row = _required_row(cursor)
        return conversation, DraftVersionRecord(
            id=row[0],
            conversation_id=row[1],
            version=row[2],
            status=DraftStatus(row[3]),
            fields=row[4],
        )

    def get_owned_conversation(
        self, owner_id: UUID, conversation_id: UUID
    ) -> ConversationRecord:
        with self._connection.cursor() as cursor:
            cursor.execute(
                """
                SELECT id, owner_id, status, created_at,
                    idle_expires_at, absolute_expires_at, row_version
                FROM ai.conversation WHERE id = %s AND owner_id = %s
                """,
                (conversation_id, owner_id),
            )
            row = cursor.fetchone()
        if row is None:
            raise NotOwned("conversation not found")
        return _conversation(row)

    def create_or_get_conversation(
        self,
        owner_id: UUID,
        client_request_id: UUID,
        *,
        idle_ttl_seconds: int,
        absolute_ttl_seconds: int,
        active_limit: int,
    ) -> tuple[ConversationSnapshot, UUID, bool]:
        """Atomically create or replay one owned conversation request."""

        fingerprint = hashlib.sha256(b"create-conversation-v1").digest()
        with self._connection.transaction():
            with self._connection.cursor() as cursor:
                cursor.execute(
                    "SELECT pg_advisory_xact_lock(hashtextextended(%s, 0))",
                    (f"{owner_id}:create-conversation:{client_request_id}",),
                )
                cursor.execute(
                    """
                    SELECT request_fingerprint, status, response
                    FROM ai.client_request_replay
                    WHERE owner_id = %s AND operation = 'create_conversation'
                        AND client_request_id = %s
                    FOR UPDATE
                    """,
                    (owner_id, client_request_id),
                )
                replay = cursor.fetchone()
                if replay is not None:
                    if bytes(replay[0]) != fingerprint:
                        raise ReplayConflict("client request ID was reused")
                    if replay[1] != "COMPLETED" or not isinstance(replay[2], dict):
                        raise InvalidTransition("conversation creation is in progress")
                    conversation_id = UUID(str(replay[2]["conversationId"]))
                    draft_id = UUID(str(replay[2]["draftVersionId"]))
                    return (
                        self.get_owned_snapshot(owner_id, conversation_id),
                        draft_id,
                        True,
                    )
            conversation, draft = self.create_conversation(
                owner_id,
                idle_ttl_seconds=idle_ttl_seconds,
                absolute_ttl_seconds=absolute_ttl_seconds,
                active_limit=active_limit,
            )
            with self._connection.cursor() as cursor:
                cursor.execute(
                    """
                    INSERT INTO ai.client_request_replay
                        (id, owner_id, operation, client_request_id,
                         request_fingerprint, status, response, created_at, expires_at)
                    VALUES (%s, %s, 'create_conversation', %s, %s, 'COMPLETED',
                        %s::jsonb, now(), now() + interval '1 day')
                    """,
                    (
                        uuid4(),
                        owner_id,
                        client_request_id,
                        fingerprint,
                        json.dumps(
                            {
                                "conversationId": str(conversation.id),
                                "draftVersionId": str(draft.id),
                            }
                        ),
                    ),
                )
            return self.get_owned_snapshot(owner_id, conversation.id), draft.id, False

    def get_owned_snapshot(
        self, owner_id: UUID, conversation_id: UUID
    ) -> ConversationSnapshot:
        """Read owner-scoped conversation, latest immutable draft, and messages."""

        conversation = self.get_owned_conversation(owner_id, conversation_id)
        with self._connection.cursor() as cursor:
            cursor.execute(
                """
                SELECT id, conversation_id, version, status, fields
                FROM ai.draft_version
                WHERE conversation_id = %s ORDER BY version DESC LIMIT 1
                """,
                (conversation_id,),
            )
            draft_row = cursor.fetchone()
            if draft_row is None:
                raise RepositoryError("conversation has no draft")
            cursor.execute(
                """
                SELECT id, conversation_id, sequence, client_message_id,
                    role, content, created_at
                FROM ai.message WHERE conversation_id = %s ORDER BY sequence
                """,
                (conversation_id,),
            )
            message_rows = cursor.fetchall()
        draft = DraftVersionRecord(
            id=draft_row[0],
            conversation_id=draft_row[1],
            version=draft_row[2],
            status=DraftStatus(draft_row[3]),
            fields=draft_row[4],
        )
        messages = tuple(
            MessageRecord(
                id=row[0],
                conversation_id=row[1],
                sequence=row[2],
                client_message_id=row[3],
                role=MessageRole(row[4]),
                content=row[5],
                created_at=row[6],
                replayed=False,
            )
            for row in message_rows
        )
        return ConversationSnapshot(conversation, draft, messages)

    def get_owned_draft(
        self, owner_id: UUID, conversation_id: UUID, draft_version_id: UUID
    ) -> DraftVersionRecord:
        with self._connection.cursor() as cursor:
            cursor.execute(
                """
                SELECT d.id, d.conversation_id, d.version, d.status, d.fields
                FROM ai.draft_version d JOIN ai.conversation c
                    ON c.id = d.conversation_id
                WHERE c.owner_id = %s AND c.id = %s AND d.id = %s
                """,
                (owner_id, conversation_id, draft_version_id),
            )
            row = cursor.fetchone()
        if row is None:
            raise NotOwned("draft not found")
        return DraftVersionRecord(
            id=row[0],
            conversation_id=row[1],
            version=row[2],
            status=DraftStatus(row[3]),
            fields=row[4],
        )

    def get_submission_attempt(
        self, owner_id: UUID, draft_version_id: UUID
    ) -> SubmissionAttemptRecord | None:
        with self._connection.cursor() as cursor:
            cursor.execute(
                """
                SELECT a.id, a.draft_version_id, a.express_idempotency_key,
                    a.exact_payload, a.payload_sha256, a.status
                FROM ai.submission_attempt a
                JOIN ai.draft_version d ON d.id = a.draft_version_id
                JOIN ai.conversation c ON c.id = d.conversation_id
                WHERE a.draft_version_id = %s AND c.owner_id = %s
                """,
                (draft_version_id, owner_id),
            )
            row = cursor.fetchone()
        return self._attempt(row) if row is not None else None

    def get_submission_response(
        self, owner_id: UUID, draft_version_id: UUID
    ) -> Mapping[str, object] | None:
        with self._connection.cursor() as cursor:
            cursor.execute(
                """SELECT a.express_response FROM ai.submission_attempt a
                JOIN ai.draft_version d ON d.id = a.draft_version_id
                JOIN ai.conversation c ON c.id = d.conversation_id
                WHERE a.draft_version_id = %s AND c.owner_id = %s""",
                (draft_version_id, owner_id),
            )
            row = cursor.fetchone()
        value = row[0] if row is not None else None
        return value if isinstance(value, dict) else None

    def begin_client_replay(
        self,
        owner_id: UUID,
        operation: str,
        client_request_id: UUID,
        fingerprint: bytes,
        *,
        lease_seconds: int = 60,
    ) -> tuple[ClientReplayRecord, bool]:
        """Reserve or replay a client operation; stale in-progress work can recover."""

        if not operation or len(operation) > 80 or len(fingerprint) != 32:
            raise ValueError("client replay identity is invalid")
        with self._connection.transaction():
            with self._connection.cursor() as cursor:
                cursor.execute(
                    "SELECT pg_advisory_xact_lock(hashtextextended(%s, 0))",
                    (f"{owner_id}:{operation}:{client_request_id}",),
                )
                cursor.execute(
                    """
                    SELECT request_fingerprint, status, response, expires_at
                    FROM ai.client_request_replay
                    WHERE owner_id = %s AND operation = %s AND client_request_id = %s
                    FOR UPDATE
                    """,
                    (owner_id, operation, client_request_id),
                )
                row = cursor.fetchone()
                if row is not None:
                    if bytes(row[0]) != fingerprint:
                        raise ReplayConflict("client request ID was reused")
                    if row[1] == "COMPLETED":
                        return ClientReplayRecord("COMPLETED", row[2]), False
                    cursor.execute(
                        """UPDATE ai.client_request_replay SET expires_at =
                            now() + (%s * interval '1 second')
                            WHERE owner_id = %s AND operation = %s
                                AND client_request_id = %s AND expires_at <= now()""",
                        (lease_seconds, owner_id, operation, client_request_id),
                    )
                    return ClientReplayRecord("IN_PROGRESS", None), cursor.rowcount == 1
                cursor.execute(
                    """
                    INSERT INTO ai.client_request_replay
                        (id, owner_id, operation, client_request_id,
                         request_fingerprint, status, response, created_at, expires_at)
                    VALUES (%s, %s, %s, %s, %s, 'IN_PROGRESS', NULL, now(),
                        now() + (%s * interval '1 second'))
                    """,
                    (
                        uuid4(),
                        owner_id,
                        operation,
                        client_request_id,
                        fingerprint,
                        lease_seconds,
                    ),
                )
                return ClientReplayRecord("IN_PROGRESS", None), True

    def finish_client_replay(
        self,
        owner_id: UUID,
        operation: str,
        client_request_id: UUID,
        fingerprint: bytes,
        response: Mapping[str, object],
    ) -> None:
        response_json = json.dumps(
            response, ensure_ascii=False, sort_keys=True, separators=(",", ":")
        )
        with self._connection.transaction():
            with self._connection.cursor() as cursor:
                cursor.execute(
                    """
                    UPDATE ai.client_request_replay SET status = 'COMPLETED',
                        response = %s::jsonb, expires_at = now() + interval '1 day'
                    WHERE owner_id = %s AND operation = %s AND client_request_id = %s
                        AND request_fingerprint = %s AND status = 'IN_PROGRESS'
                    """,
                    (
                        response_json,
                        owner_id,
                        operation,
                        client_request_id,
                        fingerprint,
                    ),
                )
                if cursor.rowcount != 1:
                    raise InvalidTransition("client replay lease is no longer current")

    def get_owned_run(self, owner_id: UUID, run_id: UUID) -> RunRecord:
        with self._connection.cursor() as cursor:
            cursor.execute(
                """
                SELECT r.id, r.conversation_id, r.message_id, r.status,
                    r.fencing_token
                FROM ai.ai_run r JOIN ai.conversation c
                    ON c.id = r.conversation_id
                WHERE r.id = %s AND c.owner_id = %s
                """,
                (run_id, owner_id),
            )
            row = cursor.fetchone()
        if row is None:
            raise NotOwned("run not found")
        return self._run(row)

    def get_run_messages(
        self, owner_id: UUID, run_id: UUID
    ) -> tuple[MessageRecord, ...]:
        run = self.get_owned_run(owner_id, run_id)
        with self._connection.cursor() as cursor:
            cursor.execute(
                """
                SELECT id, conversation_id, sequence, client_message_id,
                    role, content, created_at
                FROM ai.message WHERE conversation_id = %s AND run_id = %s
                ORDER BY sequence
                """,
                (run.conversation_id, run_id),
            )
            rows = cursor.fetchall()
        return tuple(
            MessageRecord(
                id=row[0],
                conversation_id=row[1],
                sequence=row[2],
                client_message_id=row[3],
                role=MessageRole(row[4]),
                content=row[5],
                created_at=row[6],
                replayed=False,
            )
            for row in rows
        )

    def complete_extraction(
        self,
        owner_id: UUID,
        run_id: UUID,
        fencing_token: int,
        fields: DraftFields,
        assistant_text: str,
        *,
        ready: bool,
    ) -> tuple[DraftVersionRecord, MessageRecord]:
        """Persist one extraction result, assistant message, and run completion."""

        fields_json = json.dumps(
            fields.model_dump(mode="json"),
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
        )
        with self._connection.transaction():
            with self._connection.cursor() as cursor:
                cursor.execute(
                    """
                    SELECT c.id, c.status, r.message_id, r.status, r.fencing_token
                    FROM ai.ai_run r JOIN ai.conversation c
                        ON c.id = r.conversation_id
                    WHERE r.id = %s AND c.owner_id = %s
                    FOR UPDATE OF c, r
                    """,
                    (run_id, owner_id),
                )
                run = cursor.fetchone()
                if run is None:
                    raise NotOwned("run not found")
                (
                    conversation_id,
                    conversation_status,
                    source_message_id,
                    status,
                    fence,
                ) = run
                if (
                    conversation_status != ConversationStatus.ACTIVE.value
                    or status != "RUNNING"
                    or fence != fencing_token
                ):
                    raise InvalidTransition("run lease is no longer current")
                cursor.execute(
                    """
                    SELECT id, conversation_id, version, status, fields
                    FROM ai.draft_version WHERE conversation_id = %s
                    ORDER BY version DESC LIMIT 1 FOR UPDATE
                    """,
                    (conversation_id,),
                )
                parent = _required_row(cursor)
                draft_id = uuid4()
                cursor.execute(
                    """
                    INSERT INTO ai.draft_version
                        (id, conversation_id, version, parent_id, status,
                         fields, created_by)
                    VALUES (%s, %s, %s, %s, 'COLLECTING', %s::jsonb, 'system')
                    RETURNING id, conversation_id, version, status, fields
                    """,
                    (draft_id, conversation_id, parent[2] + 1, parent[0], fields_json),
                )
                draft_row = _required_row(cursor)
                if ready:
                    cursor.execute(
                        "UPDATE ai.draft_version SET status = 'READY' WHERE id = %s",
                        (draft_id,),
                    )
                    draft_status = DraftStatus.READY
                else:
                    draft_status = DraftStatus.COLLECTING
                cursor.execute(
                    "SELECT COALESCE(MAX(sequence), 0) + 1 FROM ai.message "
                    "WHERE conversation_id = %s",
                    (conversation_id,),
                )
                sequence = _required_row(cursor)[0]
                message_id = uuid4()
                cursor.execute(
                    """
                    INSERT INTO ai.message
                        (id, conversation_id, sequence, client_message_id,
                         role, content, run_id, created_at)
                    VALUES (%s, %s, %s, %s, 'assistant', %s, %s, now())
                    RETURNING id, conversation_id, sequence, client_message_id,
                        role, content, created_at
                    """,
                    (
                        message_id,
                        conversation_id,
                        sequence,
                        run_id,
                        assistant_text,
                        run_id,
                    ),
                )
                message_row = _required_row(cursor)
                cursor.execute(
                    """
                    UPDATE ai.ai_run SET status = 'SUCCEEDED', completed_at = now(),
                        lease_expires_at = NULL, updated_at = now()
                    WHERE id = %s AND status = 'RUNNING' AND fencing_token = %s
                    """,
                    (run_id, fencing_token),
                )
                if cursor.rowcount != 1:
                    raise InvalidTransition("run lease is no longer current")
        draft = DraftVersionRecord(
            id=draft_row[0],
            conversation_id=draft_row[1],
            version=draft_row[2],
            status=draft_status,
            fields=draft_row[4],
        )
        assistant = MessageRecord(
            id=message_row[0],
            conversation_id=message_row[1],
            sequence=message_row[2],
            client_message_id=message_row[3],
            role=MessageRole(message_row[4]),
            content=message_row[5],
            created_at=message_row[6],
            replayed=False,
        )
        return draft, assistant

    def append_message(
        self,
        owner_id: UUID,
        conversation_id: UUID,
        *,
        client_message_id: UUID,
        role: MessageRole,
        content: str,
        now: datetime | None = None,
        run_id: UUID | None = None,
        idle_ttl_seconds: int = 1800,
        max_messages: int = 80,
        max_user_turns: int = 40,
        user_hourly_limit: int = 30,
        expected_draft_version: int | None = None,
    ) -> MessageRecord:
        """Append or replay a message while serializing sequence allocation."""

        if not content.strip() or len(content) > 4000:
            raise ValueError("message content is invalid")
        if (role is MessageRole.USER and run_id is not None) or (
            role is MessageRole.ASSISTANT and run_id is None
        ):
            raise ValueError("message role and run identity do not match")
        activity_time = now or datetime.now(UTC)
        with self._connection.transaction():
            with self._connection.cursor() as cursor:
                cursor.execute(
                    "SELECT pg_advisory_xact_lock(hashtextextended(%s, 0))",
                    (f"{owner_id}:message-rate",),
                )
            conversation = self._lock_owned_conversation(owner_id, conversation_id)
            existing = self._get_message_by_client_id(
                conversation_id, client_message_id
            )
            if existing is not None:
                if existing.role is not role or existing.content != content:
                    raise ReplayConflict("message ID was reused with different input")
                return MessageRecord(
                    id=existing.id,
                    conversation_id=existing.conversation_id,
                    sequence=existing.sequence,
                    client_message_id=existing.client_message_id,
                    role=existing.role,
                    content=existing.content,
                    created_at=existing.created_at,
                    replayed=True,
                )
            self._require_active_unexpired(conversation, activity_time)
            if self._has_unresolved_attempt(conversation_id):
                raise InvalidTransition("conversation has an unresolved submission")
            with self._connection.cursor() as cursor:
                if expected_draft_version is not None:
                    cursor.execute(
                        "SELECT version FROM ai.draft_version "
                        "WHERE conversation_id = %s "
                        "ORDER BY version DESC LIMIT 1",
                        (conversation_id,),
                    )
                    if _required_row(cursor)[0] != expected_draft_version:
                        raise InvalidTransition("draft version changed")
                cursor.execute(
                    "SELECT count(*) FROM ai.message WHERE conversation_id = %s",
                    (conversation_id,),
                )
                if _required_row(cursor)[0] >= max_messages:
                    raise InvalidTransition("conversation message limit reached")
                cursor.execute(
                    """SELECT count(*) FROM ai.message
                    WHERE conversation_id = %s AND role = 'user'""",
                    (conversation_id,),
                )
                if _required_row(cursor)[0] >= max_user_turns:
                    raise InvalidTransition("conversation turn limit reached")
                cursor.execute(
                    """SELECT count(*) FROM ai.message m
                    JOIN ai.conversation c ON c.id = m.conversation_id
                    WHERE c.owner_id = %s AND m.role = 'user'
                        AND m.created_at >= %s - interval '1 hour'""",
                    (owner_id, activity_time),
                )
                if _required_row(cursor)[0] >= user_hourly_limit:
                    raise ActiveConversationLimit("user message rate limit reached")
                cursor.execute(
                    "SELECT COALESCE(MAX(sequence), 0) + 1 FROM ai.message "
                    "WHERE conversation_id = %s",
                    (conversation_id,),
                )
                sequence = _required_row(cursor)[0]
                message_id = uuid4()
                cursor.execute(
                    """
                    INSERT INTO ai.message
                        (id, conversation_id, sequence, client_message_id,
                         role, content, run_id, created_at)
                    VALUES (%s, %s, %s, %s, %s, %s, %s, %s)
                    RETURNING id, conversation_id, sequence, client_message_id,
                        role, content, created_at
                    """,
                    (
                        message_id,
                        conversation_id,
                        sequence,
                        client_message_id,
                        role.value,
                        content,
                        run_id,
                        activity_time,
                    ),
                )
                row = _required_row(cursor)
                if role is MessageRole.USER:
                    cursor.execute(
                        """
                        UPDATE ai.conversation
                        SET updated_at = %s,
                            idle_expires_at = LEAST(
                                %s + (%s * interval '1 second'), absolute_expires_at
                            ),
                            row_version = row_version + 1
                        WHERE id = %s AND owner_id = %s AND status = 'ACTIVE'
                        """,
                        (
                            activity_time,
                            activity_time,
                            idle_ttl_seconds,
                            conversation_id,
                            owner_id,
                        ),
                    )
        return MessageRecord(
            id=row[0],
            conversation_id=row[1],
            sequence=row[2],
            client_message_id=row[3],
            role=MessageRole(row[4]),
            content=row[5],
            created_at=row[6],
            replayed=False,
        )

    def create_draft_version(
        self,
        owner_id: UUID,
        conversation_id: UUID,
        fields: DraftFields,
        *,
        created_by: Literal["system", "user"],
        now: datetime | None = None,
        idle_ttl_seconds: int = 1800,
        expected_parent_version: int | None = None,
    ) -> DraftVersionRecord:
        """Append a new COLLECTING version; never updates prior field content."""

        activity_time = now or datetime.now(UTC)
        fields_json = json.dumps(
            fields.model_dump(mode="json"),
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
        )
        with self._connection.transaction():
            conversation = self._lock_owned_conversation(owner_id, conversation_id)
            self._require_active_unexpired(conversation, activity_time)
            if self._has_unresolved_attempt(conversation_id):
                raise InvalidTransition("conversation has an unresolved submission")
            with self._connection.cursor() as cursor:
                cursor.execute(
                    """
                    SELECT id, version, status FROM ai.draft_version
                    WHERE conversation_id = %s ORDER BY version DESC LIMIT 1
                    FOR UPDATE
                    """,
                    (conversation_id,),
                )
                parent = cursor.fetchone()
                if parent is None:
                    raise RepositoryError("conversation has no initial draft")
                parent_id, parent_version, parent_status = parent
                if (
                    expected_parent_version is not None
                    and parent_version != expected_parent_version
                ):
                    raise InvalidTransition("draft version changed")
                if parent_status in ("SUBMITTING", "SUBMISSION_UNKNOWN", "SUBMITTED"):
                    raise InvalidTransition(
                        "draft cannot be edited in its current state"
                    )
                version = parent_version + 1
                draft_id = uuid4()
                cursor.execute(
                    """
                    INSERT INTO ai.draft_version
                        (id, conversation_id, version, parent_id, status,
                         fields, created_by, created_at)
                    VALUES (%s, %s, %s, %s, 'COLLECTING', %s::jsonb, %s, %s)
                    RETURNING id, conversation_id, version, status, fields
                    """,
                    (
                        draft_id,
                        conversation_id,
                        version,
                        parent_id,
                        fields_json,
                        created_by,
                        activity_time,
                    ),
                )
                row = _required_row(cursor)
                if created_by == "user":
                    cursor.execute(
                        """
                        UPDATE ai.conversation
                        SET updated_at = %s,
                            idle_expires_at = LEAST(
                                %s + (%s * interval '1 second'), absolute_expires_at
                            ),
                            row_version = row_version + 1
                        WHERE id = %s AND owner_id = %s AND status = 'ACTIVE'
                        """,
                        (
                            activity_time,
                            activity_time,
                            idle_ttl_seconds,
                            conversation_id,
                            owner_id,
                        ),
                    )
        return DraftVersionRecord(
            id=row[0],
            conversation_id=row[1],
            version=row[2],
            status=DraftStatus(row[3]),
            fields=row[4],
        )

    def transition_draft(
        self,
        owner_id: UUID,
        draft_version_id: UUID,
        expected: DraftStatus,
        target: DraftStatus,
    ) -> bool:
        """CAS a lifecycle status; SUBMITTING requires an atomic attempt insert."""

        allowed = {
            DraftStatus.COLLECTING: {DraftStatus.READY},
            DraftStatus.READY: set(),
            DraftStatus.SUBMITTING: set(),
            DraftStatus.SUBMISSION_UNKNOWN: set(),
            DraftStatus.SUBMITTED: set(),
            DraftStatus.REJECTED: set(),
        }
        if target not in allowed[expected] or target is DraftStatus.SUBMITTING:
            raise InvalidTransition("draft transition is not permitted")
        with self._connection.transaction():
            with self._connection.cursor() as cursor:
                cursor.execute(
                    """
                    SELECT c.id, c.status, c.idle_expires_at,
                        c.absolute_expires_at, d.status, d.fields
                    FROM ai.draft_version d
                    JOIN ai.conversation c ON c.id = d.conversation_id
                    WHERE d.id = %s AND c.owner_id = %s
                    FOR UPDATE OF c, d
                    """,
                    (draft_version_id, owner_id),
                )
                row = cursor.fetchone()
                if row is None:
                    raise NotOwned("draft not found")
                (
                    conversation_id,
                    conversation_status,
                    idle_expiry,
                    absolute_expiry,
                    current,
                    fields_data,
                ) = row
                if current != expected.value:
                    return False
                if conversation_status != ConversationStatus.ACTIVE.value:
                    raise InvalidTransition("conversation is terminal")
                if (
                    datetime.now(UTC) >= idle_expiry
                    or datetime.now(UTC) >= absolute_expiry
                ):
                    raise InvalidTransition("conversation has expired")
                if target is DraftStatus.READY:
                    try:
                        to_express_submission(
                            DraftFields.model_validate_json(json.dumps(fields_data))
                        )
                    except (DraftValidationError, ValueError):
                        raise InvalidTransition(
                            "draft is not complete and valid"
                        ) from None
                cursor.execute(
                    "UPDATE ai.draft_version SET status = %s WHERE id = %s "
                    "AND status = %s",
                    (target.value, draft_version_id, expected.value),
                )
                if cursor.rowcount != 1:
                    return False
                if target is DraftStatus.SUBMITTED:
                    cursor.execute(
                        "UPDATE ai.conversation SET status = 'SUBMITTED', "
                        "updated_at = now(), row_version = row_version + 1 "
                        "WHERE id = %s AND status = 'ACTIVE'",
                        (conversation_id,),
                    )
        return True

    def create_or_get_submission_attempt(
        self,
        owner_id: UUID,
        draft_version_id: UUID,
        submission: ExpressSubmission,
        key_factory: Callable[[], str],
        *,
        now: datetime | None = None,
    ) -> SubmissionAttemptRecord:
        """Persist one server-generated key and exact payload before network I/O."""

        submitted_at = now or datetime.now(UTC)
        exact_payload = json.dumps(
            submission.model_dump(mode="json"),
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
        ).encode("utf-8")
        payload_hash = hashlib.sha256(exact_payload).digest()
        with self._connection.transaction():
            with self._connection.cursor() as cursor:
                cursor.execute(
                    """
                    SELECT c.id, c.status, d.status, c.idle_expires_at,
                        c.absolute_expires_at, d.fields
                    FROM ai.draft_version d
                    JOIN ai.conversation c ON c.id = d.conversation_id
                    WHERE d.id = %s AND c.owner_id = %s
                    FOR UPDATE OF c, d
                    """,
                    (draft_version_id, owner_id),
                )
                draft = cursor.fetchone()
                if draft is None:
                    raise NotOwned("draft not found")
                (
                    conversation_id,
                    conversation_status,
                    draft_status,
                    idle,
                    absolute,
                    stored_fields,
                ) = draft
                cursor.execute(
                    """
                    SELECT id, draft_version_id, express_idempotency_key,
                        exact_payload, payload_sha256, status
                    FROM ai.submission_attempt WHERE draft_version_id = %s
                    """,
                    (draft_version_id,),
                )
                existing = cursor.fetchone()
                if existing is not None:
                    attempt = self._attempt(existing)
                    if (
                        attempt.exact_payload != exact_payload
                        or attempt.payload_sha256 != payload_hash
                    ):
                        raise ReplayConflict("draft attempt payload changed")
                    return attempt
                if (
                    conversation_status != ConversationStatus.ACTIVE.value
                    or draft_status != DraftStatus.READY.value
                    or submitted_at >= idle
                    or submitted_at >= absolute
                ):
                    raise InvalidTransition("draft is not eligible for confirmation")
                try:
                    stored_submission = to_express_submission(
                        DraftFields.model_validate_json(json.dumps(stored_fields))
                    )
                except (DraftValidationError, ValueError):
                    raise InvalidTransition("draft is not complete and valid") from None
                if stored_submission != submission:
                    raise ReplayConflict("payload does not match immutable draft")
                key = key_factory()
                if not _EXPRESS_KEY.fullmatch(key):
                    raise ValueError("generated Express idempotency key is invalid")
                cursor.execute(
                    "UPDATE ai.draft_version SET status = 'SUBMITTING' "
                    "WHERE id = %s AND status = 'READY'",
                    (draft_version_id,),
                )
                if cursor.rowcount != 1:
                    raise InvalidTransition(
                        "draft confirmation lost its compare-and-set"
                    )
                attempt_id = uuid4()
                cursor.execute(
                    """
                    INSERT INTO ai.submission_attempt
                        (id, draft_version_id, express_idempotency_key,
                         exact_payload, payload_sha256, status, created_at, updated_at)
                    VALUES (%s, %s, %s, %s, %s, 'SUBMITTING', %s, %s)
                    RETURNING id, draft_version_id, express_idempotency_key,
                        exact_payload, payload_sha256, status
                    """,
                    (
                        attempt_id,
                        draft_version_id,
                        key,
                        exact_payload,
                        payload_hash,
                        submitted_at,
                        submitted_at,
                    ),
                )
                attempt = self._attempt(_required_row(cursor))
        return attempt

    def finish_submission_attempt(
        self,
        owner_id: UUID,
        draft_version_id: UUID,
        target: Literal["SUBMISSION_UNKNOWN", "SUBMITTED", "REJECTED"],
        *,
        response: Mapping[str, object] | None = None,
    ) -> bool:
        """Transition attempt and draft together; preserve key and payload forever."""

        response_json = (
            json.dumps(
                response, ensure_ascii=False, sort_keys=True, separators=(",", ":")
            )
            if response is not None
            else None
        )
        with self._connection.transaction():
            with self._connection.cursor() as cursor:
                cursor.execute(
                    """
                    SELECT c.id, c.status, d.status, a.status
                    FROM ai.submission_attempt a
                    JOIN ai.draft_version d ON d.id = a.draft_version_id
                    JOIN ai.conversation c ON c.id = d.conversation_id
                    WHERE a.draft_version_id = %s AND c.owner_id = %s
                    FOR UPDATE OF c, d, a
                    """,
                    (draft_version_id, owner_id),
                )
                row = cursor.fetchone()
                if row is None:
                    raise NotOwned("submission attempt not found")
                conversation_id, conversation_status, draft_status, attempt_status = row
                if attempt_status == target:
                    return True
                if attempt_status not in ("SUBMITTING", "SUBMISSION_UNKNOWN"):
                    return False
                if target == "SUBMISSION_UNKNOWN" and attempt_status != "SUBMITTING":
                    return False
                if target in ("SUBMITTED", "REJECTED") and draft_status not in (
                    "SUBMITTING",
                    "SUBMISSION_UNKNOWN",
                ):
                    return False
                if target == "SUBMITTED" and conversation_status != "ACTIVE":
                    raise InvalidTransition("conversation is terminal")
                cursor.execute(
                    "UPDATE ai.submission_attempt SET status = %s, "
                    "express_response = %s::jsonb, updated_at = now() "
                    "WHERE draft_version_id = %s",
                    (target, response_json, draft_version_id),
                )
                cursor.execute(
                    "UPDATE ai.draft_version SET status = %s WHERE id = %s",
                    (target, draft_version_id),
                )
                if target == "SUBMITTED":
                    cursor.execute(
                        "UPDATE ai.conversation SET status = 'SUBMITTED', "
                        "updated_at = now(), row_version = row_version + 1 "
                        "WHERE id = %s AND status = 'ACTIVE'",
                        (conversation_id,),
                    )
        return True

    def create_or_get_run(self, owner_id: UUID, message_id: UUID) -> RunRecord:
        """Create exactly one run for an owned user message."""

        with self._connection.transaction():
            with self._connection.cursor() as cursor:
                cursor.execute(
                    """
                    SELECT c.id, c.status, m.role FROM ai.message m
                    JOIN ai.conversation c ON c.id = m.conversation_id
                    WHERE m.id = %s AND c.owner_id = %s
                    FOR UPDATE OF c
                    """,
                    (message_id, owner_id),
                )
                message = cursor.fetchone()
                if message is None or message[2] != MessageRole.USER.value:
                    raise NotOwned("user message not found")
                conversation_id, conversation_status, _ = message
                if conversation_status != ConversationStatus.ACTIVE.value:
                    raise InvalidTransition("conversation is terminal")
                cursor.execute(
                    """
                    SELECT id, conversation_id, message_id, status, fencing_token
                    FROM ai.ai_run WHERE message_id = %s
                    """,
                    (message_id,),
                )
                existing = cursor.fetchone()
                if existing is not None:
                    return self._run(existing)
                run_id = uuid4()
                cursor.execute(
                    """
                    INSERT INTO ai.ai_run (id, conversation_id, message_id)
                    VALUES (%s, %s, %s)
                    RETURNING id, conversation_id, message_id, status, fencing_token
                    """,
                    (run_id, conversation_id, message_id),
                )
                return self._run(_required_row(cursor))

    def claim_run(
        self,
        owner_id: UUID,
        run_id: UUID,
        lease_seconds: int,
        concurrent_limit: int = 2,
    ) -> int | None:
        """Claim or recover one run with a monotonically increasing fence."""

        if not 1 <= lease_seconds <= 300:
            raise ValueError("run lease is invalid")
        with self._connection.transaction():
            with self._connection.cursor() as cursor:
                cursor.execute(
                    """
                    SELECT r.status, r.fencing_token, r.lease_expires_at,
                        c.status, r.conversation_id
                    FROM ai.ai_run r JOIN ai.conversation c ON c.id = r.conversation_id
                    WHERE r.id = %s AND c.owner_id = %s
                    FOR UPDATE OF c, r
                    """,
                    (run_id, owner_id),
                )
                row = cursor.fetchone()
                if row is None:
                    raise NotOwned("run not found")
                status, fence, lease, conversation_status, conversation_id = row
                if conversation_status != ConversationStatus.ACTIVE.value:
                    raise InvalidTransition("conversation is terminal")
                if (
                    status == "RUNNING"
                    and lease is not None
                    and lease > datetime.now(UTC)
                ):
                    return None
                if status == "RUNNING":
                    cursor.execute(
                        "UPDATE ai.ai_run SET status = 'INTERRUPTED' "
                        "WHERE id = %s AND status = 'RUNNING'",
                        (run_id,),
                    )
                    status = "INTERRUPTED"
                if status == "INTERRUPTED":
                    cursor.execute(
                        "UPDATE ai.ai_run SET status = 'QUEUED' "
                        "WHERE id = %s AND status = 'INTERRUPTED'",
                        (run_id,),
                    )
                    status = "QUEUED"
                if status not in ("QUEUED", "RETRY_WAIT"):
                    return None
                cursor.execute(
                    "SELECT pg_advisory_xact_lock(hashtextextended(%s, 0))",
                    (f"{owner_id}:run-concurrency",),
                )
                cursor.execute(
                    """SELECT count(*) FROM ai.ai_run r
                    JOIN ai.conversation c ON c.id = r.conversation_id
                    WHERE c.owner_id = %s AND r.id <> %s AND r.status = 'RUNNING'
                        AND r.lease_expires_at > now()""",
                    (owner_id, run_id),
                )
                if _required_row(cursor)[0] >= concurrent_limit:
                    return None
                cursor.execute(
                    """SELECT EXISTS (
                    SELECT 1 FROM ai.ai_run
                    WHERE conversation_id = %s AND id <> %s AND status = 'RUNNING'
                        AND lease_expires_at > now()
                    )""",
                    (conversation_id, run_id),
                )
                if _required_row(cursor)[0]:
                    return None
                new_fence = cast(int, fence) + 1
                cursor.execute(
                    """
                    UPDATE ai.ai_run SET status = 'RUNNING',
                        fencing_token = %s,
                        lease_expires_at = now() + (%s * interval '1 second'),
                        started_at = COALESCE(started_at, now()), updated_at = now()
                    WHERE id = %s
                    """,
                    (new_fence, lease_seconds, run_id),
                )
                return new_fence

    def complete_run(
        self,
        owner_id: UUID,
        run_id: UUID,
        fencing_token: int,
        status: Literal[
            "RETRY_WAIT", "SUCCEEDED", "FAILED", "REFUSED", "CANCELLED", "INTERRUPTED"
        ],
        *,
        safe_failure_code: str | None = None,
    ) -> bool:
        """Commit worker outcome only for the currently held fencing generation."""

        with self._connection.transaction():
            with self._connection.cursor() as cursor:
                cursor.execute(
                    """
                    UPDATE ai.ai_run r SET status = %s, safe_failure_code = %s,
                        completed_at = CASE WHEN %s IN ('RETRY_WAIT', 'INTERRUPTED')
                            THEN NULL ELSE now() END,
                        lease_expires_at = NULL, updated_at = now()
                    FROM ai.conversation c
                    WHERE r.id = %s AND r.conversation_id = c.id
                        AND c.owner_id = %s AND r.status = 'RUNNING'
                        AND r.fencing_token = %s
                    """,
                    (
                        status,
                        safe_failure_code,
                        status,
                        run_id,
                        owner_id,
                        fencing_token,
                    ),
                )
                return cursor.rowcount == 1

    def cancel_conversation(
        self,
        owner_id: UUID,
        conversation_id: UUID,
        expected_row_version: int | None = None,
    ) -> bool:
        """Cancel only active conversations with no unresolved submit attempt."""

        with self._connection.transaction():
            conversation = self._lock_owned_conversation(owner_id, conversation_id)
            if conversation.status is not ConversationStatus.ACTIVE:
                return False
            if (
                expected_row_version is not None
                and conversation.row_version != expected_row_version
            ):
                raise InvalidTransition("conversation version changed")
            if self._has_unresolved_attempt(conversation_id):
                return False
            with self._connection.cursor() as cursor:
                cursor.execute(
                    """UPDATE ai.ai_run SET status = 'CANCELLED',
                        completed_at = now(), lease_expires_at = NULL,
                        updated_at = now()
                    WHERE conversation_id = %s AND status IN
                        ('QUEUED', 'RUNNING', 'RETRY_WAIT')""",
                    (conversation_id,),
                )
                cursor.execute(
                    """
                    UPDATE ai.conversation SET status = 'CANCELLED', updated_at = now(),
                        row_version = row_version + 1
                    WHERE id = %s AND owner_id = %s AND status = 'ACTIVE'
                    """,
                    (conversation_id, owner_id),
                )
                return cursor.rowcount == 1

    def expire_due_conversations(
        self, *, now: datetime | None = None, batch_size: int = 100
    ) -> tuple[UUID, ...]:
        """Mark due active conversations expired, retaining unresolved attempts."""

        if not 1 <= batch_size <= 1000:
            raise ValueError("cleanup batch size is invalid")
        cleanup_time = now or datetime.now(UTC)
        if cleanup_time.tzinfo is None or cleanup_time.utcoffset() is None:
            raise ValueError("cleanup timestamp must be timezone-aware")
        with self._connection.transaction():
            with self._connection.cursor() as cursor:
                cursor.execute(
                    """
                    WITH due AS (
                        SELECT c.id FROM ai.conversation c
                        WHERE c.status = 'ACTIVE'
                            AND (c.idle_expires_at <= %s OR c.absolute_expires_at <= %s)
                            AND NOT EXISTS (
                                SELECT 1 FROM ai.draft_version d
                                LEFT JOIN ai.submission_attempt a
                                    ON a.draft_version_id = d.id
                                WHERE d.conversation_id = c.id AND (
                                    d.status IN ('SUBMITTING', 'SUBMISSION_UNKNOWN')
                                    OR a.status IN ('SUBMITTING', 'SUBMISSION_UNKNOWN')
                                )
                            )
                        ORDER BY c.absolute_expires_at, c.id
                        LIMIT %s FOR UPDATE OF c SKIP LOCKED
                    )
                    UPDATE ai.conversation c SET status = 'EXPIRED',
                        updated_at = %s, row_version = row_version + 1
                    FROM due WHERE c.id = due.id AND c.status = 'ACTIVE'
                    RETURNING c.id
                    """,
                    (cleanup_time, cleanup_time, batch_size, cleanup_time),
                )
                expired = tuple(row[0] for row in cursor.fetchall())
                if expired:
                    cursor.execute(
                        """UPDATE ai.ai_run SET status = 'CANCELLED',
                            completed_at = now(), lease_expires_at = NULL,
                            updated_at = now()
                        WHERE conversation_id = ANY(%s) AND status IN
                            ('QUEUED', 'RUNNING', 'RETRY_WAIT')""",
                        (list(expired),),
                    )
                return expired

    def _lock_owned_conversation(
        self, owner_id: UUID, conversation_id: UUID
    ) -> ConversationRecord:
        with self._connection.cursor() as cursor:
            cursor.execute(
                """
                SELECT id, owner_id, status, created_at,
                    idle_expires_at, absolute_expires_at, row_version
                FROM ai.conversation WHERE id = %s AND owner_id = %s FOR UPDATE
                """,
                (conversation_id, owner_id),
            )
            row = cursor.fetchone()
        if row is None:
            raise NotOwned("conversation not found")
        return _conversation(row)

    @staticmethod
    def _require_active_unexpired(
        conversation: ConversationRecord, now: datetime
    ) -> None:
        if conversation.status is not ConversationStatus.ACTIVE:
            raise InvalidTransition("conversation is terminal")
        if (
            now >= conversation.idle_expires_at
            or now >= conversation.absolute_expires_at
        ):
            raise InvalidTransition("conversation has expired")

    def _has_unresolved_attempt(self, conversation_id: UUID) -> bool:
        with self._connection.cursor() as cursor:
            cursor.execute(
                """
                SELECT EXISTS (
                    SELECT 1 FROM ai.draft_version d
                    LEFT JOIN ai.submission_attempt a ON a.draft_version_id = d.id
                    WHERE d.conversation_id = %s AND (
                        d.status = ANY(%s) OR a.status = ANY(%s)
                    )
                )
                """,
                (
                    conversation_id,
                    list(_UNRESOLVED_ATTEMPTS),
                    list(_UNRESOLVED_ATTEMPTS),
                ),
            )
            return bool(_required_row(cursor)[0])

    def _get_message_by_client_id(
        self, conversation_id: UUID, client_message_id: UUID
    ) -> MessageRecord | None:
        with self._connection.cursor() as cursor:
            cursor.execute(
                """
                SELECT id, conversation_id, sequence, client_message_id,
                    role, content, created_at
                FROM ai.message WHERE conversation_id = %s AND client_message_id = %s
                """,
                (conversation_id, client_message_id),
            )
            row = cursor.fetchone()
        if row is None:
            return None
        return MessageRecord(
            id=row[0],
            conversation_id=row[1],
            sequence=row[2],
            client_message_id=row[3],
            role=MessageRole(row[4]),
            content=row[5],
            created_at=row[6],
            replayed=False,
        )

    @staticmethod
    def _run(row: tuple[Any, ...]) -> RunRecord:
        return RunRecord(
            id=row[0],
            conversation_id=row[1],
            message_id=row[2],
            status=row[3],
            fencing_token=row[4],
        )

    @staticmethod
    def _attempt(row: tuple[Any, ...]) -> SubmissionAttemptRecord:
        return SubmissionAttemptRecord(
            id=row[0],
            draft_version_id=row[1],
            express_idempotency_key=row[2],
            exact_payload=bytes(row[3]),
            payload_sha256=bytes(row[4]),
            status=row[5],
        )
