from __future__ import annotations

import asyncio
import logging
import random
import time
from abc import ABC, abstractmethod
from collections.abc import Awaitable, Sequence
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, TypeVar
from urllib.parse import urlparse

import httpx

from app.core.security import redact_secrets
from app.models.schemas import CompanyRecord, CoverageLevel, LookupQueryType

logger = logging.getLogger(__name__)

T = TypeVar("T")

_RETRYABLE_STATUS_CODES = frozenset({429, 503})


@dataclass(slots=True)
class AdapterResult:
    """Normalized adapter execution output."""

    records: list[CompanyRecord]
    confidence: float
    fetched_at: datetime
    warnings: list[str] = field(default_factory=list)
    source_urls: list[str] = field(default_factory=list)
    jurisdiction_code: str | None = None


class AdapterError(Exception):
    """Base error raised by registry adapters and mapped to HTTP error responses."""

    def __init__(
        self,
        message: str,
        *,
        status_code: int = 502,
        error_code: str = "UPSTREAM_ERROR",
        details: dict[str, Any] | None = None,
    ) -> None:
        super().__init__(message)
        self.message = message
        self.status_code = status_code
        self.error_code = error_code
        self.details = details


class UnsupportedRegionError(AdapterError):
    """Raised when a requested region is not allowlisted or has no registered adapter."""

    def __init__(self, region: str, allowed_regions: list[str]) -> None:
        super().__init__(
            f"Region '{region}' is not enabled or supported by this API.",
            status_code=400,
            error_code="UNSUPPORTED_REGION",
            details={"requested_region": region, "allowed_regions": allowed_regions},
        )


class UpstreamTimeoutError(AdapterError):
    """Raised when an upstream registry portal times out."""

    def __init__(self, message: str, *, details: dict[str, Any] | None = None) -> None:
        super().__init__(
            message,
            status_code=504,
            error_code="UPSTREAM_TIMEOUT",
            details=details,
        )


class UpstreamUnavailableError(AdapterError):
    """Raised when an upstream registry portal cannot be reached or returns an error."""

    def __init__(self, message: str, *, details: dict[str, Any] | None = None) -> None:
        super().__init__(
            message,
            status_code=502,
            error_code="UPSTREAM_UNAVAILABLE",
            details=details,
        )


class UpstreamParseError(AdapterError):
    """Raised when an upstream registry response cannot be parsed safely."""

    def __init__(self, message: str, *, details: dict[str, Any] | None = None) -> None:
        super().__init__(
            message,
            status_code=502,
            error_code="UPSTREAM_PARSE_ERROR",
            details=details,
        )


