"""TLS and request-contract tests for the fixed Express resolver client."""

from __future__ import annotations

import json
import os
import re
import socket
import ssl
import subprocess
import threading
from collections.abc import Iterator
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import TypedDict
from uuid import UUID

import httpx
import pytest

from app.auth.express_client import (
    ExpressResolverConfig,
    ExpressSessionResolver,
    RequestContextNotFoundError,
    ResolverConfigurationError,
    ResolverProtocolError,
    ResolverUnavailableError,
    SessionRejectedError,
    build_tls_context,
)

_WEB_ORIGIN = "https://portfolio.example"
_SESSION_TOKEN = ".".join(
    (
        "eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9",
        "eyJzdWIiOiJ0ZXN0In0",
        "dGVzdC1zaWduYXR1cmU",
    )
)
_CSRF_TOKEN = "b" * 43


@dataclass(frozen=True)
class _TestCertificates:
    directory: Path
    ca: Path
    other_ca: Path
    valid_cert: Path
    valid_key: Path
    wrong_host_cert: Path
    wrong_host_key: Path
    expired_cert: Path
    expired_key: Path
    future_cert: Path
    future_key: Path


class _RiskRequestPayload(TypedDict):
    requestId: str
    requesterId: str
    requestVersion: int
    status: str
    type: str
    category: str
    reason: str
    amount: str
    submittedAt: str
    validUntil: str


class _RiskHistoryPayload(TypedDict):
    lookbackDays: int
    sampleCount: int
    comparableAmountCount: int
    sameAmountCount: int
    exactReasonMatchCount: int
    sampleTruncated: bool
    medianAmount: str
    maximumAmount: str
    windowStart: str
    windowEnd: str


class _RiskContextPayload(TypedDict):
    request: _RiskRequestPayload
    history: _RiskHistoryPayload


def _openssl(directory: Path, *arguments: str) -> None:
    try:
        subprocess.run(
            [os.environ.get("OPENSSL_BIN", "openssl"), *arguments],
            cwd=directory,
            check=True,
            capture_output=True,
            text=True,
            timeout=20,
        )
    except (OSError, subprocess.SubprocessError):
        raise RuntimeError("OpenSSL test certificate operation failed") from None


def _make_ca(directory: Path, name: str) -> tuple[Path, Path]:
    key = directory / f"{name}.key"
    certificate = directory / f"{name}.pem"
    _openssl(
        directory,
        "req",
        "-x509",
        "-newkey",
        "rsa:2048",
        "-nodes",
        "-days",
        "30",
        "-keyout",
        str(key),
        "-out",
        str(certificate),
        "-subj",
        f"/CN={name}",
        "-addext",
        "basicConstraints=critical,CA:TRUE",
        "-addext",
        "keyUsage=critical,keyCertSign,cRLSign",
    )
    return key, certificate


def _issue_server_certificate(
    directory: Path,
    *,
    ca_key: Path,
    ca_certificate: Path,
    serial: int,
    label: str,
    dns_name: str,
    not_before: datetime,
    not_after: datetime,
) -> tuple[Path, Path]:
    key = directory / f"{label}.key"
    request = directory / f"{label}.csr"
    certificate = directory / f"{label}.pem"
    _openssl(
        directory,
        "req",
        "-new",
        "-newkey",
        "rsa:2048",
        "-nodes",
        "-keyout",
        str(key),
        "-out",
        str(request),
        "-subj",
        f"/CN={dns_name}",
        "-addext",
        f"subjectAltName=DNS:{dns_name}",
    )
    config = directory / f"{label}.cnf"
    database = directory / f"{label}.index"
    new_certificates = directory / f"{label}.newcerts"
    new_certificates.mkdir()
    database.write_text("", encoding="ascii")
    serial_path = directory / f"{label}.serial"
    serial_path.write_text(f"{serial:04X}\n", encoding="ascii")
    config.write_text(
        "\n".join(
            (
                "[ ca ]",
                "default_ca = local_ca",
                "[ local_ca ]",
                f"dir = {directory}",
                f"database = {database}",
                f"new_certs_dir = {new_certificates}",
                f"certificate = {ca_certificate}",
                f"private_key = {ca_key}",
                f"serial = {serial_path}",
                "default_md = sha256",
                "default_days = 2",
                "policy = local_policy",
                "copy_extensions = copy",
                "unique_subject = no",
                "[ local_policy ]",
                "commonName = supplied",
                "",
            )
        ),
        encoding="utf-8",
    )
    date_format = "%y%m%d%H%M%SZ"
    _openssl(
        directory,
        "ca",
        "-config",
        str(config),
        "-batch",
        "-notext",
        "-startdate",
        not_before.strftime(date_format),
        "-enddate",
        not_after.strftime(date_format),
        "-in",
        str(request),
        "-out",
        str(certificate),
    )
    return certificate, key


