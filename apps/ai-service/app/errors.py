"""Sanitized errors shared by service handlers and provider contracts."""

from enum import StrEnum


class ErrorCode(StrEnum):
    """Stable error identifiers safe to return to callers."""

    INTERNAL_ERROR = "INTERNAL_ERROR"


class ProviderFailureCode(StrEnum):
    """Typed provider failure categories without provider response content."""

    STUB_FAILURE = "STUB_FAILURE"


class ProviderFailure(Exception):
    """A provider failure carrying only a safe, stable code."""

    def __init__(self, code: ProviderFailureCode) -> None:
        super().__init__(code.value)
        self.code = code