class RegistryAdapter(ABC):
    """Abstract plugin interface for regional business registry & compliance adapters.

    Each regional adapter declares hardcoded official registry hostnames (preventing SSRF),
    an honest `coverage_level`, and a semantic `adapter_version` included in cache keys.
    """

    region_code: str = ""
    region_name: str = ""
    registry_name: str = ""
    adapter_version: str = "1.0.0"
    coverage_level: CoverageLevel = CoverageLevel.REGISTRY_ADAPTER_BETA
    cache_ttl_seconds: int | None = None
    base_url: str = ""
    allowed_hosts: tuple[str, ...] = ()
    supported_lookup_types: tuple[LookupQueryType, ...] = (
        "company_name",
        "registration_number",
    )

    def __init__(
        self,
        *,
        http_client: httpx.AsyncClient,
        browser: Any | None,
        semaphore: asyncio.Semaphore,
        timeout_seconds: float,
        mock_mode: bool = False,
        sensitive_values: Sequence[str] = (),
        max_retries: int = 2,
        backoff_base_seconds: float = 0.25,
    ) -> None:
        self.http_client = http_client
        self.browser = browser
        self.semaphore = semaphore
        self.timeout_seconds = timeout_seconds
        self.mock_mode = mock_mode
        self._sensitive_values = tuple(v for v in sensitive_values if v)
        self._max_retries = max_retries
        self._backoff_base_seconds = backoff_base_seconds

    def _redact(self, text: str) -> str:
        return redact_secrets(text, self._sensitive_values)

    def _validate_outbound_url(self, url: str) -> str:
        """Defense-in-depth SSRF check ensuring outbound calls only hit hardcoded HTTPS hosts."""
        parsed = urlparse(url)
        if parsed.scheme != "https" or parsed.hostname not in self.allowed_hosts:
            raise UpstreamUnavailableError(
                f"Blocked disallowed outbound target for region '{self.region_code}'.",
                details={"region": self.region_code},
            )
        return url

    async def _run_with_timeout(
        self,
        coro: Awaitable[T],
        *,
        operation: str,
        timeout: float | None = None,
    ) -> T:
        """Bound every outbound HTTP or Playwright call with asyncio.wait_for."""
        effective_timeout = self.timeout_seconds if timeout is None else max(0.01, timeout)
        try:
            return await asyncio.wait_for(coro, timeout=effective_timeout)
        except (TimeoutError, asyncio.TimeoutError, httpx.TimeoutException) as exc:
            raise UpstreamTimeoutError(
                f"Upstream registry '{self.registry_name}' timed out during {operation} "
                f"after {self.timeout_seconds:.1f}s.",
                details={"region": self.region_code, "operation": operation},
            ) from exc

    async def _request_with_retry(
        self,
        method: str,
        url: str,
        *,
        operation: str,
        headers: dict[str, str] | None = None,
        params: dict[str, Any] | None = None,
        json_body: dict[str, Any] | None = None,
        auth: httpx.Auth | tuple[str, str] | None = None,
    ) -> httpx.Response:
        """Execute an outbound HTTPS request with SSRF host validation, timeout budget, and 429/503 retry/backoff."""
        safe_url = self._validate_outbound_url(url)
        deadline = time.monotonic() + self.timeout_seconds
        last_response: httpx.Response | None = None

        for attempt in range(self._max_retries + 1):
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise UpstreamTimeoutError(
                    f"Upstream registry '{self.registry_name}' timed out during {operation} "
                    f"after {self.timeout_seconds:.1f}s.",
                    details={"region": self.region_code, "operation": operation},
                )

            response = await self._run_with_timeout(
                self.http_client.request(
                    method,
                    safe_url,
                    headers=headers,
                    params=params,
                    json=json_body,
                    auth=auth,
                ),
                operation=operation,
                timeout=remaining,
            )
            last_response = response

            if response.status_code not in _RETRYABLE_STATUS_CODES:
                return response

            if attempt >= self._max_retries:
                break

            retry_after_hdr = response.headers.get("Retry-After")
            base_delay = self._backoff_base_seconds * (2**attempt)
            jitter = random.uniform(0.0, base_delay * 0.5)
            delay = min(base_delay + jitter, 3.0)
            if retry_after_hdr:
                try:
                    delay = min(max(0.05, float(retry_after_hdr)) + random.uniform(0.0, 0.1), 2.5)
                except ValueError:
                    pass

            remaining_after = deadline - time.monotonic()
            if remaining_after <= 0.05:
                raise UpstreamTimeoutError(
                    f"Upstream registry '{self.registry_name}' timed out retrying {operation} "
                    f"after {self.timeout_seconds:.1f}s.",
                    details={"region": self.region_code, "operation": operation},
                )

            logger.warning(
                "Upstream %s returned HTTP %d during %s (attempt %d/%d); retrying in %.2fs",
                self.region_code,
                response.status_code,
                operation,
                attempt + 1,
                self._max_retries + 1,
                min(delay, remaining_after - 0.02),
            )
            await asyncio.sleep(min(delay, remaining_after - 0.02))

        assert last_response is not None
        raise UpstreamUnavailableError(
            f"Upstream registry '{self.registry_name}' returned HTTP {last_response.status_code} "
            f"after retries during {operation}.",
            details={
                "region": self.region_code,
                "upstream_status": last_response.status_code,
                "operation": operation,
            },
        )

    def map_exception(self, exc: Exception, *, operation: str) -> AdapterError:
        """Map raw httpx/Playwright/parsing exceptions into sanitized AdapterErrors."""
        if isinstance(exc, AdapterError):
            exc.message = self._redact(exc.message)
            return exc

        exc_name = type(exc).__name__
        if isinstance(exc, (TimeoutError, asyncio.TimeoutError, httpx.TimeoutException)) or (
            "Timeout" in exc_name
        ):
            return UpstreamTimeoutError(
                f"Upstream registry '{self.registry_name}' timed out during {operation}.",
                details={"region": self.region_code, "operation": operation},
            )

        if isinstance(exc, httpx.HTTPStatusError):
            return UpstreamUnavailableError(
                self._redact(
                    f"Upstream registry '{self.registry_name}' returned HTTP {exc.response.status_code}."
                ),
                details={
                    "region": self.region_code,
                    "upstream_status": exc.response.status_code,
                    "operation": operation,
                },
            )

        if isinstance(exc, httpx.HTTPError):
            return UpstreamUnavailableError(
                self._redact(f"Failed to connect to upstream registry '{self.registry_name}'."),
                details={"region": self.region_code, "operation": operation},
            )

        return UpstreamUnavailableError(
            self._redact(f"Unexpected error querying upstream registry '{self.registry_name}'."),
            details={"region": self.region_code, "operation": operation, "cause": exc_name},
        )

    @abstractmethod
    async def search_by_name(
        self,
        company_name: str,
        *,
        include_officers: bool = False,
    ) -> AdapterResult:
        """Search the regional registry by company or business name."""

    @abstractmethod
    async def lookup_by_reg_number(
        self,
        reg_number: str,
        *,
        include_officers: bool = False,
    ) -> AdapterResult:
        """Lookup a specific company by its official registration number."""

    async def lookup_by_tax_id(
        self,
        tax_id: str,
        *,
        include_officers: bool = False,
    ) -> AdapterResult:
        """Lookup a company by tax or compliance identifier if supported by the adapter."""
        raise AdapterError(
            f"Tax ID lookup is not supported for region '{self.region_code}'.",
            status_code=400,
            error_code="UNSUPPORTED_LOOKUP_TYPE",
            details={
                "region": self.region_code,
                "supported_lookup_types": list(self.supported_lookup_types),
            },
        )

    async def lookup_by_lei(
        self,
        lei: str,
        *,
        include_officers: bool = False,
    ) -> AdapterResult:
        """Lookup a company by ISO 17442 Legal Entity Identifier (LEI) if supported."""
        raise AdapterError(
            f"LEI lookup is not supported for region '{self.region_code}'.",
            status_code=400,
            error_code="UNSUPPORTED_LOOKUP_TYPE",
            details={
                "region": self.region_code,
                "supported_lookup_types": list(self.supported_lookup_types),
            },
        )
