"""AI repository ownership, lifecycle, idempotency, and cleanup tests."""

from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import uuid4

import psycopg
import pytest

from app.conversations.models import (
    ConversationStatus,
    DraftFields,
    DraftStatus,
    FieldSlot,
    MessageRole,
    RequestType,
)
from app.conversations.validation import resolve_field, to_express_submission
from app.db.conversation_repository import (
    ActiveConversationLimit,
    ConversationRepository,
    InvalidTransition,
    NotOwned,
    ReplayConflict,
)
from app.db.identity import assert_ai_test_database

pytestmark = pytest.mark.integration


def complete_fields(*, amount: str = "45.00") -> DraftFields:
    return DraftFields(
        type=resolve_field(FieldSlot[RequestType](), RequestType.EXPENSE, uuid4()),
        category=resolve_field(FieldSlot[str](), "software", uuid4()),
        reason=resolve_field(FieldSlot[str](), "annual renewal", uuid4()),
        amount=resolve_field(FieldSlot[str](), amount, uuid4()),
    )


def test_owner_scoping_message_replay_and_sequence(
    ai_runtime_connection: psycopg.Connection[Any],
) -> None:
    repository = ConversationRepository(ai_runtime_connection)
    owner_id = uuid4()
    other_owner = uuid4()
    conversation, _ = repository.create_conversation(
        owner_id, idle_ttl_seconds=1800, absolute_ttl_seconds=86400
    )

    with pytest.raises(NotOwned):
        repository.get_owned_conversation(other_owner, conversation.id)

    client_id = uuid4()
    first = repository.append_message(
        owner_id,
        conversation.id,
        client_message_id=client_id,
        role=MessageRole.USER,
        content="Please create an expense request.",
    )
    replay = repository.append_message(
        owner_id,
        conversation.id,
        client_message_id=client_id,
        role=MessageRole.USER,
        content="Please create an expense request.",
    )
    second = repository.append_message(
        owner_id,
        conversation.id,
        client_message_id=uuid4(),
        role=MessageRole.USER,
        content="category: software",
    )

    assert first.sequence == 1
    assert replay.id == first.id
    assert replay.replayed
    assert second.sequence == 2
    with pytest.raises(ReplayConflict):
        repository.append_message(
            owner_id,
            conversation.id,
            client_message_id=client_id,
            role=MessageRole.USER,
            content="Changed content for the same identity",
        )


def test_owner_active_conversation_limit_is_serialized(
    ai_runtime_connection: psycopg.Connection[Any],
) -> None:
    repository = ConversationRepository(ai_runtime_connection)
    owner_id = uuid4()
    repository.create_conversation(
        owner_id,
        idle_ttl_seconds=1800,
        absolute_ttl_seconds=86400,
        active_limit=1,
    )

    with pytest.raises(ActiveConversationLimit):
        repository.create_conversation(
            owner_id,
            idle_ttl_seconds=1800,
            absolute_ttl_seconds=86400,
            active_limit=1,
        )


def test_parallel_messages_receive_unique_monotonic_sequences(
    isolated_ai_test_roles: Any,
) -> None:
    owner_id = uuid4()
    with psycopg.connect(isolated_ai_test_roles.runtime_url) as setup_connection:
        assert_ai_test_database(setup_connection)
        setup_connection.commit()
        repository = ConversationRepository(setup_connection)
        conversation, _ = repository.create_conversation(
            owner_id, idle_ttl_seconds=1800, absolute_ttl_seconds=86400
        )

    def append(number: int) -> int:
        with psycopg.connect(isolated_ai_test_roles.runtime_url) as connection:
            assert_ai_test_database(connection)
            connection.commit()
            message = ConversationRepository(connection).append_message(
                owner_id,
                conversation.id,
                client_message_id=uuid4(),
                role=MessageRole.USER,
                content=f"synthetic concurrent message {number}",
            )
            return message.sequence

    with ThreadPoolExecutor(max_workers=6) as executor:
        sequences = tuple(executor.map(append, range(6)))

    assert sorted(sequences) == [1, 2, 3, 4, 5, 6]