@pytest.fixture(scope="module")
def _test_certificates() -> Iterator[_TestCertificates]:
    with TemporaryDirectory(prefix="aegiscore-ai-resolver-tls-") as temporary:
        directory = Path(temporary)
        ca_key, ca = _make_ca(directory, "aegiscore-test-ca")
        _other_key, other_ca = _make_ca(directory, "untrusted-test-ca")
        now = datetime.now(UTC).replace(microsecond=0)
        valid_cert, valid_key = _issue_server_certificate(
            directory,
            ca_key=ca_key,
            ca_certificate=ca,
            serial=1,
            label="valid-server",
            dns_name="aegiscore-api-internal",
            not_before=now - timedelta(hours=1),
            not_after=now + timedelta(days=2),
        )
        wrong_cert, wrong_key = _issue_server_certificate(
            directory,
            ca_key=ca_key,
            ca_certificate=ca,
            serial=2,
            label="wrong-host-server",
            dns_name="wrong.example",
            not_before=now - timedelta(hours=1),
            not_after=now + timedelta(days=2),
        )
        expired_cert, expired_key = _issue_server_certificate(
            directory,
            ca_key=ca_key,
            ca_certificate=ca,
            serial=3,
            label="expired-server",
            dns_name="aegiscore-api-internal",
            not_before=now - timedelta(days=3),
            not_after=now - timedelta(days=2),
        )
        future_cert, future_key = _issue_server_certificate(
            directory,
            ca_key=ca_key,
            ca_certificate=ca,
            serial=4,
            label="future-server",
            dns_name="aegiscore-api-internal",
            not_before=now + timedelta(days=1),
            not_after=now + timedelta(days=2),
        )
        yield _TestCertificates(
            directory,
            ca,
            other_ca,
            valid_cert,
            valid_key,
            wrong_cert,
            wrong_key,
            expired_cert,
            expired_key,
            future_cert,
            future_key,
        )


def _config(directory: Path, ca: Path) -> ExpressResolverConfig:
    credential_file = directory / "service-credential"
    credential_file.write_text("s" * 43 + "\n", encoding="ascii")
    return ExpressResolverConfig(
        origin="https://aegiscore-api-internal:3443",
        ca_file=ca,
        service_id="ai-service",
        key_id="task4-test-key",
        credential_file=credential_file,
        web_origin=_WEB_ORIGIN,
        timeout_seconds=1.5,
    )


def _success_payload() -> dict[str, object]:
    now = datetime.now(UTC)
    return {
        "userId": "00000000-0000-4000-8000-000000000001",
        "active": True,
        "roles": ["REQUESTER"],
        "sessionExpiresAt": (now + timedelta(minutes=15)).isoformat(),
        "validUntil": (now + timedelta(seconds=20)).isoformat(),
    }


