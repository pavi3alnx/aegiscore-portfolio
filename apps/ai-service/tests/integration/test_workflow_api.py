"""ASGI workflow, ownership, CSRF, idempotency, and reconciliation tests."""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from types import SimpleNamespace
from typing import Any, cast
from uuid import UUID, uuid4

import httpx
import psycopg
import pytest

from app.auth.express_client import SessionRejectedError
from app.auth.express_submission import SubmissionResponse
from app.db.identity import assert_ai_test_database
from app.main import create_app
from app.settings import Settings

pytestmark = pytest.mark.integration
_COOKIE = "__Host-aegiscore=eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiJ1In0.c2ln"
_CSRF = "c" * 43
_ORIGIN = "https://portfolio.example"


class FakeResolver:
    def __init__(self, user_id: UUID, roles: list[str] | None = None) -> None:
        self.user_id = user_id
        self.roles = roles or ["REQUESTER"]
        self.fail: str | None = None
        self.calls = 0

    async def resolve_session(
        self, *, cookie_header: str, origin: str, csrf_token: str
    ) -> Any:
        self.calls += 1
        if self.fail == "timeout":
            from app.auth.express_client import ResolverUnavailableError

            raise ResolverUnavailableError("synthetic failure")
        if cookie_header != _COOKIE or origin != _ORIGIN or csrf_token != _CSRF:
            raise SessionRejectedError("synthetic rejection")
        return SimpleNamespace(user_id=self.user_id, roles=self.roles)


class FakeSubmitter:
    def __init__(self, *responses: SubmissionResponse) -> None:
        self.responses = list(responses)
        self.calls: list[dict[str, object]] = []

    async def submit(self, **kwargs: object) -> SubmissionResponse:
        self.calls.append(kwargs)
        await asyncio.sleep(0.01)
        return self.responses.pop(0)


def _headers() -> dict[str, str]:
    return {
        "Cookie": _COOKIE,
        "Origin": _ORIGIN,
        "X-CSRF-Token": _CSRF,
    }


def _connection_factory(
    roles: Any,
) -> Callable[[], psycopg.Connection[Any]]:
    def connect() -> psycopg.Connection[Any]:
        # The identity SELECT is the first SQL operation on every API DB connection.
        connection = psycopg.connect(roles.runtime_url)
        try:
            assert_ai_test_database(connection)
            connection.commit()
        except Exception:
            connection.close()
            raise
        return connection

    return connect


def _app(
    roles: Any,
    user_id: UUID,
    *,
    resolver: FakeResolver | None = None,
    submitter: FakeSubmitter | None = None,
) -> tuple[Any, FakeResolver, FakeSubmitter]:
    actual_resolver = resolver or FakeResolver(user_id)
    actual_submitter = submitter or FakeSubmitter()
    app = create_app(
        Settings(provider="stub"),
        resolver=actual_resolver,
        connection_factory=_connection_factory(roles),
        submission_client=actual_submitter,
    )
    return app, actual_resolver, actual_submitter


async def _client(app: Any) -> httpx.AsyncClient:
    return httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://ai.test"
    )


async def _new_conversation(client: httpx.AsyncClient) -> tuple[str, dict[str, Any]]:
    response = await client.post(
        "/ai/v1/conversations",
        headers=_headers(),
        json={"clientRequestId": str(uuid4())},
    )
    assert response.status_code == 201, response.text
    return response.json()["conversationId"], response.json()


async def _ready_draft(
    client: httpx.AsyncClient, conversation_id: str
) -> dict[str, Any]:
    response = await client.post(
        f"/ai/v1/conversations/{conversation_id}/messages",
        headers=_headers(),
        json={
            "clientMessageId": str(uuid4()),
            "content": "EXPENSE category: software reason: annual renewal amount 45.00",
        },
    )
    assert response.status_code == 200, response.text
    assert response.json()["draft"]["status"] == "READY"
    return cast(dict[str, Any], response.json()["draft"])


