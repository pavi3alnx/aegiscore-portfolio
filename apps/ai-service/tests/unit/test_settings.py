"""Fail-closed provider configuration tests."""

import pytest
from pydantic import ValidationError

from app.settings import Settings, load_settings


def test_explicit_stub_provider_is_accepted() -> None:
    assert Settings(provider="stub").provider == "stub"


def test_unknown_provider_is_rejected() -> None:
    with pytest.raises(ValidationError):
        Settings(provider="production-provider")  # type: ignore[arg-type]


def test_missing_provider_is_rejected(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("AI_PROVIDER", raising=False)

    with pytest.raises(ValueError, match="AI_PROVIDER must be explicitly set to stub"):
        load_settings()