def _policy_context_payload() -> dict[str, object]:
    return {
        "requestId": "00000000-0000-4000-8000-000000000002",
        "version": 3,
        "status": "PENDING",
        "submittedAt": datetime.now(UTC).isoformat(),
        "type": "EXPENSE",
        "category": "Travel",
        "reason": "Customer workshop travel",
        "caller": {
            "requester": True,
            "administrator": False,
            "currentAssignedApprover": False,
            "historicalAssignment": False,
        },
        "validUntil": (datetime.now(UTC) + timedelta(seconds=20)).isoformat(),
    }


def _risk_context_payload() -> _RiskContextPayload:
    now = datetime.now(UTC)
    return {
        "request": {
            "requestId": "00000000-0000-4000-8000-000000000002",
            "requesterId": "00000000-0000-4000-8000-000000000001",
            "requestVersion": 1,
            "status": "PENDING",
            "type": "EXPENSE",
            "category": "Travel",
            "reason": "Customer workshop travel",
            "amount": "100.00",
            "submittedAt": (now - timedelta(minutes=1)).isoformat(),
            "validUntil": (now + timedelta(seconds=20)).isoformat(),
        },
        "history": {
            "lookbackDays": 365,
            "sampleCount": 3,
            "comparableAmountCount": 3,
            "sameAmountCount": 1,
            "exactReasonMatchCount": 1,
            "sampleTruncated": False,
            "medianAmount": "75.00",
            "maximumAmount": "100.00",
            "windowStart": (now - timedelta(days=365)).isoformat(),
            "windowEnd": (now - timedelta(minutes=1)).isoformat(),
        },
    }


def _perform_tls_handshake(
    context: ssl.SSLContext,
    certificate: Path,
    private_key: Path,
    *,
    hostname: str = "aegiscore-api-internal",
) -> None:
    server_context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    server_context.load_cert_chain(certificate, private_key)
    listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    listener.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    listener.bind(("127.0.0.1", 0))
    listener.listen(1)
    listener.settimeout(3)
    port = listener.getsockname()[1]

    def accept_one() -> None:
        try:
            connection, _address = listener.accept()
            with server_context.wrap_socket(connection, server_side=True):
                pass
        except (OSError, ssl.SSLError):
            pass
        finally:
            listener.close()

    thread = threading.Thread(target=accept_one, daemon=True)
    thread.start()
    try:
        raw = socket.create_connection(("127.0.0.1", port), timeout=3)
        with context.wrap_socket(raw, server_hostname=hostname):
            pass
    finally:
        listener.close()
        thread.join(timeout=3)


def test_fixed_url_allowlisted_headers_and_minimal_response(
    _test_certificates: _TestCertificates, caplog: pytest.LogCaptureFixture
) -> None:
    async def run() -> None:
        seen: list[httpx.Request] = []

        async def handler(request: httpx.Request) -> httpx.Response:
            seen.append(request)
            return httpx.Response(
                200,
                json=_success_payload(),
                headers={"Cache-Control": "no-store"},
            )

        config = _config(_test_certificates.directory, _test_certificates.ca)
        resolver = ExpressSessionResolver(
            config, transport=httpx.MockTransport(handler)
        )
        cookie_header = "; ".join(
            ("theme=dark", f"__Host-aegiscore={_SESSION_TOKEN}", "other=value")
        )
        try:
            result = await resolver.resolve_session(
                cookie_header=cookie_header,
                origin=_WEB_ORIGIN,
                csrf_token=_CSRF_TOKEN,
            )
        finally:
            await resolver.aclose()

        assert result.user_id == UUID("00000000-0000-4000-8000-000000000001")
        assert result.roles == ["REQUESTER"]
        assert len(seen) == 1
        request = seen[0]
        assert request.method == "POST"
        assert str(request.url) == (
            "https://aegiscore-api-internal:3443/internal/v1/session/resolve"
        )
        assert request.headers["cookie"] == f"__Host-aegiscore={_SESSION_TOKEN}"
        assert request.headers["origin"] == _WEB_ORIGIN
        assert request.headers["x-csrf-token"] == _CSRF_TOKEN
        assert request.headers["x-aegis-service-id"] == "ai-service"
        assert request.headers["x-aegis-service-key-id"] == "task4-test-key"
        assert re.fullmatch(r"[0-9a-f-]{36}", request.headers["x-correlation-id"])
        for forbidden in (
            "authorization",
            "x-forwarded-for",
            "x-aegis-user-id",
            "x-aegis-user-roles",
        ):
            assert forbidden not in request.headers
        assert _SESSION_TOKEN not in caplog.text
        assert _CSRF_TOKEN not in caplog.text
        assert "s" * 43 not in caplog.text

    import asyncio

    asyncio.run(run())


