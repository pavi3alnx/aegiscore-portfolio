"""Fixed-path, TLS-verified Express session resolution client."""

from __future__ import annotations

import os
import re
import ssl
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Literal
from urllib.parse import urlsplit
from uuid import UUID, uuid4

import httpx
from pydantic import BaseModel, ConfigDict, Field, StrictBool, model_validator

from app.risk.models import ResolvedRiskContext

_RESOLVER_HOST = "aegiscore-api-internal"
_RESOLVER_PATH = "/internal/v1/session/resolve"
_POLICY_CONTEXT_PATH = "/internal/v1/requests/policy-context"
_RISK_CONTEXT_PATH = "/internal/v1/requests/risk-context"
_COOKIE_NAME = "__Host-aegiscore"
_SERVICE_ID = "ai-service"
_JWT_PATTERN = re.compile(r"^[A-Za-z0-9_-]+(?:\.[A-Za-z0-9_-]+){2}$")
_CSRF_PATTERN = re.compile(r"^[A-Za-z0-9_-]{32,256}$")
_CREDENTIAL_PATTERN = re.compile(r"^[A-Za-z0-9_-]{43,256}$")
_KEY_ID_PATTERN = re.compile(r"^[A-Za-z0-9._-]{1,64}$")
_ROLE_NAMES = Literal["REQUESTER", "APPROVER", "ADMIN"]


class ResolverClientError(RuntimeError):
    """Base class carrying only a safe, stable failure category."""


class ResolverConfigurationError(ResolverClientError):
    """Raised when runtime-mounted resolver configuration is invalid."""


class SessionRejectedError(ResolverClientError):
    """Raised when Express rejects the browser session or CSRF context."""


class ResolverUnavailableError(ResolverClientError):
    """Raised for timeout, transport, rate-limit, or upstream failures."""


class RequestContextNotFoundError(ResolverClientError):
    """Express does not expose the requested request to this session."""


class ResolverProtocolError(ResolverClientError):
    """Raised when Express returns an invalid or unsafe response."""


@dataclass(frozen=True)
class ExpressResolverConfig:
    """Fixed internal endpoint and mounted trust material for one client."""

    origin: str
    ca_file: Path
    service_id: str
    key_id: str
    credential_file: Path
    web_origin: str
    timeout_seconds: float = 2.0

    def __post_init__(self) -> None:
        try:
            parsed = urlsplit(self.origin)
            port = parsed.port
        except ValueError:
            raise ResolverConfigurationError(
                "Express resolver origin is invalid"
            ) from None
        if (
            parsed.scheme != "https"
            or parsed.hostname != _RESOLVER_HOST
            or parsed.username is not None
            or parsed.password is not None
            or parsed.path not in ("", "/")
            or parsed.query
            or parsed.fragment
            or port is None
        ):
            raise ResolverConfigurationError("Express resolver origin is invalid")
        if self.service_id != _SERVICE_ID:
            raise ResolverConfigurationError("Express resolver service ID is invalid")
        if not _KEY_ID_PATTERN.fullmatch(self.key_id):
            raise ResolverConfigurationError("Express resolver key ID is invalid")
        if not 0.1 <= self.timeout_seconds <= 5.0:
            raise ResolverConfigurationError("Express resolver timeout is invalid")
        web = urlsplit(self.web_origin)
        if (
            web.scheme not in ("http", "https")
            or not web.netloc
            or web.username is not None
            or web.password is not None
            or web.path
            or web.query
            or web.fragment
            or self.web_origin != f"{web.scheme}://{web.netloc}"
        ):
            raise ResolverConfigurationError("Configured web origin is invalid")
        if not self.ca_file.is_absolute() or not self.credential_file.is_absolute():
            raise ResolverConfigurationError("Resolver secret paths must be absolute")

    @classmethod
    def from_environment(
        cls, environ: Mapping[str, str] | None = None
    ) -> ExpressResolverConfig:
        values = os.environ if environ is None else environ
        names = (
            "AI_EXPRESS_RESOLVER_ORIGIN",
            "AI_EXPRESS_RESOLVER_CA_FILE",
            "AI_EXPRESS_RESOLVER_SERVICE_ID",
            "AI_EXPRESS_RESOLVER_KEY_ID",
            "AI_EXPRESS_RESOLVER_CREDENTIAL_FILE",
            "AI_EXPRESS_RESOLVER_WEB_ORIGIN",
        )
        if any(not values.get(name, "").strip() for name in names):
            raise ResolverConfigurationError("Express resolver settings are incomplete")
        try:
            timeout_seconds = float(
                values.get("AI_EXPRESS_RESOLVER_TIMEOUT_SECONDS", "2.0")
            )
            return cls(
                origin=values[names[0]].strip(),
                ca_file=Path(values[names[1]].strip()),
                service_id=values[names[2]].strip(),
                key_id=values[names[3]].strip(),
                credential_file=Path(values[names[4]].strip()),
                web_origin=values[names[5]].strip(),
                timeout_seconds=timeout_seconds,
            )
        except (KeyError, ValueError):
            raise ResolverConfigurationError(
                "Express resolver settings are invalid"
            ) from None