def test_run_replay_lease_recovery_and_fencing(
    ai_runtime_connection: psycopg.Connection[Any],
) -> None:
    repository = ConversationRepository(ai_runtime_connection)
    owner_id = uuid4()
    conversation, _ = repository.create_conversation(
        owner_id, idle_ttl_seconds=1800, absolute_ttl_seconds=86400
    )
    message = repository.append_message(
        owner_id,
        conversation.id,
        client_message_id=uuid4(),
        role=MessageRole.USER,
        content="amount: 45.00",
    )

    first = repository.create_or_get_run(owner_id, message.id)
    replay = repository.create_or_get_run(owner_id, message.id)
    fence_one = repository.claim_run(owner_id, first.id, lease_seconds=30)

    assert replay.id == first.id
    assert fence_one == 1
    assert repository.claim_run(owner_id, first.id, lease_seconds=30) is None
    assert not repository.complete_run(owner_id, first.id, fence_one + 1, "SUCCEEDED")
    assert repository.complete_run(owner_id, first.id, fence_one, "INTERRUPTED")
    fence_two = repository.claim_run(owner_id, first.id, lease_seconds=30)
    assert fence_two == fence_one + 1
    assert repository.complete_run(owner_id, first.id, fence_two, "SUCCEEDED")


def test_run_claim_serializes_one_active_run_per_conversation(
    ai_runtime_connection: psycopg.Connection[Any],
) -> None:
    repository = ConversationRepository(ai_runtime_connection)
    owner_id = uuid4()
    conversation, _ = repository.create_conversation(
        owner_id, idle_ttl_seconds=1800, absolute_ttl_seconds=86400
    )
    first_message = repository.append_message(
        owner_id,
        conversation.id,
        client_message_id=uuid4(),
        role=MessageRole.USER,
        content="first synthetic message",
    )
    second_message = repository.append_message(
        owner_id,
        conversation.id,
        client_message_id=uuid4(),
        role=MessageRole.USER,
        content="second synthetic message",
    )
    first_run = repository.create_or_get_run(owner_id, first_message.id)
    second_run = repository.create_or_get_run(owner_id, second_message.id)
    first_fence = repository.claim_run(owner_id, first_run.id, 30, 2)
    assert first_fence is not None
    assert repository.claim_run(owner_id, second_run.id, 30, 2) is None
    assert repository.complete_run(owner_id, first_run.id, first_fence, "SUCCEEDED")
    assert repository.claim_run(owner_id, second_run.id, 30, 2) is not None


def test_draft_versions_are_immutable_and_ready_requires_valid_fields(
    ai_runtime_connection: psycopg.Connection[Any],
) -> None:
    repository = ConversationRepository(ai_runtime_connection)
    owner_id = uuid4()
    conversation, initial = repository.create_conversation(
        owner_id, idle_ttl_seconds=1800, absolute_ttl_seconds=86400
    )
    incomplete = repository.create_draft_version(
        owner_id, conversation.id, DraftFields(), created_by="user"
    )
    assert initial.version == 1
    assert incomplete.version == 2
    assert incomplete.status is DraftStatus.COLLECTING
    with pytest.raises(InvalidTransition):
        repository.transition_draft(
            owner_id, incomplete.id, DraftStatus.COLLECTING, DraftStatus.READY
        )

    ready = repository.create_draft_version(
        owner_id, conversation.id, complete_fields(), created_by="user"
    )
    assert repository.transition_draft(
        owner_id, ready.id, DraftStatus.COLLECTING, DraftStatus.READY
    )
    with pytest.raises(InvalidTransition):
        repository.transition_draft(
            owner_id, ready.id, DraftStatus.READY, DraftStatus.SUBMITTING
        )
    with pytest.raises(psycopg.errors.InsufficientPrivilege):
        with ai_runtime_connection.transaction():
            ai_runtime_connection.execute(
                "UPDATE ai.draft_version SET fields = '{}'::jsonb WHERE id = %s",
                (ready.id,),
            )
    with pytest.raises(psycopg.errors.RaiseException):
        with ai_runtime_connection.transaction():
            ai_runtime_connection.execute(
                "UPDATE ai.draft_version SET status = 'COLLECTING' WHERE id = %s",
                (ready.id,),
            )
    assert to_express_submission(complete_fields()).amount == "45.00"


