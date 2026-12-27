"""Typed runtime configuration for the provider-free service foundation."""

from __future__ import annotations

import os
from typing import Literal

from pydantic import Field, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    """Fail-closed settings; the only supported provider is the local stub."""

    model_config = SettingsConfigDict(
        case_sensitive=True,
        env_prefix="AI_",
        extra="ignore",
    )

    provider: Literal["stub"]
    conversation_retention_mode: Literal["local-synthetic"] = "local-synthetic"
    conversation_idle_ttl_seconds: int = Field(default=1800, ge=60, le=86400)
    conversation_absolute_ttl_seconds: int = Field(default=86400, ge=300, le=604800)
    conversation_cleanup_interval_seconds: int = Field(default=300, ge=30, le=3600)

    @model_validator(mode="after")
    def validate_conversation_ttls(self) -> Settings:
        if self.conversation_idle_ttl_seconds > self.conversation_absolute_ttl_seconds:
            raise ValueError("AI idle TTL cannot exceed the absolute TTL")
        return self


def load_settings() -> Settings:
    """Require an explicit Phase 1 provider selection before app startup."""

    if os.environ.get("AI_PROVIDER") != "stub":
        raise ValueError("AI_PROVIDER must be explicitly set to stub")
    return Settings(provider="stub")
