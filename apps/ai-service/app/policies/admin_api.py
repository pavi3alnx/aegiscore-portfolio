"""Fixed-path, Express-authorized policy administration API."""

# FastAPI dependency and header defaults are evaluated as route metadata.
# ruff: noqa: B008

from __future__ import annotations

from collections.abc import Callable, Iterator
from typing import Any, cast
from urllib.parse import unquote
from uuid import UUID

from fastapi import APIRouter, BackgroundTasks, Depends, Header, Query, Request
from fastapi.responses import JSONResponse
from psycopg import Connection

from app.policies.admin_repository import (
    PolicyAdminRepository,
    PolicyNotFound,
    PolicyRateLimited,
    PolicyReplayConflict,
    PolicyStateConflict,
)
from app.policies.api_models import (
    AssignCategoriesRequest,
    PublishPolicyRequest,
    ResolvePolicyConflictRequest,
    ReviewPolicyRequest,
    StartProcessingRequest,
    WithdrawPolicyRequest,
    validate_utc_interval,
)
from app.policies.parser import MediaType
from app.settings import Settings

_MEDIA_TYPES = {
    "application/pdf",
    "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
    "text/plain",
}
_FILENAME_HEADER_LIMIT = 1024


class PolicyAdminFailure(Exception):
    def __init__(self, status: int, code: str, message: str) -> None:
        super().__init__(code)
        self.status = status
        self.code = code
        self.message = message


def _translate(error: Exception) -> PolicyAdminFailure:
    if isinstance(error, PolicyNotFound):
        return PolicyAdminFailure(404, "NOT_FOUND", "Policy item was not found")
    if isinstance(error, PolicyRateLimited):
        return PolicyAdminFailure(429, "LIMIT_REACHED", "Policy upload limit reached")
    if isinstance(error, PolicyReplayConflict):
        return PolicyAdminFailure(409, "IDEMPOTENCY_CONFLICT", "Request ID was reused")
    if isinstance(error, PolicyStateConflict):
        return PolicyAdminFailure(409, "STATE_CONFLICT", "Policy state changed")
    if isinstance(error, ValueError):
        return PolicyAdminFailure(400, "INVALID_INPUT", "Policy input is invalid")
    return PolicyAdminFailure(
        503, "POLICY_STORAGE_UNAVAILABLE", "Policy storage is unavailable"
    )


def _if_match(value: str, expected_version: int) -> None:
    if value != f'"{expected_version}"':
        raise PolicyAdminFailure(
            412, "VERSION_PRECONDITION_FAILED", "Policy version changed"
        )


def _admin(session: Any) -> UUID:
    actor_id = getattr(session, "user_id", None)
    roles = getattr(session, "roles", ())
    if not isinstance(actor_id, UUID) or "ADMIN" not in roles:
        raise PolicyAdminFailure(403, "FORBIDDEN", "Administrator access is required")
    return actor_id


async def _bounded_body(request: Request, maximum: int) -> bytes:
    content_length = request.headers.get("content-length")
    if content_length is not None:
        try:
            if int(content_length) < 1 or int(content_length) > maximum:
                raise PolicyAdminFailure(
                    413, "UPLOAD_TOO_LARGE", "Policy upload is too large"
                )
        except ValueError:
            raise PolicyAdminFailure(
                400, "INVALID_INPUT", "Policy input is invalid"
            ) from None
    body = bytearray()
    async for block in request.stream():
        if len(body) + len(block) > maximum:
            raise PolicyAdminFailure(
                413, "UPLOAD_TOO_LARGE", "Policy upload is too large"
            )
        body.extend(block)
    if not body:
        raise PolicyAdminFailure(400, "INVALID_INPUT", "Policy upload is empty")
    return bytes(body)