def test_confirmation_persists_one_key_and_unknown_outcome_blocks_cleanup(
    ai_runtime_connection: psycopg.Connection[Any],
) -> None:
    repository = ConversationRepository(ai_runtime_connection)
    owner_id = uuid4()
    now = datetime.now(UTC)
    conversation, _ = repository.create_conversation(
        owner_id,
        idle_ttl_seconds=60,
        absolute_ttl_seconds=120,
        now=now,
    )
    draft = repository.create_draft_version(
        owner_id, conversation.id, complete_fields(), created_by="user", now=now
    )
    assert repository.transition_draft(
        owner_id, draft.id, DraftStatus.COLLECTING, DraftStatus.READY
    )
    generated: list[str] = []

    def new_key() -> str:
        value = f"server-key-{len(generated) + 1:08d}"
        generated.append(value)
        return value

    payload = to_express_submission(complete_fields())
    first = repository.create_or_get_submission_attempt(
        owner_id, draft.id, payload, new_key, now=now
    )
    replay = repository.create_or_get_submission_attempt(
        owner_id, draft.id, payload, new_key, now=now + timedelta(seconds=30)
    )
    assert first.express_idempotency_key == replay.express_idempotency_key
    assert first.exact_payload == replay.exact_payload
    assert len(generated) == 1
    assert repository.finish_submission_attempt(
        owner_id, draft.id, "SUBMISSION_UNKNOWN"
    )
    assert not repository.cancel_conversation(owner_id, conversation.id)
    with pytest.raises(InvalidTransition):
        repository.create_draft_version(
            owner_id, conversation.id, complete_fields(), created_by="user"
        )
    expired = repository.expire_due_conversations(now=now + timedelta(days=2))
    assert conversation.id not in expired
    assert repository.get_owned_conversation(owner_id, conversation.id).status is (
        ConversationStatus.ACTIVE
    )
    assert repository.finish_submission_attempt(
        owner_id,
        draft.id,
        "SUBMITTED",
        response={"request": {"id": str(uuid4())}},
    )
    assert repository.get_owned_conversation(owner_id, conversation.id).status is (
        ConversationStatus.SUBMITTED
    )


def test_definitive_rejection_allows_new_version_with_new_key(
    ai_runtime_connection: psycopg.Connection[Any],
) -> None:
    repository = ConversationRepository(ai_runtime_connection)
    owner_id = uuid4()
    conversation, _ = repository.create_conversation(
        owner_id, idle_ttl_seconds=1800, absolute_ttl_seconds=86400
    )
    first_draft = repository.create_draft_version(
        owner_id, conversation.id, complete_fields(), created_by="user"
    )
    assert repository.transition_draft(
        owner_id, first_draft.id, DraftStatus.COLLECTING, DraftStatus.READY
    )
    keys = iter(("server-key-0000001", "server-key-0000002"))
    first_attempt = repository.create_or_get_submission_attempt(
        owner_id,
        first_draft.id,
        to_express_submission(complete_fields()),
        lambda: next(keys),
    )
    assert repository.finish_submission_attempt(owner_id, first_draft.id, "REJECTED")

    second_fields = complete_fields(amount="46.00")
    second_draft = repository.create_draft_version(
        owner_id, conversation.id, second_fields, created_by="user"
    )
    assert second_draft.version == first_draft.version + 1
    assert repository.transition_draft(
        owner_id, second_draft.id, DraftStatus.COLLECTING, DraftStatus.READY
    )
    second_attempt = repository.create_or_get_submission_attempt(
        owner_id,
        second_draft.id,
        to_express_submission(second_fields),
        lambda: next(keys),
    )

    assert (
        first_attempt.express_idempotency_key != second_attempt.express_idempotency_key
    )
