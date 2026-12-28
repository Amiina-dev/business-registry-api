from __future__ import annotations

from fastapi import APIRouter, Body, Depends, Request

from app.adapters.registry import AdapterRegistry
from app.adapters.sg_acra import SingaporeACRAAdapter
from app.core.config import Settings
from app.core.rate_limit import enforce_rate_limit
from app.core.security import verify_rapidapi_proxy_secret
from app.models.schemas import (
    DEFAULT_DISCLAIMER,
    ErrorResponse,
    HealthResponse,
    LookupRequest,
    LookupResponse,
    RegionsResponse,
)
from app.services.cache import CacheService

LOOKUP_REQUEST_EXAMPLES = {
    "gb_company_number": {
        "summary": "GB — UK Companies House by company number (with officers/PSCs)",
        "value": {
            "region": "GB",
            "registration_number": "00048839",
            "include_officers": True,
        },
    },
    "us_sec_gleif_name": {
        "summary": "US — SEC EDGAR + GLEIF by company name",
        "value": {
            "region": "US",
            "company_name": "Apple Inc.",
        },
    },
    "eu_vies_vat": {
        "summary": "EU — VIES VAT validation + GLEIF enrichment",
        "value": {
            "region": "EU",
            "tax_id": "DE811128135",
        },
    },
    "ng_cac_rc": {
        "summary": "NG — Nigeria CAC by RC number",
        "value": {
            "region": "NG",
            "registration_number": "RC-1334432",
        },
    },
    "sg_acra_uen": {
        "summary": "SG — Singapore ACRA Open Data by UEN",
        "value": {
            "region": "SG",
            "registration_number": "201201936C",
        },
    },
    "sg_acra_name": {
        "summary": "SG — Singapore ACRA Open Data keyword search",
        "value": {
            "region": "SG",
            "company_name": "GRAB",
            "limit": 5,
        },
    },
}

COMMON_ERROR_RESPONSES = {
    400: {
        "model": ErrorResponse,
        "description": "Bad Request (e.g., unsupported region, invalid VAT format, or validation failure).",
        "content": {
            "application/json": {
                "example": {
                    "error": "UNSUPPORTED_REGION",
                    "message": "Region 'XX' is not enabled or supported by this API.",
                    "request_id": "req_1a2b3c4d5e6f",
                    "details": {
                        "requested_region": "XX",
                        "allowed_regions": ["NG", "GB", "US", "EU", "SG"],
                    },
                }
            }
        },
    },
    401: {
        "model": ErrorResponse,
        "description": "Unauthorized (missing X-RapidAPI-Proxy-Secret header).",
        "content": {
            "application/json": {
                "example": {
                    "error": "MISSING_PROXY_SECRET",
                    "message": "Missing required X-RapidAPI-Proxy-Secret header.",
                    "request_id": "req_1a2b3c4d5e6f",
                    "details": None,
                }
            }
        },
    },
    403: {
        "model": ErrorResponse,
        "description": "Forbidden (invalid X-RapidAPI-Proxy-Secret header).",
        "content": {
            "application/json": {
                "example": {
                    "error": "INVALID_PROXY_SECRET",
                    "message": "Invalid X-RapidAPI-Proxy-Secret header.",
                    "request_id": "req_1a2b3c4d5e6f",
                    "details": None,
                }
            }
        },
    },
    429: {
        "model": ErrorResponse,
        "description": "Too Many Requests (per-user rate limit exceeded).",
        "content": {
            "application/json": {
                "example": {
                    "error": "RATE_LIMIT_EXCEEDED",
                    "message": "Rate limit of 60 requests per minute exceeded. Retry after 42 seconds.",
                    "request_id": "req_1a2b3c4d5e6f",
                    "details": None,
                }
            }
        },
    },
    502: {
        "model": ErrorResponse,
        "description": "Bad Gateway (upstream regional registry unavailable or returned unparseable data).",
        "content": {
            "application/json": {
                "example": {
                    "error": "UPSTREAM_UNAVAILABLE",
                    "message": "Failed to connect to upstream registry 'Companies House (UK)'.",
                    "request_id": "req_1a2b3c4d5e6f",
                    "details": {"region": "GB", "operation": "gb_company_profile"},
                }
            }
        },
    },
    504: {
        "model": ErrorResponse,
        "description": "Gateway Timeout (upstream regional registry exceeded REQUEST_TIMEOUT_SECONDS).",
        "content": {
            "application/json": {
                "example": {
                    "error": "UPSTREAM_TIMEOUT",
                    "message": "Upstream registry 'EU VIES & GLEIF' timed out after 15.0s.",
                    "request_id": "req_1a2b3c4d5e6f",
                    "details": {"region": "EU", "operation": "eu_vies_check_vat"},
                }
            }
        },
    },
}

health_router = APIRouter(tags=["Health"])

v1_router = APIRouter(
    prefix="/v1",
    tags=["Registry & Compliance Lookup"],
    dependencies=[
        Depends(verify_rapidapi_proxy_secret),
        Depends(enforce_rate_limit),
    ],
)