@pytest.mark.parametrize(
    ("origin", "cookie_header", "csrf_token"),
    [
        ("https://attacker.example", f"__Host-aegiscore={_SESSION_TOKEN}", _CSRF_TOKEN),
        (_WEB_ORIGIN, "other=value", _CSRF_TOKEN),
        (_WEB_ORIGIN, "__Host-aegiscore=not-a-jwt-token", _CSRF_TOKEN),
        (
            _WEB_ORIGIN,
            f"__Host-aegiscore={_SESSION_TOKEN}; __Host-aegiscore={_SESSION_TOKEN}",
            _CSRF_TOKEN,
        ),
        (_WEB_ORIGIN, f"__Host-aegiscore={_SESSION_TOKEN}", "bad"),
    ],
)
def test_rejects_invalid_origin_cookie_or_csrf_before_transport(
    _test_certificates: _TestCertificates,
    origin: str,
    cookie_header: str,
    csrf_token: str,
) -> None:
    import asyncio

    async def run() -> None:
        calls = 0

        async def handler(_request: httpx.Request) -> httpx.Response:
            nonlocal calls
            calls += 1
            return httpx.Response(
                200, json=_success_payload(), headers={"Cache-Control": "no-store"}
            )

        resolver = ExpressSessionResolver(
            _config(_test_certificates.directory, _test_certificates.ca),
            transport=httpx.MockTransport(handler),
        )
        try:
            with pytest.raises(SessionRejectedError):
                await resolver.resolve_session(
                    cookie_header=cookie_header, origin=origin, csrf_token=csrf_token
                )
            assert calls == 0
        finally:
            await resolver.aclose()

    asyncio.run(run())


@pytest.mark.parametrize("status", [401, 403, 429, 500, 503])
def test_upstream_failures_are_sanitized(
    _test_certificates: _TestCertificates, status: int
) -> None:
    import asyncio

    async def run() -> None:
        async def handler(_request: httpx.Request) -> httpx.Response:
            return httpx.Response(status, text="synthetic sensitive response body")

        resolver = ExpressSessionResolver(
            _config(_test_certificates.directory, _test_certificates.ca),
            transport=httpx.MockTransport(handler),
        )
        try:
            expected = (
                SessionRejectedError
                if status in (401, 403)
                else ResolverUnavailableError
            )
            with pytest.raises(expected) as error:
                await resolver.resolve_session(
                    cookie_header=f"__Host-aegiscore={_SESSION_TOKEN}",
                    origin=_WEB_ORIGIN,
                    csrf_token=_CSRF_TOKEN,
                )
            assert "synthetic sensitive" not in str(error.value)
        finally:
            await resolver.aclose()

    asyncio.run(run())


