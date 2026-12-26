"""Minimal health-only FastAPI application for the Phase 1 foundation."""

from collections.abc import Mapping
from typing import Any

from fastapi import FastAPI, Request, Response
from fastapi.responses import JSONResponse
from pydantic import BaseModel

from app.settings import Settings, load_settings


class HealthResponse(BaseModel):
    status: str


class ReadinessResponse(BaseModel):
    status: str
    provider: str


def create_app(settings: Settings) -> FastAPI:
    """Create an app with only health/readiness endpoints and valid settings."""

    app = FastAPI(
        title="AegisCore AI Service",
        docs_url=None,
        redoc_url=None,
        openapi_url=None,
    )
    app.state.settings = settings

    @app.exception_handler(Exception)
    async def sanitized_exception_handler(
        _request: Request, _error: Exception
    ) -> JSONResponse:
        content: Mapping[str, Any] = {
            "error": {
                "code": "INTERNAL_ERROR",
                "message": "The service could not complete the operation.",
            }
        }
        return JSONResponse(
            status_code=500,
            content=content,
            headers={"Cache-Control": "no-store"},
        )

    @app.get("/healthz", response_model=HealthResponse)
    async def health(response: Response) -> HealthResponse:
        response.headers["Cache-Control"] = "no-store"
        return HealthResponse(status="ok")

    @app.get("/readyz", response_model=ReadinessResponse)
    async def readiness(response: Response) -> ReadinessResponse:
        response.headers["Cache-Control"] = "no-store"
        return ReadinessResponse(
            status="ready",
            provider=settings.provider,
        )

    return app


app = create_app(load_settings())