@health_router.get(
    "/healthz",
    response_model=HealthResponse,
    summary="Health check",
    description="Liveness and readiness probe. Bypasses RapidAPI proxy secret verification and rate limiting.",
)
async def healthz(request: Request) -> HealthResponse:
    settings: Settings = request.app.state.settings
    cache_service: CacheService = request.app.state.cache
    redis_status = await cache_service.ping()

    if settings.MOCK_MODE:
        browser_status = "mock"
    elif getattr(request.app.state, "browser", None) is not None:
        browser_status = "ready"
    else:
        browser_status = "unavailable"

    overall_status = "ok" if redis_status != "unavailable" else "degraded"
    return HealthResponse(
        status=overall_status,
        environment=settings.ENV,
        redis=redis_status,
        browser=browser_status,
        mock_mode=settings.MOCK_MODE,
        allowed_regions=settings.ALLOWED_REGIONS,
    )


@v1_router.get(
    "/regions",
    response_model=RegionsResponse,
    responses={
        401: COMMON_ERROR_RESPONSES[401],
        403: COMMON_ERROR_RESPONSES[403],
        429: COMMON_ERROR_RESPONSES[429],
    },
    summary="List enabled regions",
    description="Return all allowlisted and registered regional registry adapters with honest coverage_level metadata.",
)
async def list_regions(request: Request) -> RegionsResponse:
    settings: Settings = request.app.state.settings
    registry: AdapterRegistry = request.app.state.adapter_registry
    return RegionsResponse(regions=registry.list_enabled_regions(settings=settings))


@v1_router.post(
    "/lookup/company",
    response_model=LookupResponse,
    responses=COMMON_ERROR_RESPONSES,
    summary="Lookup company registration and compliance status",
    description=(
        "Query an allowlisted regional business registry (GB, US, EU, NG, SG) by company name, "
        "registration number, tax/VAT identifier, or LEI and return strictly normalized JSON "
        "with explicit coverage_level metadata."
    ),
)
async def lookup_company(
    request: Request,
    payload: LookupRequest = Body(..., openapi_examples=LOOKUP_REQUEST_EXAMPLES),
) -> LookupResponse:
    settings: Settings = request.app.state.settings
    registry: AdapterRegistry = request.app.state.adapter_registry
    cache: CacheService = request.app.state.cache

    # Strict SSRF & allowlist enforcement: only registered, allowlisted regions resolve.
    adapter = registry.get_adapter(
        payload.region,
        settings=settings,
        http_client=request.app.state.http_client,
        browser=request.app.state.browser,
        semaphore=request.app.state.scrape_semaphore,
    )

    query_type, sanitized_query = payload.resolve_query()
    cache_key = cache.build_key(
        region=adapter.region_code,
        query_type=query_type,
        query=sanitized_query,
        adapter_version=adapter.adapter_version,
        include_officers=payload.include_officers,
        limit=payload.limit,
    )

    cached_response = await cache.get_lookup(cache_key)
    if cached_response is not None:
        return cached_response

    if isinstance(adapter, SingaporeACRAAdapter):
        if query_type == "registration_number":
            adapter_result = await adapter.lookup_by_reg_number(
                sanitized_query,
                include_officers=payload.include_officers,
                limit=payload.limit,
            )
        elif query_type == "company_name":
            adapter_result = await adapter.search_by_name(
                sanitized_query,
                include_officers=payload.include_officers,
                limit=payload.limit,
            )
        elif query_type == "tax_id":
            adapter_result = await adapter.lookup_by_tax_id(
                sanitized_query,
                include_officers=payload.include_officers,
            )
        else:
            adapter_result = await adapter.lookup_by_lei(
                sanitized_query,
                include_officers=payload.include_officers,
            )
    elif query_type == "registration_number":
        adapter_result = await adapter.lookup_by_reg_number(
            sanitized_query,
            include_officers=payload.include_officers,
        )
    elif query_type == "tax_id":
        adapter_result = await adapter.lookup_by_tax_id(
            sanitized_query,
            include_officers=payload.include_officers,
        )
    elif query_type == "lei":
        adapter_result = await adapter.lookup_by_lei(
            sanitized_query,
            include_officers=payload.include_officers,
        )
    else:
        adapter_result = await adapter.search_by_name(
            sanitized_query,
            include_officers=payload.include_officers,
        )

    jurisdiction_code = (
        adapter_result.jurisdiction_code
        or (adapter_result.records[0].jurisdiction_code if adapter_result.records else adapter.region_code)
    )

    response = LookupResponse(
        source_region=adapter.region_code,
        jurisdiction_code=jurisdiction_code,
        coverage_level=adapter.coverage_level,
        adapter_version=adapter.adapter_version,
        query_type=query_type,
        query=sanitized_query,
        cached=False,
        fetched_at=adapter_result.fetched_at,
        confidence=adapter_result.confidence,
        total_results=len(adapter_result.records),
        warnings=list(adapter_result.warnings),
        source_urls=list(adapter_result.source_urls),
        disclaimer=DEFAULT_DISCLAIMER,
        results=adapter_result.records,
    )

    effective_ttl = adapter.cache_ttl_seconds or settings.CACHE_TTL_SECONDS
    await cache.set_lookup(cache_key, response, ttl_seconds=effective_ttl)
    return response