def test_redirect_is_not_followed_and_timeout_is_bounded(
    _test_certificates: _TestCertificates,
) -> None:
    import asyncio

    async def run() -> None:
        seen: list[str] = []

        async def redirect_handler(request: httpx.Request) -> httpx.Response:
            seen.append(str(request.url))
            return httpx.Response(
                307, headers={"Location": "https://attacker.example/"}
            )

        resolver = ExpressSessionResolver(
            _config(_test_certificates.directory, _test_certificates.ca),
            transport=httpx.MockTransport(redirect_handler),
        )
        try:
            with pytest.raises(ResolverUnavailableError):
                await resolver.resolve_session(
                    cookie_header=f"__Host-aegiscore={_SESSION_TOKEN}",
                    origin=_WEB_ORIGIN,
                    csrf_token=_CSRF_TOKEN,
                )
            assert seen == [
                "https://aegiscore-api-internal:3443/internal/v1/session/resolve"
            ]
        finally:
            await resolver.aclose()

        async def timeout_handler(_request: httpx.Request) -> httpx.Response:
            raise httpx.ConnectTimeout("synthetic connection detail")

        resolver = ExpressSessionResolver(
            _config(_test_certificates.directory, _test_certificates.ca),
            transport=httpx.MockTransport(timeout_handler),
        )
        try:
            with pytest.raises(ResolverUnavailableError) as error:
                await resolver.resolve_session(
                    cookie_header=f"__Host-aegiscore={_SESSION_TOKEN}",
                    origin=_WEB_ORIGIN,
                    csrf_token=_CSRF_TOKEN,
                )
            assert str(error.value) == "Express session resolver is unavailable"
        finally:
            await resolver.aclose()

    asyncio.run(run())


def test_invalid_or_unbounded_response_is_rejected(
    _test_certificates: _TestCertificates,
) -> None:
    import asyncio

    async def run() -> None:
        payload = _success_payload()
        payload["validUntil"] = (datetime.now(UTC) + timedelta(seconds=31)).isoformat()

        async def handler(_request: httpx.Request) -> httpx.Response:
            return httpx.Response(
                200, json=payload, headers={"Cache-Control": "no-store"}
            )

        resolver = ExpressSessionResolver(
            _config(_test_certificates.directory, _test_certificates.ca),
            transport=httpx.MockTransport(handler),
        )
        try:
            with pytest.raises(ResolverProtocolError):
                await resolver.resolve_session(
                    cookie_header=f"__Host-aegiscore={_SESSION_TOKEN}",
                    origin=_WEB_ORIGIN,
                    csrf_token=_CSRF_TOKEN,
                )
        finally:
            await resolver.aclose()

        async def cacheable_handler(_request: httpx.Request) -> httpx.Response:
            return httpx.Response(200, json=_success_payload())

        resolver = ExpressSessionResolver(
            _config(_test_certificates.directory, _test_certificates.ca),
            transport=httpx.MockTransport(cacheable_handler),
        )
        try:
            with pytest.raises(ResolverProtocolError):
                await resolver.resolve_session(
                    cookie_header=f"__Host-aegiscore={_SESSION_TOKEN}",
                    origin=_WEB_ORIGIN,
                    csrf_token=_CSRF_TOKEN,
                )
        finally:
            await resolver.aclose()

        async def oversized_handler(_request: httpx.Request) -> httpx.Response:
            return httpx.Response(
                200,
                content=b"x" * 4097,
                headers={
                    "Cache-Control": "no-store",
                    "Content-Type": "application/json",
                },
            )

        resolver = ExpressSessionResolver(
            _config(_test_certificates.directory, _test_certificates.ca),
            transport=httpx.MockTransport(oversized_handler),
        )
        try:
            with pytest.raises(ResolverProtocolError, match="too large"):
                await resolver.resolve_session(
                    cookie_header=f"__Host-aegiscore={_SESSION_TOKEN}",
                    origin=_WEB_ORIGIN,
                    csrf_token=_CSRF_TOKEN,
                )
        finally:
            await resolver.aclose()

        async def wrong_content_type_handler(
            _request: httpx.Request,
        ) -> httpx.Response:
            return httpx.Response(
                200,
                content=b"{}",
                headers={"Cache-Control": "no-store", "Content-Type": "text/plain"},
            )

        resolver = ExpressSessionResolver(
            _config(_test_certificates.directory, _test_certificates.ca),
            transport=httpx.MockTransport(wrong_content_type_handler),
        )
        try:
            with pytest.raises(ResolverProtocolError, match="content type"):
                await resolver.resolve_session(
                    cookie_header=f"__Host-aegiscore={_SESSION_TOKEN}",
                    origin=_WEB_ORIGIN,
                    csrf_token=_CSRF_TOKEN,
                )
        finally:
            await resolver.aclose()

    asyncio.run(run())


