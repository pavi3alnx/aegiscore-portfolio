"""Typed runtime configuration for the provider-free service foundation."""

import os
from typing import Literal

from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    """Fail-closed settings; the only supported provider is the local stub."""

    model_config = SettingsConfigDict(
        case_sensitive=True,
        env_prefix="AI_",
        extra="ignore",
    )

    provider: Literal["stub"]


def load_settings() -> Settings:
    """Require an explicit Phase 1 provider selection before app startup."""

    if os.environ.get("AI_PROVIDER") != "stub":
        raise ValueError("AI_PROVIDER must be explicitly set to stub")
    return Settings(provider="stub")
