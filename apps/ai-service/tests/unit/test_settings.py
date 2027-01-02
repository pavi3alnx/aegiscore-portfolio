"""Fail-closed provider configuration tests."""

import pytest
from pydantic import ValidationError

from app.settings import Settings, load_settings


def test_explicit_stub_provider_is_accepted() -> None:
    assert Settings(provider="stub").provider == "stub"


def test_local_synthetic_retention_defaults_are_bounded() -> None:
    settings = Settings(provider="stub")

    assert settings.conversation_retention_mode == "local-synthetic"
    assert settings.conversation_idle_ttl_seconds == 1800
    assert settings.conversation_absolute_ttl_seconds == 86400
    assert settings.conversation_cleanup_interval_seconds == 300


def test_risk_analysis_is_disabled_with_bounded_admission_defaults() -> None:
    settings = Settings(provider="stub")

    assert settings.risk_analysis_enabled is False
    assert settings.risk_analysis_user_hourly_limit == 10
    assert settings.risk_analysis_global_hourly_limit == 1000
    assert settings.risk_analysis_max_concurrent_per_user == 2


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("risk_analysis_user_hourly_limit", 0),
        ("risk_analysis_global_hourly_limit", 0),
        ("risk_analysis_max_concurrent_per_user", 0),
    ],
)
def test_risk_analysis_admission_limits_must_be_positive(
    field: str, value: int
) -> None:
    with pytest.raises(ValidationError):
        Settings.model_validate({"provider": "stub", field: value})


def test_idle_ttl_cannot_exceed_absolute_ttl() -> None:
    with pytest.raises(ValidationError):
        Settings(
            provider="stub",
            conversation_idle_ttl_seconds=600,
            conversation_absolute_ttl_seconds=300,
        )


def test_unknown_provider_is_rejected() -> None:
    with pytest.raises(ValidationError):
        Settings(provider="production-provider")  # type: ignore[arg-type]


def test_missing_provider_is_rejected(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("AI_PROVIDER", raising=False)

    with pytest.raises(ValueError, match="AI_PROVIDER must be explicitly set to stub"):
        load_settings()