def test_https_origin_hostname_and_fixed_path_are_mandatory(
    _test_certificates: _TestCertificates,
) -> None:
    credential_file = _test_certificates.directory / "origin-test-credential"
    credential_file.write_text("s" * 43, encoding="ascii")
    for origin in (
        "http://aegiscore-api-internal:3443",
        "https://untrusted.example:3443",
        "https://aegiscore-api-internal:3443/other-path",
        "https://aegiscore-api-internal:invalid",
    ):
        with pytest.raises(ResolverConfigurationError):
            ExpressResolverConfig(
                origin,
                _test_certificates.ca,
                "ai-service",
                "task4-test-key",
                credential_file,
                _WEB_ORIGIN,
            )


def test_runtime_configuration_uses_required_fixed_transport_settings(
    _test_certificates: _TestCertificates,
) -> None:
    credential_file = _test_certificates.directory / "environment-credential"
    credential_file.write_text("s" * 43, encoding="ascii")
    values = {
        "AI_EXPRESS_RESOLVER_ORIGIN": "https://aegiscore-api-internal:3443",
        "AI_EXPRESS_RESOLVER_CA_FILE": str(_test_certificates.ca),
        "AI_EXPRESS_RESOLVER_SERVICE_ID": "ai-service",
        "AI_EXPRESS_RESOLVER_KEY_ID": "task4-test-key",
        "AI_EXPRESS_RESOLVER_CREDENTIAL_FILE": str(credential_file),
        "AI_EXPRESS_RESOLVER_WEB_ORIGIN": _WEB_ORIGIN,
        "AI_EXPRESS_RESOLVER_TIMEOUT_SECONDS": "1.5",
    }
    config = ExpressResolverConfig.from_environment(values)
    assert config.origin == values["AI_EXPRESS_RESOLVER_ORIGIN"]
    assert config.ca_file == _test_certificates.ca
    assert config.key_id == "task4-test-key"
    assert config.credential_file == credential_file
    assert config.timeout_seconds == 1.5

    with pytest.raises(ResolverConfigurationError):
        ExpressResolverConfig.from_environment({})
    with pytest.raises(ResolverConfigurationError):
        ExpressResolverConfig.from_environment(
            {**values, "AI_EXPRESS_RESOLVER_TIMEOUT_SECONDS": "6"}
        )


def test_policy_context_uses_fixed_path_original_cookie_and_exact_body(
    _test_certificates: _TestCertificates, caplog: pytest.LogCaptureFixture
) -> None:
    async def run() -> None:
        seen: list[httpx.Request] = []

        async def handler(request: httpx.Request) -> httpx.Response:
            seen.append(request)
            return httpx.Response(
                200,
                json=_policy_context_payload(),
                headers={"Cache-Control": "no-store"},
            )

        resolver = ExpressSessionResolver(
            _config(_test_certificates.directory, _test_certificates.ca),
            transport=httpx.MockTransport(handler),
        )
        try:
            result = await resolver.resolve_policy_context(
                request_id=UUID("00000000-0000-4000-8000-000000000002"),
                cookie_header=f"__Host-aegiscore={_SESSION_TOKEN}",
                origin=_WEB_ORIGIN,
                csrf_token=_CSRF_TOKEN,
            )
        finally:
            await resolver.aclose()
        assert result.version == 3
        assert result.caller.requester
        assert len(seen) == 1
        sent = seen[0]
        assert sent.url.path == "/internal/v1/requests/policy-context"
        assert sent.headers["cookie"] == f"__Host-aegiscore={_SESSION_TOKEN}"
        assert sent.headers["origin"] == _WEB_ORIGIN
        assert sent.headers["x-csrf-token"] == _CSRF_TOKEN
        assert json.loads(sent.content) == {
            "requestId": "00000000-0000-4000-8000-000000000002"
        }
        assert "authorization" not in sent.headers
        assert "x-aegis-user-id" not in sent.headers
        assert _SESSION_TOKEN not in caplog.text
        assert _CSRF_TOKEN not in caplog.text

    import asyncio

    asyncio.run(run())


