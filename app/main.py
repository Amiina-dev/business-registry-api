from __future__ import annotations

import asyncio
import logging
import uuid
from contextlib import asynccontextmanager
from typing import Any

import httpx
import redis.asyncio as aioredis
from fastapi import FastAPI, HTTPException, Request, status
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse

from app.adapters.base import AdapterError
from app.adapters.registry import AdapterRegistry, build_default_registry
from app.api.v1.routes import health_router, v1_router
from app.core.config import Settings, get_settings
from app.core.rate_limit import RateLimiter
from app.core.security import SecretRedactingFilter, redact_payload, redact_secrets
from app.models.schemas import ErrorResponse
from app.services.cache import CacheService

logger = logging.getLogger(__name__)
_REDACTING_FILTER = SecretRedactingFilter()


def _configure_logging(level: str, secrets: tuple[str, ...]) -> None:
    logging.basicConfig(
        level=getattr(logging, level.upper(), logging.INFO),
        format="%(asctime)s %(levelname)s [%(name)s] %(message)s",
    )
    _REDACTING_FILTER.update_secrets(secrets)
    root_logger = logging.getLogger()
    if _REDACTING_FILTER not in root_logger.filters:
        root_logger.addFilter(_REDACTING_FILTER)
    for handler in root_logger.handlers:
        if _REDACTING_FILTER not in handler.filters:
            handler.addFilter(_REDACTING_FILTER)


def _get_request_id(request: Request) -> str:
    return getattr(request.state, "request_id", None) or f"req_{uuid.uuid4().hex[:12]}"


