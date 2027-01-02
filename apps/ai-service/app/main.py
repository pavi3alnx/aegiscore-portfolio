"""Authenticated conversational API with Express-owned business submission."""

# FastAPI dependencies and headers intentionally use parameter default factories.
# ruff: noqa: B008

from __future__ import annotations

import asyncio
import hashlib
import json
import re
from collections.abc import AsyncIterator, Callable, Iterator, Mapping
from contextlib import asynccontextmanager
from pathlib import Path
from random import uniform
from secrets import token_urlsafe
from typing import Any, Literal, cast
from uuid import UUID

import psycopg
from fastapi import Depends, FastAPI, Header, Request, Response
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from psycopg import Connection
from pydantic import BaseModel

from app.auth.express_client import (
    ExpressResolverConfig,
    ExpressSessionResolver,
    ResolverClientError,
    ResolverConfigurationError,
    ResolverUnavailableError,
    SessionRejectedError,
)
from app.auth.express_submission import ExpressRequestSubmitter
from app.conversations.api_models import (
    CancelRequest,
    ConfirmRequest,
    CreateConversationRequest,
    DraftEditRequest,
    MessageRequest,
)
from app.conversations.extraction import StubExtractor
from app.conversations.models import (
    DraftFields,
    DraftStatus,
    ExpressSubmission,
    ExtractionRequest,
    FieldName,
    MessageRole,
    RequestType,
    SourceMessage,
)
from app.conversations.responses import message_view, snapshot_view
from app.conversations.validation import (
    DraftValidationError,
    resolve_field,
    to_express_submission,
    validate_amount,
    validate_text,
)
from app.db.conversation_repository import (
    ActiveConversationLimit,
    ConversationRepository,
    InvalidTransition,
    NotOwned,
    ReplayConflict,
)
from app.db.identity import database_url_from_environment
from app.errors import ProviderFailure, ProviderFailureCode
from app.policies.admin_api import (
    PolicyAdminFailure,
    build_policy_router,
    policy_failure_handler,
)
from app.policies.explanations import (
    ExplanationFailure,
    build_explanation_router,
)
from app.policies.ingestion import PolicyIngestionService
from app.policies.spool import ParserSpool
from app.risk.api import RiskApiFailure, build_risk_router
from app.settings import Settings, load_settings

_CSRF_PATTERN = re.compile(r"^[A-Za-z0-9_-]{32,256}$")
_JWT_PATTERN = re.compile(r"^[A-Za-z0-9_-]+(?:\.[A-Za-z0-9_-]+){2}$")


class HealthResponse(BaseModel):
    status: str


class ReadinessResponse(BaseModel):
    status: str
    provider: str


class ApiFailure(Exception):
    def __init__(self, status: int, code: str, message: str) -> None:
        super().__init__(code)
        self.status = status
        self.code = code
        self.message = message


def _connection_factory_from_environment() -> Callable[[], Connection[Any]]:
    try:
        url = database_url_from_environment("AI_DATABASE_URL")
    except RuntimeError as error:
        raise ApiFailure(
            503, "AI_DATABASE_UNAVAILABLE", "AI storage is unavailable"
        ) from error
    return lambda: psycopg.connect(url)


def _session_cookie(cookie_header: str) -> str:
    matches = [
        item.strip()[len("__Host-aegiscore=") :]
        for item in cookie_header.split(";")
        if item.strip().startswith("__Host-aegiscore=")
    ]
    if len(matches) != 1 or not _JWT_PATTERN.fullmatch(matches[0]):
        raise ApiFailure(401, "UNAUTHENTICATED", "Session is not valid")
    return f"__Host-aegiscore={matches[0]}"


def _request_fingerprint(*parts: str) -> bytes:
    digest = hashlib.sha256()
    for part in parts:
        encoded = part.encode("utf-8")
        digest.update(len(encoded).to_bytes(4, "big"))
        digest.update(encoded)
    return digest.digest()


def _require_requester(session: Any) -> None:
    if "REQUESTER" not in session.roles:
        raise ApiFailure(403, "FORBIDDEN", "Requester access is required")