@pytest.mark.asyncio
async def test_conversation_message_duplicate_and_owner_isolation(
    isolated_ai_test_roles: Any,
) -> None:
    owner_id = uuid4()
    app, resolver, _ = _app(isolated_ai_test_roles, owner_id)
    async with await _client(app) as client:
        conversation_id, _ = await _new_conversation(client)
        message_id = uuid4()
        message_body = {
            "clientMessageId": str(message_id),
            "content": "EXPENSE category: software reason: renewal amount 45.00",
        }
        first = await client.post(
            f"/ai/v1/conversations/{conversation_id}/messages",
            headers=_headers(),
            json=message_body,
        )
        replay = await client.post(
            f"/ai/v1/conversations/{conversation_id}/messages",
            headers=_headers(),
            json=message_body,
        )
        assert first.status_code == 200
        assert replay.status_code == 200
        assert replay.json()["replayed"] is True
        assert replay.json()["runId"] == first.json()["runId"]
        assert resolver.calls >= 3

        resolver.user_id = uuid4()
        denied = await client.get(
            f"/ai/v1/conversations/{conversation_id}", headers=_headers()
        )
        assert denied.status_code == 404


@pytest.mark.asyncio
async def test_csrf_and_resolver_failure_are_safe(
    isolated_ai_test_roles: Any,
) -> None:
    resolver = FakeResolver(uuid4())
    app, _, _ = _app(isolated_ai_test_roles, resolver.user_id, resolver=resolver)
    async with await _client(app) as client:
        missing = await client.post(
            "/ai/v1/conversations",
            headers={"Cookie": _COOKIE, "Origin": _ORIGIN},
            json={"clientRequestId": str(uuid4())},
        )
        assert missing.status_code == 401
        wrong_origin = await client.post(
            "/ai/v1/conversations",
            headers={**_headers(), "Origin": "https://attacker.example"},
            json={"clientRequestId": str(uuid4())},
        )
        assert wrong_origin.status_code == 401
        resolver.fail = "timeout"
        unavailable = await client.post(
            "/ai/v1/conversations",
            headers=_headers(),
            json={"clientRequestId": str(uuid4())},
        )
        assert unavailable.status_code == 503
        assert "synthetic failure" not in unavailable.text


@pytest.mark.asyncio
async def test_conflicts_require_direct_edit_and_create_ready_version(
    isolated_ai_test_roles: Any,
) -> None:
    app, _, _ = _app(isolated_ai_test_roles, uuid4())
    async with await _client(app) as client:
        conversation_id, _ = await _new_conversation(client)
        response = await client.post(
            f"/ai/v1/conversations/{conversation_id}/messages",
            headers=_headers(),
            json={
                "clientMessageId": str(uuid4()),
                "content": (
                    "EXPENSE category: software reason: renewal "
                    "amount 45.00 and amount 75.00"
                ),
            },
        )
        assert response.status_code == 200, response.text
        draft = response.json()["draft"]
        assert draft["status"] == "COLLECTING"
        assert draft["conflictingFields"] == ["amount"]
        assert len(draft["fields"]["amount"]["candidates"]) == 2
        edited = await client.patch(
            f"/ai/v1/conversations/{conversation_id}/draft",
            headers={**_headers(), "X-Client-Request-ID": str(uuid4())},
            json={
                "expectedVersion": draft["version"],
                "edits": {"amount": "60.00"},
            },
        )
        assert edited.status_code == 200, edited.text
        edited_draft = edited.json()["draft"]
        assert edited_draft["status"] == "READY"
        assert edited_draft["conflictingFields"] == []
        assert (
            edited_draft["fields"]["amount"]["conflict_resolution"]["provenance"]
            == "direct_user_edit"
        )