class ResolvedSession(BaseModel):
    """Minimal, short-lived identity context returned by Express."""

    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)

    user_id: UUID = Field(alias="userId")
    active: StrictBool
    roles: list[_ROLE_NAMES]
    session_expires_at: datetime = Field(alias="sessionExpiresAt")
    valid_until: datetime = Field(alias="validUntil")

    @model_validator(mode="after")
    def validate_lifetime(self) -> ResolvedSession:
        expires_at = self.session_expires_at
        valid_until = self.valid_until
        if (
            expires_at.tzinfo is None
            or expires_at.utcoffset() is None
            or valid_until.tzinfo is None
            or valid_until.utcoffset() is None
        ):
            raise ValueError("resolver timestamps must include a timezone")
        now = datetime.now(UTC)
        if (
            not self.active
            or valid_until <= now
            or valid_until > now + timedelta(seconds=30)
            or valid_until > expires_at
            or len(self.roles) != len(set(self.roles))
        ):
            raise ValueError("resolver identity context is not valid")
        return self


class PolicyContextCaller(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)

    requester: StrictBool
    administrator: StrictBool
    current_assigned_approver: StrictBool = Field(alias="currentAssignedApprover")
    historical_assignment: StrictBool = Field(alias="historicalAssignment")

    @model_validator(mode="after")
    def validate_visibility(self) -> PolicyContextCaller:
        if not any(
            (
                self.requester,
                self.administrator,
                self.current_assigned_approver,
                self.historical_assignment,
            )
        ):
            raise ValueError("request context does not describe an authorized caller")
        return self


class ResolvedPolicyContext(BaseModel):
    """Minimal, short-lived facts Express authorized for one request."""

    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)

    request_id: UUID = Field(alias="requestId")
    version: int = Field(ge=1)
    status: Literal["PENDING", "APPROVED", "REJECTED"]
    submitted_at: datetime = Field(alias="submittedAt")
    request_type: Literal["EXPENSE", "ACCESS"] = Field(alias="type")
    category: str = Field(min_length=1, max_length=160)
    reason: str = Field(min_length=1, max_length=2000)
    caller: PolicyContextCaller
    valid_until: datetime = Field(alias="validUntil")

    @model_validator(mode="after")
    def validate_lifetime(self) -> ResolvedPolicyContext:
        submitted_at = self.submitted_at
        valid_until = self.valid_until
        if (
            submitted_at.tzinfo is None
            or submitted_at.utcoffset() != timedelta(0)
            or valid_until.tzinfo is None
            or valid_until.utcoffset() != timedelta(0)
        ):
            raise ValueError("request context timestamps must be UTC")
        now = datetime.now(UTC)
        if valid_until <= now or valid_until > now + timedelta(seconds=30):
            raise ValueError("request context lifetime is invalid")
        return self


def _read_secret_file(path: Path, *, credential: bool) -> str:
    try:
        value = path.read_text(encoding="utf-8").rstrip("\r\n")
    except OSError:
        label = "service credential" if credential else "CA bundle"
        raise ResolverConfigurationError(
            f"Resolver {label} file is unavailable"
        ) from None
    if credential and not _CREDENTIAL_PATTERN.fullmatch(value):
        raise ResolverConfigurationError("Resolver service credential is invalid")
    return value


def build_tls_context(ca_file: Path) -> ssl.SSLContext:
    """Trust only the mounted internal CA and require DNS hostname checks."""

    context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    context.check_hostname = True
    context.verify_mode = ssl.CERT_REQUIRED
    try:
        context.load_verify_locations(cafile=str(ca_file))
    except (OSError, ssl.SSLError):
        raise ResolverConfigurationError("Resolver CA bundle is invalid") from None
    return context