def test_policy_context_rejects_expiry_and_unavailable_access(
    _test_certificates: _TestCertificates,
) -> None:
    async def run() -> None:
        expired_payload = _policy_context_payload()
        expired_payload["validUntil"] = (
            datetime.now(UTC) - timedelta(seconds=1)
        ).isoformat()

        async def expired_handler(_request: httpx.Request) -> httpx.Response:
            return httpx.Response(
                200,
                json=expired_payload,
                headers={"Cache-Control": "no-store"},
            )

        resolver = ExpressSessionResolver(
            _config(_test_certificates.directory, _test_certificates.ca),
            transport=httpx.MockTransport(expired_handler),
        )
        try:
            with pytest.raises(ResolverProtocolError):
                await resolver.resolve_policy_context(
                    request_id=UUID("00000000-0000-4000-8000-000000000002"),
                    cookie_header=f"__Host-aegiscore={_SESSION_TOKEN}",
                    origin=_WEB_ORIGIN,
                    csrf_token=_CSRF_TOKEN,
                )
        finally:
            await resolver.aclose()

        async def denied_handler(_request: httpx.Request) -> httpx.Response:
            return httpx.Response(404)

        resolver = ExpressSessionResolver(
            _config(_test_certificates.directory, _test_certificates.ca),
            transport=httpx.MockTransport(denied_handler),
        )
        try:
            with pytest.raises(RequestContextNotFoundError):
                await resolver.resolve_policy_context(
                    request_id=UUID("00000000-0000-4000-8000-000000000002"),
                    cookie_header=f"__Host-aegiscore={_SESSION_TOKEN}",
                    origin=_WEB_ORIGIN,
                    csrf_token=_CSRF_TOKEN,
                )
        finally:
            await resolver.aclose()

    import asyncio

    asyncio.run(run())


def test_risk_context_uses_fixed_path_and_minimized_authorized_contract(
    _test_certificates: _TestCertificates, caplog: pytest.LogCaptureFixture
) -> None:
    async def run() -> None:
        seen: list[httpx.Request] = []

        async def handler(request: httpx.Request) -> httpx.Response:
            seen.append(request)
            return httpx.Response(
                200,
                json=_risk_context_payload(),
                headers={"Cache-Control": "no-store"},
            )

        resolver = ExpressSessionResolver(
            _config(_test_certificates.directory, _test_certificates.ca),
            transport=httpx.MockTransport(handler),
        )
        try:
            result = await resolver.resolve_risk_context(
                request_id=UUID("00000000-0000-4000-8000-000000000002"),
                cookie_header=f"__Host-aegiscore={_SESSION_TOKEN}",
                origin=_WEB_ORIGIN,
                csrf_token=_CSRF_TOKEN,
            )
        finally:
            await resolver.aclose()

        assert result.history.sample_count == 3
        assert result.history.same_amount_count == 1
        assert len(seen) == 1
        sent = seen[0]
        assert sent.url.path == "/internal/v1/requests/risk-context"
        assert sent.headers["cookie"] == f"__Host-aegiscore={_SESSION_TOKEN}"
        assert sent.headers["origin"] == _WEB_ORIGIN
        assert sent.headers["x-csrf-token"] == _CSRF_TOKEN
        assert json.loads(sent.content) == {
            "requestId": "00000000-0000-4000-8000-000000000002"
        }
        assert "authorization" not in sent.headers
        assert "x-aegis-user-id" not in sent.headers
        assert _SESSION_TOKEN not in caplog.text
        assert _CSRF_TOKEN not in caplog.text

    import asyncio

    asyncio.run(run())