def create_app(
    settings: Settings | None = None,
    *,
    redis_client: Any | None = None,
    adapter_registry: AdapterRegistry | None = None,
) -> FastAPI:
    """Create and configure the FastAPI microservice instance.

    CORS is intentionally disabled for direct browser callers; this service is designed
    to sit behind the RapidAPI proxy gateway.
    """
    app_settings = settings or get_settings()
    _configure_logging(app_settings.LOG_LEVEL, app_settings.sensitive_values)

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        # Fail-fast production guard even if Settings was constructed bypassingly.
        if app_settings.is_production and not app_settings.RAPIDAPI_PROXY_SECRET.strip():
            raise RuntimeError(
                "RAPIDAPI_PROXY_SECRET must be non-empty when ENV=production."
            )

        app.state.settings = app_settings
        app.state.adapter_registry = adapter_registry or build_default_registry()
        app.state.scrape_semaphore = asyncio.Semaphore(app_settings.MAX_CONCURRENT_SCRAPES)

        # Managed Redis pool (unless injected for tests).
        owns_redis = redis_client is None
        managed_redis = redis_client
        if owns_redis:
            managed_redis = aioredis.from_url(
                app_settings.REDIS_URL,
                encoding="utf-8",
                decode_responses=True,
                socket_connect_timeout=2.0,
                socket_timeout=2.0,
                health_check_interval=30,
            )
            safe_redis_url = redact_secrets(app_settings.REDIS_URL, app_settings.sensitive_values)
            try:
                await managed_redis.ping()
                logger.info("Connected to Redis at %s", safe_redis_url)
            except Exception as exc:
                safe_err = redact_secrets(str(exc), app_settings.sensitive_values)
                if not app_settings.REDIS_OPTIONAL:
                    await managed_redis.aclose()
                    raise RuntimeError(
                        f"Redis connection failed on startup while REDIS_OPTIONAL=false ({safe_err})."
                    ) from exc
                logger.warning(
                    "Redis unavailable on startup (%s); running with REDIS_OPTIONAL=true graceful degradation.",
                    safe_err,
                )

        app.state.redis = managed_redis
        app.state.cache = CacheService(
            managed_redis,
            default_ttl_seconds=app_settings.CACHE_TTL_SECONDS,
            redis_optional=app_settings.REDIS_OPTIONAL,
            sensitive_values=app_settings.sensitive_values,
        )
        app.state.rate_limiter = RateLimiter(
            managed_redis,
            limit_per_min=app_settings.RATE_LIMIT_PER_MIN,
        )

        # Shared outbound httpx client with redirects disabled to prevent SSRF via redirect.
        app.state.http_client = httpx.AsyncClient(
            timeout=httpx.Timeout(app_settings.REQUEST_TIMEOUT_SECONDS),
            follow_redirects=False,
            limits=httpx.Limits(max_connections=32, max_keepalive_connections=16),
        )

        # Managed Playwright Chromium browser when live scraping is enabled.
        playwright_ctx = None
        browser = None
        if not app_settings.MOCK_MODE:
            try:
                from playwright.async_api import async_playwright

                playwright_ctx = await async_playwright().start()
                browser = await playwright_ctx.chromium.launch(
                    headless=True,
                    args=[
                        "--no-sandbox",
                        "--disable-setuid-sandbox",
                        "--disable-dev-shm-usage",
                        "--disable-gpu",
                    ],
                )
                logger.info(
                    "Playwright Chromium started (max_concurrent_scrapes=%d)",
                    app_settings.MAX_CONCURRENT_SCRAPES,
                )
            except Exception as exc:
                logger.warning(
                    "Playwright Chromium could not be launched (%s); httpx-only mode active.",
                    redact_secrets(str(exc), app_settings.sensitive_values),
                )
                if playwright_ctx is not None:
                    await playwright_ctx.stop()
                    playwright_ctx = None
                browser = None

        app.state.browser = browser

        try:
            yield
        finally:
            await app.state.http_client.aclose()
            if browser is not None:
                await browser.close()
            if playwright_ctx is not None:
                await playwright_ctx.stop()
            if owns_redis and managed_redis is not None:
                await managed_redis.aclose()

    app = FastAPI(
        title=app_settings.APP_NAME,
        version=app_settings.APP_VERSION,
        description=(
            "Unified RapidAPI-ready microservice for querying public regional business registries "
            "(GB, US, EU, NG, SG) and normalizing company registration and compliance signals into "
            "strict JSON with honest coverage_level disclosures."
        ),
        lifespan=lifespan,
        openapi_url="/openapi.json",
        docs_url=None if app_settings.is_production else "/docs",
        redoc_url=None if app_settings.is_production else "/redoc",
    )

    @app.middleware("http")
    async def attach_security_and_request_headers(request: Request, call_next):
        request_id = request.headers.get("X-Request-ID") or f"req_{uuid.uuid4().hex[:12]}"
        request.state.request_id = request_id
        response = await call_next(request)
        response.headers["X-Request-ID"] = request_id
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["X-Frame-Options"] = "DENY"
        response.headers["Cache-Control"] = "no-store"
        return response

    @app.exception_handler(AdapterError)
    async def adapter_error_handler(request: Request, exc: AdapterError) -> JSONResponse:
        secrets = app_settings.sensitive_values
        safe_details = redact_payload(exc.details, secrets) if exc.details is not None else None
        body = ErrorResponse(
            error=exc.error_code,
            message=redact_secrets(exc.message, secrets),
            request_id=_get_request_id(request),
            details=safe_details,
        )
        return JSONResponse(status_code=exc.status_code, content=body.model_dump())

    @app.exception_handler(HTTPException)
    async def http_exception_handler(request: Request, exc: HTTPException) -> JSONResponse:
        secrets = app_settings.sensitive_values
        if isinstance(exc.detail, dict):
            error_code = str(exc.detail.get("error", "HTTP_ERROR"))
            message = redact_secrets(str(exc.detail.get("message", "Request failed.")), secrets)
            details = redact_payload(exc.detail.get("details"), secrets)
        else:
            error_code = "HTTP_ERROR"
            message = redact_secrets(str(exc.detail), secrets)
            details = None

        body = ErrorResponse(
            error=error_code,
            message=message,
            request_id=_get_request_id(request),
            details=details,
        )
        return JSONResponse(
            status_code=exc.status_code,
            content=body.model_dump(),
            headers=exc.headers,
        )

    @app.exception_handler(RequestValidationError)
    async def validation_exception_handler(
        request: Request,
        exc: RequestValidationError,
    ) -> JSONResponse:
        secrets = app_settings.sensitive_values
        sanitized_errors = [
            {
                "loc": list(err.get("loc", [])),
                "msg": redact_secrets(str(err.get("msg", "Invalid input")), secrets),
                "type": str(err.get("type", "value_error")),
            }
            for err in exc.errors()
        ]
        body = ErrorResponse(
            error="VALIDATION_ERROR",
            message="Request payload failed validation.",
            request_id=_get_request_id(request),
            details=sanitized_errors,
        )
        return JSONResponse(
            status_code=status.HTTP_400_BAD_REQUEST,
            content=body.model_dump(),
        )

    @app.exception_handler(Exception)
    async def unhandled_exception_handler(request: Request, exc: Exception) -> JSONResponse:
        safe_exc = redact_secrets(str(exc), app_settings.sensitive_values)
        logger.error("Unhandled exception while processing %s: %s", request.url.path, safe_exc)
        body = ErrorResponse(
            error="INTERNAL_SERVER_ERROR",
            message="An unexpected internal error occurred.",
            request_id=_get_request_id(request),
            details=None,
        )
        return JSONResponse(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            content=body.model_dump(),
        )

    app.include_router(health_router)
    app.include_router(v1_router)
    return app


app = create_app()
