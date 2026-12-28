"""Bounded, stable JSON views for owner-authorized conversation records."""

from __future__ import annotations

import json
from typing import Any

from app.conversations.models import DraftFields
from app.conversations.validation import DraftValidationError, to_express_submission
from app.db.conversation_repository import ConversationSnapshot, MessageRecord


def message_view(message: MessageRecord) -> dict[str, object]:
    return {
        "id": str(message.id),
        "sequence": message.sequence,
        "clientMessageId": str(message.client_message_id),
        "role": message.role.value,
        "content": message.content,
        "createdAt": message.created_at.isoformat(),
    }


def snapshot_view(snapshot: ConversationSnapshot) -> dict[str, object]:
    fields = DraftFields.model_validate_json(
        json.dumps(snapshot.current_draft.fields, ensure_ascii=False)
    )
    try:
        payload: dict[str, Any] | None = to_express_submission(fields).model_dump(
            mode="json"
        )
    except DraftValidationError:
        payload = None
    return {
        "conversation": {
            "id": str(snapshot.conversation.id),
            "status": snapshot.conversation.status.value,
            "rowVersion": snapshot.conversation.row_version,
            "idleExpiresAt": snapshot.conversation.idle_expires_at.isoformat(),
            "absoluteExpiresAt": snapshot.conversation.absolute_expires_at.isoformat(),
        },
        "messages": [message_view(message) for message in snapshot.messages],
        "draft": {
            "id": str(snapshot.current_draft.id),
            "version": snapshot.current_draft.version,
            "status": snapshot.current_draft.status.value,
            "fields": fields.model_dump(mode="json"),
            "missingFields": [name.value for name in fields.missing_fields()],
            "conflictingFields": [name.value for name in fields.conflicting_fields()],
            "submission": payload,
        },
    }