def build_policy_router(
    *,
    settings: Settings,
    resolve_session: Callable[..., Any],
    get_connection: Callable[..., Iterator[Connection[Any]]],
    get_processor: Callable[[], Any],
) -> APIRouter:
    router = APIRouter(prefix="/ai/v1/admin", tags=["policy administration"])

    def repository(connection: Connection[Any]) -> PolicyAdminRepository:
        return PolicyAdminRepository(connection)

    def require_enabled() -> None:
        if not settings.policy_admin_enabled:
            raise PolicyAdminFailure(
                404, "NOT_FOUND", "Policy administration is disabled"
            )

    @router.post("/policies", status_code=201)
    async def upload_policy(
        request: Request,
        session: Any = Depends(resolve_session),
        connection: Connection[Any] = Depends(get_connection),
        client_request_id: UUID = Header(alias="X-Client-Request-ID"),
        policy_filename: str = Header(alias="X-Policy-Filename"),
        document_id: UUID | None = Query(default=None, alias="documentId"),
        if_match: str | None = Header(default=None, alias="If-Match"),
    ) -> JSONResponse:
        require_enabled()
        actor_id = _admin(session)
        if len(policy_filename) > _FILENAME_HEADER_LIMIT:
            raise PolicyAdminFailure(400, "INVALID_INPUT", "Policy filename is invalid")
        media_type = (
            request.headers.get("content-type", "").split(";", 1)[0].strip().lower()
        )
        if media_type not in _MEDIA_TYPES:
            raise PolicyAdminFailure(
                415, "UNSUPPORTED_MEDIA", "Policy file type is not supported"
            )
        original_bytes = await _bounded_body(request, settings.policy_upload_max_bytes)
        try:
            repo = repository(connection)
            if document_id is None:
                if if_match is not None:
                    raise PolicyAdminFailure(
                        400, "INVALID_INPUT", "Unexpected version precondition"
                    )
                response, replayed = repo.create_upload(
                    actor_id,
                    client_request_id,
                    filename=unquote(policy_filename),
                    media_type=cast(MediaType, media_type),
                    original_bytes=original_bytes,
                    upload_limit_per_hour=settings.policy_uploads_per_hour,
                )
            else:
                if (
                    if_match is None
                    or not if_match.startswith('"')
                    or not if_match.endswith('"')
                ):
                    raise PolicyAdminFailure(
                        428,
                        "VERSION_PRECONDITION_REQUIRED",
                        "A version precondition is required",
                    )
                try:
                    expected_parent_version = int(if_match[1:-1])
                except ValueError:
                    raise PolicyAdminFailure(
                        400, "INVALID_INPUT", "Policy version precondition is invalid"
                    ) from None
                response, replayed = repo.create_version(
                    actor_id,
                    client_request_id,
                    document_id=document_id,
                    expected_parent_version=expected_parent_version,
                    filename=unquote(policy_filename),
                    media_type=cast(MediaType, media_type),
                    original_bytes=original_bytes,
                    upload_limit_per_hour=settings.policy_uploads_per_hour,
                )
        except Exception as error:
            if isinstance(error, PolicyAdminFailure):
                raise
            raise _translate(error) from None
        return JSONResponse(
            status_code=200 if replayed else 201,
            content={**response, "replayed": replayed},
        )

    @router.get("/policies")
    async def list_policies(
        cursor: str | None = None,
        include_archived: bool = Query(default=False, alias="includeArchived"),
        limit: int = Query(default=50, ge=1, le=100),
        session: Any = Depends(resolve_session),
        connection: Connection[Any] = Depends(get_connection),
    ) -> dict[str, object]:
        require_enabled()
        _admin(session)
        try:
            cursor_id = UUID(cursor) if cursor else None
            documents, next_cursor = repository(connection).list_documents(
                cursor_id=cursor_id,
                include_archived=include_archived,
                limit=limit,
            )
        except Exception as error:
            raise _translate(error) from None
        return {"documents": documents, "nextCursor": next_cursor}

    @router.get("/policies/{document_id}")
    async def get_policy(
        document_id: UUID,
        session: Any = Depends(resolve_session),
        connection: Connection[Any] = Depends(get_connection),
    ) -> dict[str, object]:
        require_enabled()
        _admin(session)
        try:
            return repository(connection).get_document(document_id)
        except Exception as error:
            raise _translate(error) from None

    @router.get("/policy-versions/{version_id}/processing")
    async def get_processing_status(
        version_id: UUID,
        background_tasks: BackgroundTasks,
        session: Any = Depends(resolve_session),
        connection: Connection[Any] = Depends(get_connection),
    ) -> dict[str, object]:
        require_enabled()
        _admin(session)
        try:
            status = repository(connection).get_processing_status(version_id)
        except Exception as error:
            raise _translate(error) from None
        if status["status"] == "PROCESSING":
            background_tasks.add_task(get_processor().process_version, version_id)
        return status

    @router.post("/policy-versions/{version_id}/process", status_code=202)
    async def start_processing(
        version_id: UUID,
        body: StartProcessingRequest,
        background_tasks: BackgroundTasks,
        if_match: str = Header(alias="If-Match"),
        client_request_id: UUID = Header(alias="X-Client-Request-ID"),
        session: Any = Depends(resolve_session),
        connection: Connection[Any] = Depends(get_connection),
    ) -> JSONResponse:
        require_enabled()
        actor_id = _admin(session)
        _if_match(if_match, body.expected_version)
        try:
            response, replayed = repository(connection).begin_processing(
                actor_id,
                client_request_id,
                version_id=version_id,
                expected_version=body.expected_version,
            )
        except Exception as error:
            raise _translate(error) from None
        if response.get("runId") is not None:
            background_tasks.add_task(get_processor().process_version, version_id)
        return JSONResponse(
            status_code=200 if replayed else 202,
            content={**response, "replayed": replayed},
        )

    @router.get("/policy-versions/{version_id}/extracted")
    async def get_extracted_content(
        version_id: UUID,
        after_source_index: int = Query(default=0, alias="afterSourceIndex", ge=0),
        limit: int = Query(default=100, ge=1, le=250),
        session: Any = Depends(resolve_session),
        connection: Connection[Any] = Depends(get_connection),
    ) -> dict[str, object]:
        require_enabled()
        _admin(session)
        try:
            units, next_cursor = repository(connection).get_extracted_units(
                version_id, after_source_index=after_source_index, limit=limit
            )
        except Exception as error:
            raise _translate(error) from None
        return {"units": units, "nextSourceIndex": next_cursor}

    @router.get("/policy-versions/{version_id}/chunks")
    async def get_chunks(
        version_id: UUID,
        after_ordinal: int = Query(default=0, alias="afterOrdinal", ge=0),
        limit: int = Query(default=100, ge=1, le=250),
        session: Any = Depends(resolve_session),
        connection: Connection[Any] = Depends(get_connection),
    ) -> dict[str, object]:
        require_enabled()
        _admin(session)
        try:
            chunks, next_cursor, source_sha256 = repository(connection).get_chunks(
                version_id, after_ordinal=after_ordinal, limit=limit
            )
            review_token = repository(connection).review_token(version_id)
        except Exception as error:
            raise _translate(error) from None
        return {
            "chunks": chunks,
            "nextOrdinal": next_cursor,
            "sourceSha256": source_sha256,
            "reviewToken": review_token,
        }

    @router.post("/policy-versions/{version_id}/categories")
    async def assign_categories(
        version_id: UUID,
        body: AssignCategoriesRequest,
        if_match: str = Header(alias="If-Match"),
        client_request_id: UUID = Header(alias="X-Client-Request-ID"),
        session: Any = Depends(resolve_session),
        connection: Connection[Any] = Depends(get_connection),
    ) -> JSONResponse:
        require_enabled()
        actor_id = _admin(session)
        _if_match(if_match, body.expected_version)
        try:
            response, replayed = repository(connection).assign_categories(
                actor_id,
                client_request_id,
                version_id=version_id,
                expected_version=body.expected_version,
                categories=body.categories,
            )
        except Exception as error:
            raise _translate(error) from None
        return JSONResponse(status_code=200, content={**response, "replayed": replayed})

    @router.post("/policy-versions/{version_id}/review")
    async def review_policy(
        version_id: UUID,
        body: ReviewPolicyRequest,
        if_match: str = Header(alias="If-Match"),
        client_request_id: UUID = Header(alias="X-Client-Request-ID"),
        session: Any = Depends(resolve_session),
        connection: Connection[Any] = Depends(get_connection),
    ) -> JSONResponse:
        require_enabled()
        actor_id = _admin(session)
        _if_match(if_match, body.expected_version)
        try:
            response, replayed = repository(connection).review(
                actor_id,
                client_request_id,
                version_id=version_id,
                expected_version=body.expected_version,
                source_sha256=body.expected_source_sha256,
                review_token=body.expected_review_token,
                decision=body.decision,
                rationale=body.rationale,
            )
        except Exception as error:
            raise _translate(error) from None
        return JSONResponse(status_code=200, content={**response, "replayed": replayed})

    @router.post("/policy-versions/{version_id}/publish")
    async def publish_policy(
        version_id: UUID,
        body: PublishPolicyRequest,
        if_match: str = Header(alias="If-Match"),
        client_request_id: UUID = Header(alias="X-Client-Request-ID"),
        session: Any = Depends(resolve_session),
        connection: Connection[Any] = Depends(get_connection),
    ) -> JSONResponse:
        require_enabled()
        actor_id = _admin(session)
        _if_match(if_match, body.expected_version)
        try:
            validate_utc_interval(body.effective_from, body.effective_until)
            response, replayed = repository(connection).publish(
                actor_id,
                client_request_id,
                version_id=version_id,
                expected_version=body.expected_version,
                source_sha256=body.expected_source_sha256,
                review_token=body.expected_review_token,
                effective_from=body.effective_from,
                effective_until=body.effective_until,
            )
        except Exception as error:
            raise _translate(error) from None
        return JSONResponse(status_code=200, content={**response, "replayed": replayed})

    @router.post("/policy-versions/{version_id}/withdraw")
    async def withdraw_policy(
        version_id: UUID,
        body: WithdrawPolicyRequest,
        if_match: str = Header(alias="If-Match"),
        client_request_id: UUID = Header(alias="X-Client-Request-ID"),
        session: Any = Depends(resolve_session),
        connection: Connection[Any] = Depends(get_connection),
    ) -> JSONResponse:
        require_enabled()
        actor_id = _admin(session)
        _if_match(if_match, body.expected_version)
        try:
            response, replayed = repository(connection).withdraw(
                actor_id,
                client_request_id,
                version_id=version_id,
                expected_version=body.expected_version,
                source_sha256=body.expected_source_sha256,
            )
        except Exception as error:
            raise _translate(error) from None
        return JSONResponse(status_code=200, content={**response, "replayed": replayed})

    @router.post("/policies/{document_id}/archive")
    async def archive_policy(
        document_id: UUID,
        client_request_id: UUID = Header(alias="X-Client-Request-ID"),
        session: Any = Depends(resolve_session),
        connection: Connection[Any] = Depends(get_connection),
    ) -> JSONResponse:
        require_enabled()
        actor_id = _admin(session)
        try:
            response, replayed = repository(connection).archive(
                actor_id, client_request_id, document_id
            )
        except Exception as error:
            raise _translate(error) from None
        return JSONResponse(status_code=200, content={**response, "replayed": replayed})

    @router.post("/policies/{document_id}/deletion-requests", status_code=202)
    async def request_deletion(
        document_id: UUID,
        client_request_id: UUID = Header(alias="X-Client-Request-ID"),
        session: Any = Depends(resolve_session),
        connection: Connection[Any] = Depends(get_connection),
    ) -> JSONResponse:
        require_enabled()
        actor_id = _admin(session)
        try:
            response, replayed = repository(connection).request_deletion(
                actor_id, client_request_id, document_id
            )
        except Exception as error:
            raise _translate(error) from None
        return JSONResponse(
            status_code=200 if replayed else 202,
            content={**response, "replayed": replayed},
        )

    @router.get("/policy-conflicts")
    async def list_conflicts(
        limit: int = Query(default=100, ge=1, le=100),
        session: Any = Depends(resolve_session),
        connection: Connection[Any] = Depends(get_connection),
    ) -> dict[str, object]:
        require_enabled()
        _admin(session)
        try:
            return {"conflicts": repository(connection).list_conflicts(limit=limit)}
        except Exception as error:
            raise _translate(error) from None

    @router.post("/policy-conflicts/{conflict_id}/resolve")
    async def resolve_conflict(
        conflict_id: UUID,
        body: ResolvePolicyConflictRequest,
        client_request_id: UUID = Header(alias="X-Client-Request-ID"),
        session: Any = Depends(resolve_session),
        connection: Connection[Any] = Depends(get_connection),
    ) -> JSONResponse:
        require_enabled()
        actor_id = _admin(session)
        try:
            response, replayed = repository(connection).resolve_conflict(
                actor_id,
                client_request_id,
                conflict_id=conflict_id,
                expected_version_a_id=body.expected_policy_version_a_id,
                expected_evidence_a_id=body.expected_evidence_chunk_a_id,
                expected_version_b_id=body.expected_policy_version_b_id,
                expected_evidence_b_id=body.expected_evidence_chunk_b_id,
                rationale=body.rationale,
            )
        except Exception as error:
            raise _translate(error) from None
        return JSONResponse(status_code=200, content={**response, "replayed": replayed})

    return router


async def policy_failure_handler(
    _request: Request, error: PolicyAdminFailure
) -> JSONResponse:
    return JSONResponse(
        status_code=error.status,
        content={"error": {"code": error.code, "message": error.message}},
        headers={"Cache-Control": "no-store"},
    )