def _session_cookie(cookie_header: str) -> str:
    if not cookie_header or len(cookie_header) > 16_384:
        raise SessionRejectedError("Browser session is unavailable")
    values = [
        part.strip()[len(_COOKIE_NAME) + 1 :]
        for part in cookie_header.split(";")
        if part.strip().startswith(f"{_COOKIE_NAME}=")
    ]
    if (
        len(values) != 1
        or len(values[0]) > 4096
        or not _JWT_PATTERN.fullmatch(values[0])
    ):
        raise SessionRejectedError("Browser session is unavailable")
    return f"{_COOKIE_NAME}={values[0]}"


class ExpressSessionResolver:
    """Calls fixed internal Express operations; never uses an HTTP fallback."""

    def __init__(
        self,
        config: ExpressResolverConfig,
        *,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        self._config = config
        self._credential = _read_secret_file(config.credential_file, credential=True)
        self.tls_context = build_tls_context(config.ca_file)
        self._url = f"{config.origin.rstrip('/')}{_RESOLVER_PATH}"
        self._policy_context_url = f"{config.origin.rstrip('/')}{_POLICY_CONTEXT_PATH}"
        self._risk_context_url = f"{config.origin.rstrip('/')}{_RISK_CONTEXT_PATH}"
        self._client = httpx.AsyncClient(
            verify=self.tls_context,
            timeout=httpx.Timeout(config.timeout_seconds),
            follow_redirects=False,
            trust_env=False,
            transport=transport,
        )

    async def resolve_session(
        self,
        *,
        cookie_header: str,
        origin: str,
        csrf_token: str,
    ) -> ResolvedSession:
        """Resolve the supplied browser cookie with exact Origin and CSRF."""

        cookie = _session_cookie(cookie_header)
        if origin != self._config.web_origin:
            raise SessionRejectedError("Browser origin is not allowed")
        if not _CSRF_PATTERN.fullmatch(csrf_token):
            raise SessionRejectedError("Browser session could not be verified")
        correlation_id = str(uuid4())
        headers = {
            "Accept": "application/json",
            "Cookie": cookie,
            "Origin": origin,
            "X-Aegis-Service-ID": self._config.service_id,
            "X-Aegis-Service-Key-ID": self._config.key_id,
            "X-Aegis-Service-Credential": self._credential,
            "X-CSRF-Token": csrf_token,
            "X-Correlation-ID": correlation_id,
        }
        try:
            async with self._client.stream(
                "POST", self._url, headers=headers
            ) as response:
                if response.status_code in (401, 403):
                    raise SessionRejectedError("Express rejected the browser session")
                if response.status_code != 200:
                    raise ResolverUnavailableError(
                        "Express session resolver is unavailable"
                    )
                cache_control = response.headers.get("cache-control", "").lower()
                if "no-store" not in {
                    value.strip() for value in cache_control.split(",")
                }:
                    raise ResolverProtocolError(
                        "Express resolver response is not cache safe"
                    )
                if (
                    response.headers.get("content-type", "")
                    .split(";", 1)[0]
                    .strip()
                    .lower()
                    != "application/json"
                ):
                    raise ResolverProtocolError(
                        "Express resolver response content type is invalid"
                    )
                body = bytearray()
                async for chunk in response.aiter_bytes():
                    if len(body) + len(chunk) > 4096:
                        raise ResolverProtocolError(
                            "Express resolver response is too large"
                        )
                    body.extend(chunk)
        except httpx.HTTPError:
            raise ResolverUnavailableError(
                "Express session resolver is unavailable"
            ) from None
        try:
            return ResolvedSession.model_validate_json(bytes(body))
        except (ValueError, TypeError):
            raise ResolverProtocolError(
                "Express resolver response is invalid"
            ) from None

    async def resolve_policy_context(
        self,
        *,
        request_id: UUID,
        cookie_header: str,
        origin: str,
        csrf_token: str,
    ) -> ResolvedPolicyContext:
        """Resolve one request context using the original browser session."""

        cookie = _session_cookie(cookie_header)
        if origin != self._config.web_origin:
            raise SessionRejectedError("Browser origin is not allowed")
        if not _CSRF_PATTERN.fullmatch(csrf_token):
            raise SessionRejectedError("Browser session could not be verified")
        headers = {
            "Accept": "application/json",
            "Content-Type": "application/json",
            "Cookie": cookie,
            "Origin": origin,
            "X-Aegis-Service-ID": self._config.service_id,
            "X-Aegis-Service-Key-ID": self._config.key_id,
            "X-Aegis-Service-Credential": self._credential,
            "X-CSRF-Token": csrf_token,
            "X-Correlation-ID": str(uuid4()),
        }
        try:
            async with self._client.stream(
                "POST",
                self._policy_context_url,
                headers=headers,
                json={"requestId": str(request_id)},
            ) as response:
                if response.status_code in (401, 403):
                    raise SessionRejectedError("Express rejected the browser session")
                if response.status_code == 404:
                    raise RequestContextNotFoundError(
                        "Express did not expose the requested request"
                    )
                if response.status_code != 200:
                    raise ResolverUnavailableError(
                        "Express request-context resolver is unavailable"
                    )
                cache_control = response.headers.get("cache-control", "").lower()
                if "no-store" not in {
                    value.strip() for value in cache_control.split(",")
                }:
                    raise ResolverProtocolError(
                        "Express resolver response is not cache safe"
                    )
                if (
                    response.headers.get("content-type", "")
                    .split(";", 1)[0]
                    .strip()
                    .lower()
                    != "application/json"
                ):
                    raise ResolverProtocolError(
                        "Express resolver response content type is invalid"
                    )
                body = bytearray()
                async for chunk in response.aiter_bytes():
                    if len(body) + len(chunk) > 4096:
                        raise ResolverProtocolError(
                            "Express resolver response is too large"
                        )
                    body.extend(chunk)
        except httpx.HTTPError:
            raise ResolverUnavailableError(
                "Express request-context resolver is unavailable"
            ) from None
        try:
            return ResolvedPolicyContext.model_validate_json(bytes(body))
        except (ValueError, TypeError):
            raise ResolverProtocolError("Express request context is invalid") from None

    async def resolve_risk_context(
        self,
        *,
        request_id: UUID,
        cookie_header: str,
        origin: str,
        csrf_token: str,
    ) -> ResolvedRiskContext:
        """Resolve one request and minimized history aggregate from Express."""

        cookie = _session_cookie(cookie_header)
        if origin != self._config.web_origin:
            raise SessionRejectedError("Browser origin is not allowed")
        if not _CSRF_PATTERN.fullmatch(csrf_token):
            raise SessionRejectedError("Browser session could not be verified")
        headers = {
            "Accept": "application/json",
            "Content-Type": "application/json",
            "Cookie": cookie,
            "Origin": origin,
            "X-Aegis-Service-ID": self._config.service_id,
            "X-Aegis-Service-Key-ID": self._config.key_id,
            "X-Aegis-Service-Credential": self._credential,
            "X-CSRF-Token": csrf_token,
            "X-Correlation-ID": str(uuid4()),
        }
        try:
            async with self._client.stream(
                "POST",
                self._risk_context_url,
                headers=headers,
                json={"requestId": str(request_id)},
            ) as response:
                if response.status_code in (401, 403):
                    raise SessionRejectedError("Express rejected the browser session")
                if response.status_code == 404:
                    raise RequestContextNotFoundError(
                        "Express did not expose the requested request"
                    )
                if response.status_code != 200:
                    raise ResolverUnavailableError(
                        "Express risk-context resolver is unavailable"
                    )
                cache_control = response.headers.get("cache-control", "").lower()
                if "no-store" not in {
                    value.strip() for value in cache_control.split(",")
                }:
                    raise ResolverProtocolError(
                        "Express risk context response is not cache safe"
                    )
                if (
                    response.headers.get("content-type", "")
                    .split(";", 1)[0]
                    .strip()
                    .lower()
                    != "application/json"
                ):
                    raise ResolverProtocolError(
                        "Express risk context response content type is invalid"
                    )
                body = bytearray()
                async for chunk in response.aiter_bytes():
                    if len(body) + len(chunk) > 16_384:
                        raise ResolverProtocolError(
                            "Express risk context response is too large"
                        )
                    body.extend(chunk)
        except httpx.HTTPError:
            raise ResolverUnavailableError(
                "Express risk-context resolver is unavailable"
            ) from None
        try:
            return ResolvedRiskContext.model_validate_json(bytes(body))
        except (ValueError, TypeError):
            raise ResolverProtocolError("Express risk context is invalid") from None

    async def aclose(self) -> None:
        await self._client.aclose()
