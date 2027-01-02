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
    active_conversation_limit: int = Field(default=5, ge=1, le=20)
    max_conversation_turns: int = Field(default=40, ge=1, le=200)
    max_messages_per_conversation: int = Field(default=80, ge=2, le=400)
    max_user_messages_per_hour: int = Field(default=30, ge=1, le=200)
    max_concurrent_runs_per_user: int = Field(default=2, ge=1, le=10)
    run_lease_seconds: int = Field(default=30, ge=5, le=300)
    max_extraction_attempts: int = Field(default=2, ge=1, le=3)
    policy_admin_enabled: bool = False
    policy_explanations_enabled: bool = False
    risk_analysis_enabled: bool = False
    risk_analysis_user_hourly_limit: int = Field(default=10, ge=1, le=200)
    risk_analysis_global_hourly_limit: int = Field(default=1000, ge=1, le=100_000)
    risk_analysis_max_concurrent_per_user: int = Field(default=2, ge=1, le=10)
    policy_upload_max_bytes: int = Field(
        default=20 * 1024 * 1024, ge=1024, le=20 * 1024 * 1024
    )
    policy_uploads_per_hour: int = Field(default=10, ge=1, le=100)
    policy_parser_lease_seconds: int = Field(default=90, ge=65, le=300)
    policy_parser_wait_seconds: int = Field(default=75, ge=65, le=120)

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