@pytest.mark.asyncio
async def test_confirmation_reuses_key_payload_and_recovers_unknown_outcome(
    isolated_ai_test_roles: Any,
) -> None:
    user_id = uuid4()
    submitter = FakeSubmitter(
        SubmissionResponse("unknown", None, None),
        SubmissionResponse(
            "success",
            201,
            {"request": {"id": str(uuid4()), "status": "PENDING_APPROVAL"}},
        ),
    )
    app, _, _ = _app(isolated_ai_test_roles, user_id, submitter=submitter)
    async with await _client(app) as client:
        conversation_id, _ = await _new_conversation(client)
        draft = await _ready_draft(client, conversation_id)
        first_id = str(uuid4())
        first = await client.post(
            f"/ai/v1/conversations/{conversation_id}/confirm",
            headers={**_headers(), "X-Client-Request-ID": first_id},
            json={"draftVersionId": draft["id"]},
        )
        assert first.status_code == 202
        assert first.json()["state"] == "submission_unknown"
        second = await client.post(
            f"/ai/v1/conversations/{conversation_id}/confirm",
            headers={**_headers(), "X-Client-Request-ID": str(uuid4())},
            json={"draftVersionId": draft["id"]},
        )
        assert second.status_code == 201
        assert second.json()["state"] == "submitted"
        assert len(submitter.calls) == 2
        assert (
            submitter.calls[0]["idempotency_key"]
            == submitter.calls[1]["idempotency_key"]
        )
        assert (
            submitter.calls[0]["exact_payload"] == submitter.calls[1]["exact_payload"]
        )
        assert "X-Client-Request-ID" not in submitter.calls[0]
        replay = await client.post(
            f"/ai/v1/conversations/{conversation_id}/confirm",
            headers={**_headers(), "X-Client-Request-ID": first_id},
            json={"draftVersionId": draft["id"]},
        )
        assert replay.status_code == 200
        assert replay.json()["state"] == "submission_unknown"


@pytest.mark.asyncio
async def test_role_removal_cannot_start_submission_but_existing_attempt_can_reconcile(
    isolated_ai_test_roles: Any,
) -> None:
    user_id = uuid4()
    resolver = FakeResolver(user_id)
    submitter = FakeSubmitter(
        SubmissionResponse("unknown", None, None),
        SubmissionResponse("rejected", 403, {"error": {"code": "FORBIDDEN"}}),
    )
    app, _, _ = _app(
        isolated_ai_test_roles, user_id, resolver=resolver, submitter=submitter
    )
    async with await _client(app) as client:
        conversation_id, _ = await _new_conversation(client)
        draft = await _ready_draft(client, conversation_id)
        first = await client.post(
            f"/ai/v1/conversations/{conversation_id}/confirm",
            headers={**_headers(), "X-Client-Request-ID": str(uuid4())},
            json={"draftVersionId": draft["id"]},
        )
        assert first.status_code == 202
        resolver.roles = []
        retry = await client.post(
            f"/ai/v1/conversations/{conversation_id}/confirm",
            headers={**_headers(), "X-Client-Request-ID": str(uuid4())},
            json={"draftVersionId": draft["id"]},
        )
        assert retry.status_code == 422
        assert retry.json()["state"] == "rejected"


@pytest.mark.asyncio
async def test_parallel_confirmations_reuse_one_attempt_and_exact_payload(
    isolated_ai_test_roles: Any,
) -> None:
    user_id = uuid4()
    request_id = str(uuid4())
    successful_body: dict[str, object] = {
        "request": {"id": request_id, "status": "PENDING_APPROVAL"}
    }
    submitter = FakeSubmitter(
        SubmissionResponse("success", 201, successful_body),
        SubmissionResponse("success", 201, successful_body),
    )
    app, _, _ = _app(isolated_ai_test_roles, user_id, submitter=submitter)
    async with await _client(app) as client:
        conversation_id, _ = await _new_conversation(client)
        draft = await _ready_draft(client, conversation_id)

        async def confirm() -> httpx.Response:
            return await client.post(
                f"/ai/v1/conversations/{conversation_id}/confirm",
                headers={**_headers(), "X-Client-Request-ID": str(uuid4())},
                json={"draftVersionId": draft["id"]},
            )

        responses = await asyncio.gather(confirm(), confirm())
        assert [response.status_code for response in responses] == [201, 201]
        assert all(response.json()["requestId"] == request_id for response in responses)
        assert len(submitter.calls) in (1, 2)
        assert len({call["idempotency_key"] for call in submitter.calls}) == 1
        assert len({call["exact_payload"] for call in submitter.calls}) == 1


