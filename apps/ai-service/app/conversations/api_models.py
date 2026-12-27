"""Strict HTTP contracts for the authenticated conversation API."""

from __future__ import annotations

from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, StrictInt, StrictStr, model_validator

from app.conversations.models import FieldName, RequestType


class CreateConversationRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    client_request_id: UUID = Field(alias="clientRequestId")


class MessageRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    client_message_id: UUID = Field(alias="clientMessageId")
    content: StrictStr = Field(min_length=1, max_length=4000)
    expected_draft_version: StrictInt | None = Field(
        default=None, alias="expectedDraftVersion", ge=1
    )

    @model_validator(mode="after")
    def content_is_not_blank(self) -> MessageRequest:
        if not self.content.strip():
            raise ValueError("message content is invalid")
        return self


class DraftEditRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    expected_version: StrictInt = Field(alias="expectedVersion", ge=1)
    edits: dict[FieldName, StrictStr | RequestType | None] = Field(min_length=1)


class ConfirmRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    draft_version_id: UUID = Field(alias="draftVersionId")


class CancelRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    expected_row_version: StrictInt = Field(alias="expectedRowVersion", ge=1)