def test_risk_context_rejects_expired_or_unauthorized_responses(
    _test_certificates: _TestCertificates,
) -> None:
    async def run() -> None:
        expired_payload = _risk_context_payload()
        expired_payload["request"]["validUntil"] = (
            datetime.now(UTC) - timedelta(seconds=1)
        ).isoformat()

        async def expired_handler(_request: httpx.Request) -> httpx.Response:
            return httpx.Response(
                200,
                json=expired_payload,
                headers={"Cache-Control": "no-store"},
            )

        resolver = ExpressSessionResolver(
            _config(_test_certificates.directory, _test_certificates.ca),
            transport=httpx.MockTransport(expired_handler),
        )
        try:
            with pytest.raises(ResolverProtocolError):
                await resolver.resolve_risk_context(
                    request_id=UUID("00000000-0000-4000-8000-000000000002"),
                    cookie_header=f"__Host-aegiscore={_SESSION_TOKEN}",
                    origin=_WEB_ORIGIN,
                    csrf_token=_CSRF_TOKEN,
                )
        finally:
            await resolver.aclose()

        async def denied_handler(_request: httpx.Request) -> httpx.Response:
            return httpx.Response(404)

        resolver = ExpressSessionResolver(
            _config(_test_certificates.directory, _test_certificates.ca),
            transport=httpx.MockTransport(denied_handler),
        )
        try:
            with pytest.raises(RequestContextNotFoundError):
                await resolver.resolve_risk_context(
                    request_id=UUID("00000000-0000-4000-8000-000000000002"),
                    cookie_header=f"__Host-aegiscore={_SESSION_TOKEN}",
                    origin=_WEB_ORIGIN,
                    csrf_token=_CSRF_TOKEN,
                )
        finally:
            await resolver.aclose()

    import asyncio

    asyncio.run(run())


def test_missing_or_invalid_runtime_credential_is_rejected(
    _test_certificates: _TestCertificates,
) -> None:
    config = _config(_test_certificates.directory, _test_certificates.ca)
    missing = ExpressResolverConfig(
        config.origin,
        config.ca_file,
        config.service_id,
        config.key_id,
        config.credential_file.with_name("missing-credential"),
        config.web_origin,
    )
    with pytest.raises(ResolverConfigurationError):
        ExpressSessionResolver(
            missing, transport=httpx.MockTransport(lambda _r: httpx.Response(200))
        )

    config.credential_file.write_text("too-short", encoding="ascii")
    with pytest.raises(ResolverConfigurationError):
        ExpressSessionResolver(
            config, transport=httpx.MockTransport(lambda _r: httpx.Response(200))
        )


def test_trusted_ca_wrong_hostname_expiry_and_not_yet_valid_are_enforced(
    _test_certificates: _TestCertificates,
) -> None:
    trusted_context = build_tls_context(_test_certificates.ca)
    assert trusted_context.verify_mode == ssl.CERT_REQUIRED
    assert trusted_context.check_hostname
    _perform_tls_handshake(
        trusted_context, _test_certificates.valid_cert, _test_certificates.valid_key
    )

    untrusted_context = build_tls_context(_test_certificates.other_ca)
    with pytest.raises(ssl.SSLCertVerificationError):
        _perform_tls_handshake(
            untrusted_context,
            _test_certificates.valid_cert,
            _test_certificates.valid_key,
        )
    with pytest.raises(ssl.SSLCertVerificationError):
        _perform_tls_handshake(
            trusted_context,
            _test_certificates.wrong_host_cert,
            _test_certificates.wrong_host_key,
        )
    with pytest.raises(ssl.SSLCertVerificationError):
        _perform_tls_handshake(
            trusted_context,
            _test_certificates.expired_cert,
            _test_certificates.expired_key,
        )
    with pytest.raises(ssl.SSLCertVerificationError):
        _perform_tls_handshake(
            trusted_context,
            _test_certificates.future_cert,
            _test_certificates.future_key,
        )