@pytest.mark.asyncio
async def test_rejected_version_requires_new_replay_id_and_new_version_for_key(
    isolated_ai_test_roles: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr("app.main.token_urlsafe", lambda _: "_" + uuid4().hex)
    submitter = FakeSubmitter(
        SubmissionResponse("rejected", 403, {"error": {"code": "FORBIDDEN"}}),
        SubmissionResponse(
            "success",
            201,
            {"request": {"id": str(uuid4()), "status": "PENDING_APPROVAL"}},
        ),
    )
    app, _, _ = _app(isolated_ai_test_roles, uuid4(), submitter=submitter)
    async with await _client(app) as client:
        conversation_id, _ = await _new_conversation(client)
        draft = await _ready_draft(client, conversation_id)
        first_client_id = str(uuid4())
        rejected = await client.post(
            f"/ai/v1/conversations/{conversation_id}/confirm",
            headers={**_headers(), "X-Client-Request-ID": first_client_id},
            json={"draftVersionId": draft["id"]},
        )
        assert rejected.status_code == 422
        assert rejected.json()["state"] == "rejected"
        edited = await client.patch(
            f"/ai/v1/conversations/{conversation_id}/draft",
            headers={**_headers(), "X-Client-Request-ID": str(uuid4())},
            json={
                "expectedVersion": draft["version"],
                "edits": {"reason": "corrected renewal reason"},
            },
        )
        new_draft = edited.json()["draft"]
        reused = await client.post(
            f"/ai/v1/conversations/{conversation_id}/confirm",
            headers={**_headers(), "X-Client-Request-ID": first_client_id},
            json={"draftVersionId": new_draft["id"]},
        )
        assert reused.status_code == 409
        assert len(submitter.calls) == 1
        confirmed = await client.post(
            f"/ai/v1/conversations/{conversation_id}/confirm",
            headers={**_headers(), "X-Client-Request-ID": str(uuid4())},
            json={"draftVersionId": new_draft["id"]},
        )
        assert confirmed.status_code == 201
        assert len(submitter.calls) == 2
        assert (
            submitter.calls[0]["idempotency_key"]
            != submitter.calls[1]["idempotency_key"]
        )
        assert all(
            str(call["idempotency_key"]).startswith("aegis-")
            for call in submitter.calls
        )


@pytest.mark.asyncio
async def test_active_conversation_limit_and_unresolved_submission_cancellation(
    isolated_ai_test_roles: Any,
) -> None:
    user_id = uuid4()
    submitter = FakeSubmitter(SubmissionResponse("unknown", None, None))
    app = create_app(
        Settings(provider="stub", active_conversation_limit=1),
        resolver=FakeResolver(user_id),
        connection_factory=_connection_factory(isolated_ai_test_roles),
        submission_client=submitter,
    )
    async with await _client(app) as client:
        conversation_id, _ = await _new_conversation(client)
        limited = await client.post(
            "/ai/v1/conversations",
            headers=_headers(),
            json={"clientRequestId": str(uuid4())},
        )
        assert limited.status_code == 429
        draft = await _ready_draft(client, conversation_id)
        unknown = await client.post(
            f"/ai/v1/conversations/{conversation_id}/confirm",
            headers={**_headers(), "X-Client-Request-ID": str(uuid4())},
            json={"draftVersionId": draft["id"]},
        )
        assert unknown.status_code == 202
        current = await client.get(
            f"/ai/v1/conversations/{conversation_id}", headers=_headers()
        )
        cancel = await client.post(
            f"/ai/v1/conversations/{conversation_id}/cancel",
            headers={**_headers(), "X-Client-Request-ID": str(uuid4())},
            json={"expectedRowVersion": current.json()["conversation"]["rowVersion"]},
        )
        assert cancel.status_code == 409
        assert cancel.json()["error"]["code"] == "STATE_CONFLICT"


@pytest.mark.asyncio
async def test_expected_draft_version_fences_messages_and_parallel_edits(
    isolated_ai_test_roles: Any,
) -> None:
    app, _, _ = _app(isolated_ai_test_roles, uuid4())
    async with await _client(app) as client:
        conversation_id, created = await _new_conversation(client)
        initial_version = 1
        first_message = await client.post(
            f"/ai/v1/conversations/{conversation_id}/messages",
            headers=_headers(),
            json={
                "clientMessageId": str(uuid4()),
                "expectedDraftVersion": initial_version,
                "content": "EXPENSE category: software reason: renewal amount 45.00",
            },
        )
        assert first_message.status_code == 200
        stale_message = await client.post(
            f"/ai/v1/conversations/{conversation_id}/messages",
            headers=_headers(),
            json={
                "clientMessageId": str(uuid4()),
                "expectedDraftVersion": initial_version,
                "content": "reason: old draft update",
            },
        )
        assert stale_message.status_code == 409
        current = first_message.json()["draft"]
        edit_requests = [
            client.patch(
                f"/ai/v1/conversations/{conversation_id}/draft",
                headers={**_headers(), "X-Client-Request-ID": str(uuid4())},
                json={
                    "expectedVersion": current["version"],
                    "edits": {"reason": reason},
                },
            )
            for reason in ("first direct edit", "second direct edit")
        ]
        edit_results = await asyncio.gather(*edit_requests)
        assert sorted(response.status_code for response in edit_results) == [200, 409]
        final = await client.get(
            f"/ai/v1/conversations/{conversation_id}", headers=_headers()
        )
        assert final.status_code == 200
        assert final.json()["draft"]["version"] == current["version"] + 1
        assert created["draftVersionId"] != current["id"]


@pytest.mark.asyncio
async def test_client_replay_id_conflict_and_run_ownership(
    isolated_ai_test_roles: Any,
) -> None:
    user_id = uuid4()
    app, resolver, _ = _app(isolated_ai_test_roles, user_id)
    async with await _client(app) as client:
        conversation_id, _ = await _new_conversation(client)
        draft = await _ready_draft(client, conversation_id)
        request_id = str(uuid4())
        edit = {
            "expectedVersion": draft["version"],
            "edits": {"reason": "renewal and support"},
        }
        first = await client.patch(
            f"/ai/v1/conversations/{conversation_id}/draft",
            headers={**_headers(), "X-Client-Request-ID": request_id},
            json=edit,
        )
        replay = await client.patch(
            f"/ai/v1/conversations/{conversation_id}/draft",
            headers={**_headers(), "X-Client-Request-ID": request_id},
            json=edit,
        )
        assert first.status_code == 200
        assert replay.status_code == 200
        assert replay.json() == first.json()
        changed = await client.patch(
            f"/ai/v1/conversations/{conversation_id}/draft",
            headers={**_headers(), "X-Client-Request-ID": request_id},
            json={"expectedVersion": draft["version"], "edits": {"reason": "other"}},
        )
        assert changed.status_code == 409
        run_id = (
            await client.post(
                f"/ai/v1/conversations/{conversation_id}/messages",
                headers=_headers(),
                json={"clientMessageId": str(uuid4()), "content": "additional facts"},
            )
        ).json()["runId"]
        resolver.user_id = uuid4()
        hidden = await client.get(
            f"/ai/v1/conversations/{conversation_id}/runs/{run_id}", headers=_headers()
        )
        assert hidden.status_code == 404