def _public_response(response: Mapping[str, object] | None) -> dict[str, object]:
    if response is None:
        return {"state": "submission_unknown"}
    state = response.get("state")
    if state == "submitted":
        return {
            "state": "submitted",
            "requestId": response.get("requestId"),
            "requestStatus": response.get("requestStatus"),
        }
    if state == "rejected":
        return {"state": "rejected", "httpStatus": response.get("httpStatus")}
    return {"state": "submission_unknown"}


def create_app(
    settings: Settings,
    *,
    resolver: Any | None = None,
    connection_factory: Callable[[], Connection[Any]] | None = None,
    submission_client: Any | None = None,
    extractor: StubExtractor | None = None,
    policy_processor: Any | None = None,
) -> FastAPI:
    """Create an app; runtime clients are lazy and replaceable in isolated tests."""

    @asynccontextmanager
    async def lifespan(application: FastAPI) -> AsyncIterator[None]:
        yield
        for client_name in ("resolver", "submission_client"):
            client = getattr(application.state, client_name, None)
            if client is not None and hasattr(client, "aclose"):
                await client.aclose()

    app = FastAPI(
        title="AegisCore AI Service",
        docs_url=None,
        redoc_url=None,
        openapi_url=None,
        lifespan=lifespan,
    )
    app.state.settings = settings
    app.state.resolver = resolver
    app.state.connection_factory = connection_factory
    app.state.submission_client = submission_client
    app.state.extractor = extractor or StubExtractor()
    app.state.policy_processor = policy_processor

    @app.middleware("http")
    async def no_store(request: Request, call_next: Callable[..., Any]) -> Response:
        response = await call_next(request)
        response.headers["Cache-Control"] = "no-store"
        response.headers["Pragma"] = "no-cache"
        return cast(Response, response)

    @app.exception_handler(ApiFailure)
    async def api_failure_handler(_request: Request, error: ApiFailure) -> JSONResponse:
        return JSONResponse(
            status_code=error.status,
            content={"error": {"code": error.code, "message": error.message}},
            headers={"Cache-Control": "no-store"},
        )

    @app.exception_handler(RequestValidationError)
    async def validation_failure_handler(
        _request: Request, _error: RequestValidationError
    ) -> JSONResponse:
        return JSONResponse(
            status_code=422,
            content={
                "error": {
                    "code": "INVALID_INPUT",
                    "message": "The request did not match the expected format.",
                }
            },
            headers={"Cache-Control": "no-store"},
        )

    @app.exception_handler(Exception)
    async def sanitized_exception_handler(
        _request: Request, _error: Exception
    ) -> JSONResponse:
        return JSONResponse(
            status_code=500,
            content={
                "error": {
                    "code": "INTERNAL_ERROR",
                    "message": "The service could not complete the operation.",
                }
            },
            headers={"Cache-Control": "no-store"},
        )

    def get_repo(request: Request) -> Iterator[ConversationRepository]:
        factory = request.app.state.connection_factory
        if factory is None:
            factory = _connection_factory_from_environment()
        connection = factory()
        # Keep repository transaction scopes top-level so the submission attempt
        # commits before any network call to Express begins.
        connection.autocommit = True
        try:
            yield ConversationRepository(connection)
        finally:
            connection.close()

    def get_connection(request: Request) -> Iterator[Connection[Any]]:
        factory = request.app.state.connection_factory
        if factory is None:
            factory = _connection_factory_from_environment()
        connection = factory()
        connection.autocommit = True
        try:
            yield connection
        finally:
            connection.close()

    def get_policy_processor() -> PolicyIngestionService:
        processor = app.state.policy_processor
        if processor is not None:
            return cast(PolicyIngestionService, processor)
        factory = app.state.connection_factory
        if factory is None:
            factory = _connection_factory_from_environment()
        processor = PolicyIngestionService(
            factory,
            ParserSpool(
                Path("/var/spool/aegiscore/parser-input"),
                Path("/var/spool/aegiscore/parser-output"),
            ),
            parse_lease_seconds=settings.policy_parser_lease_seconds,
            wait_seconds=settings.policy_parser_wait_seconds,
        )
        app.state.policy_processor = processor
        return processor

    def get_resolver(request: Request) -> Any:
        client = request.app.state.resolver
        if client is not None:
            return client
        try:
            client = ExpressSessionResolver(ExpressResolverConfig.from_environment())
        except ResolverConfigurationError:
            raise ApiFailure(
                503,
                "SESSION_RESOLVER_UNAVAILABLE",
                "Session verification is unavailable",
            ) from None
        request.app.state.resolver = client
        return client

    async def resolve_session(request: Request) -> Any:
        cookie = request.headers.get("cookie", "")
        origin = request.headers.get("origin", "")
        csrf = request.headers.get("x-csrf-token", "")
        if not cookie or not origin or not _CSRF_PATTERN.fullmatch(csrf):
            raise ApiFailure(401, "UNAUTHENTICATED", "Session is not valid")
        resolver_client = get_resolver(request)
        try:
            return await resolver_client.resolve_session(
                cookie_header=cookie,
                origin=origin,
                csrf_token=csrf,
            )
        except SessionRejectedError:
            raise ApiFailure(401, "UNAUTHENTICATED", "Session is not valid") from None
        except ResolverUnavailableError:
            raise ApiFailure(
                503,
                "SESSION_RESOLVER_UNAVAILABLE",
                "Session verification is unavailable",
            ) from None
        except ResolverClientError:
            raise ApiFailure(
                503,
                "SESSION_RESOLVER_UNAVAILABLE",
                "Session verification is unavailable",
            ) from None

    @app.exception_handler(PolicyAdminFailure)
    async def policy_admin_failure_handler(
        request: Request, error: PolicyAdminFailure
    ) -> JSONResponse:
        return await policy_failure_handler(request, error)

    @app.exception_handler(ExplanationFailure)
    async def explanation_failure_handler(
        _request: Request, error: ExplanationFailure
    ) -> JSONResponse:
        return JSONResponse(
            status_code=error.status,
            content={"error": {"code": error.code, "message": error.message}},
            headers={"Cache-Control": "no-store"},
        )

    @app.exception_handler(RiskApiFailure)
    async def risk_api_failure_handler(
        _request: Request, error: RiskApiFailure
    ) -> JSONResponse:
        return JSONResponse(
            status_code=error.status,
            content={"error": {"code": error.code, "message": error.message}},
            headers={"Cache-Control": "no-store"},
        )

    app.include_router(
        build_policy_router(
            settings=settings,
            resolve_session=resolve_session,
            get_connection=get_connection,
            get_processor=get_policy_processor,
        )
    )
    app.include_router(
        build_explanation_router(
            settings=settings,
            get_resolver=get_resolver,
            get_connection=get_connection,
        )
    )
    app.include_router(
        build_risk_router(
            settings=settings,
            get_resolver=get_resolver,
            get_connection=get_connection,
        )
    )

    def translate_repository_error(error: Exception) -> ApiFailure:
        if isinstance(error, NotOwned):
            return ApiFailure(404, "NOT_FOUND", "Conversation was not found")
        if isinstance(error, ActiveConversationLimit):
            return ApiFailure(
                429, "LIMIT_REACHED", "The conversation limit was reached"
            )
        if isinstance(error, ReplayConflict):
            return ApiFailure(
                409,
                "IDEMPOTENCY_CONFLICT",
                "Request ID was reused with different input",
            )
        if isinstance(error, InvalidTransition):
            return ApiFailure(
                409, "STATE_CONFLICT", "The conversation changed; reload and try again"
            )
        return ApiFailure(
            500, "INTERNAL_ERROR", "The service could not complete the operation"
        )

    @app.get("/healthz", response_model=HealthResponse)
    async def health(response: Response) -> HealthResponse:
        response.headers["Cache-Control"] = "no-store"
        return HealthResponse(status="ok")

    @app.get("/readyz", response_model=ReadinessResponse)
    async def readiness(response: Response) -> ReadinessResponse:
        response.headers["Cache-Control"] = "no-store"
        return ReadinessResponse(status="ready", provider=settings.provider)

    @app.post("/ai/v1/conversations", status_code=201)
    async def create_conversation(
        body: CreateConversationRequest,
        session: Any = Depends(resolve_session),
        repo: ConversationRepository = Depends(get_repo),
    ) -> JSONResponse:
        _require_requester(session)
        try:
            snapshot, initial_draft_id, replayed = repo.create_or_get_conversation(
                session.user_id,
                body.client_request_id,
                idle_ttl_seconds=settings.conversation_idle_ttl_seconds,
                absolute_ttl_seconds=settings.conversation_absolute_ttl_seconds,
                active_limit=settings.active_conversation_limit,
            )
        except (
            NotOwned,
            InvalidTransition,
            ReplayConflict,
            ActiveConversationLimit,
        ) as error:
            raise translate_repository_error(error) from None
        return JSONResponse(
            status_code=200 if replayed else 201,
            content={
                "conversationId": str(snapshot.conversation.id),
                "draftVersionId": str(initial_draft_id),
                "replayed": replayed,
            },
        )

    @app.get("/ai/v1/conversations/{conversation_id}")
    async def get_conversation(
        conversation_id: UUID,
        session: Any = Depends(resolve_session),
        repo: ConversationRepository = Depends(get_repo),
    ) -> dict[str, object]:
        _require_requester(session)
        try:
            return snapshot_view(
                repo.get_owned_snapshot(session.user_id, conversation_id)
            )
        except NotOwned:
            raise translate_repository_error(NotOwned()) from None

    @app.get("/ai/v1/conversations/{conversation_id}/draft")
    async def get_draft(
        conversation_id: UUID,
        session: Any = Depends(resolve_session),
        repo: ConversationRepository = Depends(get_repo),
    ) -> dict[str, object]:
        _require_requester(session)
        try:
            snapshot = repo.get_owned_snapshot(session.user_id, conversation_id)
            return snapshot_view(snapshot)["draft"]  # type: ignore[return-value]
        except NotOwned:
            raise translate_repository_error(NotOwned()) from None

    @app.post("/ai/v1/conversations/{conversation_id}/messages")
    async def add_message(
        conversation_id: UUID,
        body: MessageRequest,
        session: Any = Depends(resolve_session),
        repo: ConversationRepository = Depends(get_repo),
    ) -> JSONResponse:
        _require_requester(session)
        try:
            snapshot = repo.get_owned_snapshot(session.user_id, conversation_id)
            if (
                body.expected_draft_version is not None
                and body.expected_draft_version != snapshot.current_draft.version
            ):
                raise ApiFailure(
                    409, "STALE_DRAFT", "Reload the latest draft before continuing"
                )
            user_message = repo.append_message(
                session.user_id,
                conversation_id,
                client_message_id=body.client_message_id,
                role=MessageRole.USER,
                content=body.content,
                idle_ttl_seconds=settings.conversation_idle_ttl_seconds,
                max_messages=settings.max_messages_per_conversation,
                max_user_turns=settings.max_conversation_turns,
                user_hourly_limit=settings.max_user_messages_per_hour,
                expected_draft_version=body.expected_draft_version,
            )
            run = repo.create_or_get_run(session.user_id, user_message.id)
            if run.status == "SUCCEEDED":
                messages = repo.get_run_messages(session.user_id, run.id)
                current = repo.get_owned_snapshot(session.user_id, conversation_id)
                assistant = next(
                    (item for item in messages if item.role is MessageRole.ASSISTANT),
                    None,
                )
                return JSONResponse(
                    status_code=200,
                    content={
                        "runId": str(run.id),
                        "status": "completed",
                        "replayed": True,
                        "message": message_view(assistant)
                        if assistant is not None
                        else None,
                        "draft": snapshot_view(current)["draft"],
                    },
                )
            fence = repo.claim_run(
                session.user_id,
                run.id,
                settings.run_lease_seconds,
                settings.max_concurrent_runs_per_user,
            )
            if fence is None:
                return JSONResponse(
                    status_code=202,
                    content={"runId": str(run.id), "status": run.status.lower()},
                )
            messages = repo.get_owned_snapshot(
                session.user_id, conversation_id
            ).messages
            sources = tuple(
                SourceMessage(message_id=item.id, role=item.role, text=item.content)
                for item in messages[-12:]
            )
            current_fields = DraftFields.model_validate_json(
                json.dumps(snapshot.current_draft.fields, ensure_ascii=False)
            )
            try:
                extraction_request = ExtractionRequest(
                    run_id=run.id,
                    messages=sources,
                    current_fields=current_fields,
                )
                result = None
                for attempt_index in range(settings.max_extraction_attempts):
                    try:
                        result = app.state.extractor.extract(extraction_request)
                        break
                    except ProviderFailure:
                        if attempt_index + 1 >= settings.max_extraction_attempts:
                            raise
                        delay = min(0.05 * (2**attempt_index), 0.25)
                        await asyncio.sleep(delay + uniform(0, delay / 2))
                if result is None:
                    raise ProviderFailure(ProviderFailureCode.STUB_FAILURE)
                ready = not result.missing_fields and not result.conflicting_fields
                if ready:
                    to_express_submission(result.fields)
                assistant_text = (
                    result.clarification_question
                    if result.clarification_question is not None
                    else (
                        "The request details are ready for your review. "
                        "Nothing has been submitted."
                    )
                )
                draft, assistant = repo.complete_extraction(
                    session.user_id,
                    run.id,
                    fence,
                    result.fields,
                    assistant_text,
                    ready=ready,
                )
            except (ProviderFailure, DraftValidationError, ValueError):
                repo.complete_run(
                    session.user_id,
                    run.id,
                    fence,
                    "FAILED",
                    safe_failure_code="EXTRACTION_FAILED",
                )
                raise ApiFailure(
                    503,
                    "EXTRACTION_UNAVAILABLE",
                    "The draft could not be updated. Try again or use the manual form.",
                ) from None
        except (
            NotOwned,
            InvalidTransition,
            ReplayConflict,
            ActiveConversationLimit,
        ) as error:
            raise translate_repository_error(error) from None
        current_snapshot = repo.get_owned_snapshot(session.user_id, conversation_id)
        return JSONResponse(
            status_code=200,
            content={
                "runId": str(run.id),
                "status": "completed",
                "replayed": user_message.replayed,
                "message": message_view(assistant),
                "draft": snapshot_view(current_snapshot)["draft"],
            },
        )

    @app.patch("/ai/v1/conversations/{conversation_id}/draft")
    async def edit_draft(
        conversation_id: UUID,
        body: DraftEditRequest,
        x_client_request_id: UUID = Header(alias="X-Client-Request-ID"),
        session: Any = Depends(resolve_session),
        repo: ConversationRepository = Depends(get_repo),
    ) -> JSONResponse:
        _require_requester(session)
        operation = f"draft-edit:{conversation_id}"
        fingerprint = _request_fingerprint(
            str(body.expected_version), body.model_dump_json()
        )
        try:
            replay, acquired = repo.begin_client_replay(
                session.user_id, operation, x_client_request_id, fingerprint
            )
            if replay.status == "COMPLETED":
                return JSONResponse(
                    status_code=200, content=dict(replay.response or {})
                )
            if not acquired:
                return JSONResponse(status_code=202, content={"status": "in_progress"})
            snapshot = repo.get_owned_snapshot(session.user_id, conversation_id)
            if snapshot.current_draft.version != body.expected_version:
                raise ApiFailure(
                    409, "STALE_DRAFT", "Reload the latest draft before editing"
                )
            fields = DraftFields.model_validate_json(
                json.dumps(snapshot.current_draft.fields, ensure_ascii=False)
            )
            direct_id = x_client_request_id
            updates: dict[str, object] = {}
            for name, raw_value in body.edits.items():
                if raw_value is None:
                    raise ApiFailure(
                        422, "INVALID_FIELD", "Draft edits must contain a value"
                    )
                if name is FieldName.TYPE:
                    try:
                        value: object = RequestType(raw_value)
                    except ValueError:
                        raise ApiFailure(
                            422, "INVALID_FIELD", "Request type is invalid"
                        ) from None
                elif name is FieldName.AMOUNT:
                    try:
                        value = validate_amount(str(raw_value))
                    except DraftValidationError:
                        raise ApiFailure(
                            422, "INVALID_FIELD", "Amount is invalid"
                        ) from None
                else:
                    maximum = 100 if name is FieldName.CATEGORY else 2000
                    try:
                        value = validate_text(str(raw_value), name, maximum)
                    except DraftValidationError:
                        raise ApiFailure(
                            422, "INVALID_FIELD", "Draft field is invalid"
                        ) from None
                slot = getattr(fields, name.value)
                updates[name.value] = resolve_field(slot, value, direct_id)
            updated = fields.model_copy(update=updates)
            draft = repo.create_draft_version(
                session.user_id,
                conversation_id,
                updated,
                created_by="user",
                idle_ttl_seconds=settings.conversation_idle_ttl_seconds,
                expected_parent_version=body.expected_version,
            )
            try:
                to_express_submission(updated)
            except DraftValidationError:
                pass
            else:
                repo.transition_draft(
                    session.user_id,
                    draft.id,
                    DraftStatus.COLLECTING,
                    DraftStatus.READY,
                )
            current = repo.get_owned_snapshot(session.user_id, conversation_id)
            response_body = snapshot_view(current)["draft"]
            repo.finish_client_replay(
                session.user_id,
                operation,
                x_client_request_id,
                fingerprint,
                {"draft": response_body},
            )
            return JSONResponse(status_code=200, content={"draft": response_body})
        except ApiFailure:
            raise
        except (
            NotOwned,
            InvalidTransition,
            ReplayConflict,
            ActiveConversationLimit,
        ) as error:
            raise translate_repository_error(error) from None

    @app.post("/ai/v1/conversations/{conversation_id}/confirm")
    async def confirm_submission(
        request: Request,
        conversation_id: UUID,
        body: ConfirmRequest,
        x_client_request_id: UUID = Header(alias="X-Client-Request-ID"),
        session: Any = Depends(resolve_session),
        repo: ConversationRepository = Depends(get_repo),
    ) -> JSONResponse:
        try:
            snapshot = repo.get_owned_snapshot(session.user_id, conversation_id)
            draft = repo.get_owned_draft(
                session.user_id, conversation_id, body.draft_version_id
            )
            if draft.id != snapshot.current_draft.id:
                raise ApiFailure(
                    409, "STALE_DRAFT", "Only the current draft can be confirmed"
                )
            existing = repo.get_submission_attempt(session.user_id, draft.id)
            submission: ExpressSubmission | None = None
            if existing is None:
                _require_requester(session)
                fields = DraftFields.model_validate_json(
                    json.dumps(draft.fields, ensure_ascii=False)
                )
                try:
                    submission = to_express_submission(fields)
                except DraftValidationError:
                    raise ApiFailure(
                        409,
                        "DRAFT_NOT_READY",
                        "Complete and review the draft before confirming",
                    ) from None
            origin = request.headers.get("origin", "")
            csrf = request.headers.get("x-csrf-token", "")
            cookie = _session_cookie(request.headers.get("cookie", ""))
            replay_operation = f"confirm:{conversation_id}"
            fingerprint = _request_fingerprint(str(body.draft_version_id))
            replay, acquired = repo.begin_client_replay(
                session.user_id, replay_operation, x_client_request_id, fingerprint
            )
            if replay.status == "COMPLETED":
                return JSONResponse(
                    status_code=200, content=dict(replay.response or {})
                )
            if not acquired:
                return JSONResponse(status_code=202, content={"state": "in_progress"})
            if existing is None:
                if submission is None:
                    raise ApiFailure(
                        409, "DRAFT_NOT_READY", "The draft is not ready to submit"
                    )
                attempt = repo.create_or_get_submission_attempt(
                    session.user_id,
                    draft.id,
                    submission,
                    key_factory=lambda: f"aegis-{token_urlsafe(32)}",
                )
            else:
                attempt = existing
            if attempt.status == "SUBMITTED" or attempt.status == "REJECTED":
                final = _public_response(
                    repo.get_submission_response(session.user_id, draft.id)
                )
                if final["state"] == "submitted":
                    status_code = 201
                elif final["state"] == "rejected":
                    status_code = 422
                else:
                    status_code = 202
            else:
                client = request.app.state.submission_client
                if client is None:
                    client = ExpressRequestSubmitter()
                    request.app.state.submission_client = client
                transport = await client.submit(
                    cookie=cookie,
                    origin=origin,
                    csrf_token=csrf,
                    idempotency_key=attempt.express_idempotency_key,
                    exact_payload=attempt.exact_payload,
                )
                if transport.kind == "success" and transport.body is not None:
                    request_record = transport.body.get("request")
                    if isinstance(request_record, dict) and isinstance(
                        request_record.get("id"), str
                    ):
                        stored: dict[str, object] = {
                            "state": "submitted",
                            "requestId": request_record["id"],
                            "requestStatus": request_record.get("status"),
                        }
                        target: Literal[
                            "SUBMISSION_UNKNOWN", "SUBMITTED", "REJECTED"
                        ] = "SUBMITTED"
                        status_code = 201
                    else:
                        stored = {"state": "submission_unknown"}
                        target = "SUBMISSION_UNKNOWN"
                        status_code = 202
                elif transport.kind == "rejected":
                    stored = {"state": "rejected", "httpStatus": transport.status_code}
                    target = "REJECTED"
                    status_code = 422
                else:
                    stored = {"state": "submission_unknown"}
                    target = "SUBMISSION_UNKNOWN"
                    status_code = 202
                repo.finish_submission_attempt(
                    session.user_id, draft.id, target, response=stored
                )
                final = _public_response(stored)
            repo.finish_client_replay(
                session.user_id,
                replay_operation,
                x_client_request_id,
                fingerprint,
                final,
            )
            return JSONResponse(status_code=status_code, content=final)
        except ApiFailure:
            raise
        except (
            NotOwned,
            InvalidTransition,
            ReplayConflict,
            ActiveConversationLimit,
        ) as error:
            raise translate_repository_error(error) from None

    @app.post("/ai/v1/conversations/{conversation_id}/cancel")
    async def cancel_conversation(
        conversation_id: UUID,
        body: CancelRequest,
        x_client_request_id: UUID = Header(alias="X-Client-Request-ID"),
        session: Any = Depends(resolve_session),
        repo: ConversationRepository = Depends(get_repo),
    ) -> JSONResponse:
        _require_requester(session)
        operation = f"cancel:{conversation_id}"
        fingerprint = _request_fingerprint(str(body.expected_row_version))
        try:
            replay, acquired = repo.begin_client_replay(
                session.user_id, operation, x_client_request_id, fingerprint
            )
            if replay.status == "COMPLETED":
                return JSONResponse(
                    status_code=200, content=dict(replay.response or {})
                )
            if not acquired:
                return JSONResponse(status_code=202, content={"status": "in_progress"})
            current = repo.get_owned_conversation(session.user_id, conversation_id)
            if current.row_version != body.expected_row_version:
                raise ApiFailure(
                    409,
                    "STALE_CONVERSATION",
                    "Reload the conversation before cancelling",
                )
            changed = repo.cancel_conversation(
                session.user_id, conversation_id, body.expected_row_version
            )
            if not changed:
                raise ApiFailure(
                    409, "STATE_CONFLICT", "This conversation cannot be cancelled"
                )
            result = {"conversationId": str(conversation_id), "status": "CANCELLED"}
            repo.finish_client_replay(
                session.user_id, operation, x_client_request_id, fingerprint, result
            )
            return JSONResponse(status_code=200, content=result)
        except ApiFailure:
            raise
        except (
            NotOwned,
            InvalidTransition,
            ReplayConflict,
            ActiveConversationLimit,
        ) as error:
            raise translate_repository_error(error) from None

    @app.get("/ai/v1/conversations/{conversation_id}/runs/{run_id}")
    async def get_run(
        conversation_id: UUID,
        run_id: UUID,
        session: Any = Depends(resolve_session),
        repo: ConversationRepository = Depends(get_repo),
    ) -> dict[str, object]:
        _require_requester(session)
        try:
            run = repo.get_owned_run(session.user_id, run_id)
            if run.conversation_id != conversation_id:
                raise NotOwned("run not found")
            return {
                "runId": str(run.id),
                "status": run.status.lower(),
                "messages": [
                    message_view(message)
                    for message in repo.get_run_messages(session.user_id, run_id)
                ],
            }
        except NotOwned:
            raise translate_repository_error(NotOwned()) from None

    return app


app = create_app(load_settings())
