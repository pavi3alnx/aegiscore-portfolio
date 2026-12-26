"""Typed interface for provider implementations."""

from typing import Protocol
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field


class CompletionRequest(BaseModel):
    """Bounded synthetic input for the provider foundation contract."""

    model_config = ConfigDict(extra="forbid")

    run_id: UUID
    fields: dict[str, str] = Field(default_factory=dict, max_length=8)


class CompletionResponse(BaseModel):
    """Schema-validated provider result with no free-form request echo."""

    model_config = ConfigDict(extra="forbid")

    provider: str
    model_version: str
    run_id: UUID
    field_count: int = Field(ge=0, le=8)
    input_digest: str = Field(pattern=r"^[0-9a-f]{64}$")


class Provider(Protocol):
    """Capability offered by an explicitly selected provider."""

    async def complete(self, request: CompletionRequest) -> CompletionResponse:
        """Return a typed result or a sanitized provider failure."""
