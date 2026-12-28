"""Fixed-path client for the authoritative Express request endpoint."""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from uuid import uuid4

import httpx

_SUBMISSION_URL = "http://aegiscore-api-internal:3000/api/v1/requests"
_MAX_RESPONSE_BYTES = 65_536
_COOKIE_PATTERN = re.compile(r"^[A-Za-z0-9_-]+(?:\.[A-Za-z0-9_-]+){2}$")


def _only_session_cookie(cookie_header: str) -> str:
    matches = [
        part.strip()[len("__Host-aegiscore=") :]
        for part in cookie_header.split(";")
        if part.strip().startswith("__Host-aegiscore=")
    ]
    if (
        len(matches) != 1
        or len(matches[0]) > 4096
        or not _COOKIE_PATTERN.fullmatch(matches[0])
    ):
        raise ValueError("browser session cookie is invalid")
    return f"__Host-aegiscore={matches[0]}"


@dataclass(frozen=True)
class SubmissionResponse:
    """Sanitized transport classification; body is bounded JSON only."""

    kind: str
    status_code: int | None
    body: dict[str, object] | None


class ExpressRequestSubmitter:
    """No caller-controlled URL or headers are accepted by this client."""

    def __init__(
        self,
        *,
        transport: httpx.AsyncBaseTransport | None = None,
        timeout_seconds: float = 5.0,
    ) -> None:
        self._client = httpx.AsyncClient(
            timeout=httpx.Timeout(timeout_seconds),
            follow_redirects=False,
            trust_env=False,
            transport=transport,
        )

    async def submit(
        self,
        *,
        cookie: str,
        origin: str,
        csrf_token: str,
        idempotency_key: str,
        exact_payload: bytes,
    ) -> SubmissionResponse:
        headers = {
            "Accept": "application/json",
            "Content-Type": "application/json",
            "Cookie": _only_session_cookie(cookie),
            "Idempotency-Key": idempotency_key,
            "Origin": origin,
            "X-CSRF-Token": csrf_token,
            "X-Correlation-ID": str(uuid4()),
        }
        try:
            async with self._client.stream(
                "POST",
                _SUBMISSION_URL,
                headers=headers,
                content=exact_payload,
            ) as response:
                body = bytearray()
                async for chunk in response.aiter_bytes():
                    if len(body) + len(chunk) > _MAX_RESPONSE_BYTES:
                        return SubmissionResponse("unknown", response.status_code, None)
                    body.extend(chunk)
                if response.status_code == 201:
                    parsed = _json_object(bytes(body))
                    return SubmissionResponse(
                        "success" if parsed is not None else "unknown",
                        response.status_code,
                        parsed,
                    )
                if response.status_code in (400, 401, 403, 409, 422):
                    parsed = _json_object(bytes(body))
                    return SubmissionResponse("rejected", response.status_code, parsed)
                return SubmissionResponse("unknown", response.status_code, None)
        except httpx.HTTPError:
            return SubmissionResponse("unknown", None, None)

    async def aclose(self) -> None:
        await self._client.aclose()


def _json_object(value: bytes) -> dict[str, object] | None:
    try:
        decoded = json.loads(value)
    except (UnicodeDecodeError, json.JSONDecodeError):
        return None
    return decoded if isinstance(decoded, dict) else None
