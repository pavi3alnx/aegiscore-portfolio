"""Fixed Express submission path and header-forwarding contract tests."""

from __future__ import annotations

import httpx
import pytest

from app.auth.express_submission import ExpressRequestSubmitter


@pytest.mark.asyncio
async def test_submission_uses_fixed_path_exact_payload_and_allowlisted_headers() -> (
    None
):
    seen: dict[str, object] = {}

    async def handler(request: httpx.Request) -> httpx.Response:
        seen["url"] = str(request.url)
        seen["headers"] = dict(request.headers)
        seen["body"] = await request.aread()
        return httpx.Response(
            201,
            json={"request": {"id": "synthetic-id", "status": "PENDING_APPROVAL"}},
            headers={"Content-Type": "application/json"},
        )

    submitter = ExpressRequestSubmitter(transport=httpx.MockTransport(handler))
    exact_payload = (
        b'{"type":"EXPENSE","category":"software","reason":"renewal","amount":"45.00"}'
    )
    result = await submitter.submit(
        cookie="__Host-aegiscore=synthetic.jwt.value; unrelated=discarded",
        origin="https://portfolio.example",
        csrf_token="c" * 43,
        idempotency_key="server-generated-key-value",
        exact_payload=exact_payload,
    )
    await submitter.aclose()

    assert seen["url"] == "http://aegiscore-api-internal:3000/api/v1/requests"
    headers = seen["headers"]
    assert isinstance(headers, dict)
    assert headers["cookie"] == "__Host-aegiscore=synthetic.jwt.value"
    assert headers["idempotency-key"] == "server-generated-key-value"
    assert headers["origin"] == "https://portfolio.example"
    assert headers["x-csrf-token"] == "c" * 43
    assert "authorization" not in headers
    assert "x-aegis-service-credential" not in headers
    assert "x-client-request-id" not in headers
    assert seen["body"] == exact_payload
    assert result.kind == "success"


@pytest.mark.asyncio
async def test_submission_timeout_and_ambiguous_status_are_unknown() -> None:
    async def timeout_handler(_request: httpx.Request) -> httpx.Response:
        raise httpx.ReadTimeout("synthetic timeout")

    submitter = ExpressRequestSubmitter(transport=httpx.MockTransport(timeout_handler))
    result = await submitter.submit(
        cookie="__Host-aegiscore=synthetic.jwt.value",
        origin="https://portfolio.example",
        csrf_token="c" * 43,
        idempotency_key="server-generated-key-value",
        exact_payload=b"{}",
    )
    await submitter.aclose()

    assert result.kind == "unknown"
    assert result.status_code is None
    assert result.body is None


@pytest.mark.asyncio
async def test_submission_rejects_unbounded_or_malformed_success_response() -> None:
    async def invalid_handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(201, content=b"not-json")

    submitter = ExpressRequestSubmitter(transport=httpx.MockTransport(invalid_handler))
    result = await submitter.submit(
        cookie="__Host-aegiscore=synthetic.jwt.value",
        origin="https://portfolio.example",
        csrf_token="c" * 43,
        idempotency_key="server-generated-key-value",
        exact_payload=b"{}",
    )
    await submitter.aclose()

    assert result.kind == "unknown"
    assert result.body is None
