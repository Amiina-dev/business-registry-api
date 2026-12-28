from __future__ import annotations

import hashlib
import logging
from collections.abc import Sequence
from typing import Any

from pydantic import ValidationError
from redis.exceptions import RedisError

from app.adapters.base import AdapterError
from app.core.security import redact_secrets, sanitize_text
from app.models.schemas import LookupQueryType, LookupResponse

logger = logging.getLogger(__name__)


class CacheUnavailableError(AdapterError):
    """Raised when REDIS_OPTIONAL=false and Redis cannot be reached."""

    def __init__(self, message: str = "Cache backend is temporarily unavailable.") -> None:
        super().__init__(
            message,
            status_code=503,
            error_code="CACHE_UNAVAILABLE",
            details={"redis_optional": False},
        )


class CacheService:
    """Redis JSON cache with deterministic versioned keys and REDIS_OPTIONAL graceful fallback."""

    def __init__(
        self,
        redis_client: Any | None,
        *,
        default_ttl_seconds: int = 900,
        redis_optional: bool = True,
        sensitive_values: Sequence[str] = (),
        key_prefix: str = "rbrcl:v1:lookup",
    ) -> None:
        self._redis = redis_client
        self._default_ttl = default_ttl_seconds
        self._redis_optional = redis_optional
        self._sensitive_values = tuple(v for v in sensitive_values if v)
        self._key_prefix = key_prefix

    def build_key(
        self,
        *,
        region: str,
        query_type: LookupQueryType,
        query: str,
        adapter_version: str = "1.0.0",
        include_officers: bool = False,
        limit: int | None = None,
    ) -> str:
        """Produce a deterministic cache key incorporating region, query_type, normalized query, and adapter_version."""
        norm_region = sanitize_text(region, max_length=10).upper()
        norm_query = sanitize_text(query, max_length=200).lower()
        norm_version = sanitize_text(adapter_version, max_length=32) or "1.0.0"
        officers_flag = "1" if include_officers else "0"
        limit_suffix = f"|limit={limit}" if limit is not None and limit != 10 else ""
        raw_key = f"{norm_region}|{query_type}|{norm_query}|{norm_version}|officers={officers_flag}{limit_suffix}"
        digest = hashlib.sha256(raw_key.encode("utf-8")).hexdigest()
        return f"{self._key_prefix}:{norm_region}:{norm_version}:{query_type}:{digest}"

    async def get_lookup(self, key: str) -> LookupResponse | None:
        if self._redis is None:
            if not self._redis_optional:
                raise CacheUnavailableError("Redis client is not configured while REDIS_OPTIONAL=false.")
            return None
        try:
            raw = await self._redis.get(key)
        except (RedisError, OSError, TimeoutError) as exc:
            safe_err = redact_secrets(str(exc), self._sensitive_values)
            if not self._redis_optional:
                logger.error("Redis cache GET failed with REDIS_OPTIONAL=false: %s", safe_err)
                raise CacheUnavailableError() from exc
            logger.warning("Redis cache GET failed (REDIS_OPTIONAL=true); bypassing cache: %s", safe_err)
            return None

        if raw is None:
            return None

        if isinstance(raw, bytes):
            raw = raw.decode("utf-8", errors="replace")

        try:
            response = LookupResponse.model_validate_json(raw)
        except ValidationError as exc:
            logger.warning("Corrupt cache payload for key %s; ignoring: %s", key, exc)
            return None

        return response.model_copy(update={"cached": True})

    async def set_lookup(
        self,
        key: str,
        response: LookupResponse,
        *,
        ttl_seconds: int | None = None,
    ) -> bool:
        if self._redis is None:
            if not self._redis_optional:
                raise CacheUnavailableError("Redis client is not configured while REDIS_OPTIONAL=false.")
            return False

        ttl = ttl_seconds if ttl_seconds is not None else self._default_ttl
        payload = response.model_copy(update={"cached": False}).model_dump_json()

        try:
            await self._redis.set(key, payload, ex=ttl)
            return True
        except (RedisError, OSError, TimeoutError) as exc:
            safe_err = redact_secrets(str(exc), self._sensitive_values)
            if not self._redis_optional:
                logger.error("Redis cache SET failed with REDIS_OPTIONAL=false: %s", safe_err)
                raise CacheUnavailableError() from exc
            logger.warning("Redis cache SET failed (REDIS_OPTIONAL=true); bypassing cache: %s", safe_err)
            return False

    async def ping(self) -> str:
        """Check Redis availability for health reporting."""
        if self._redis is None:
            return "disabled"
        try:
            ok = await self._redis.ping()
            return "connected" if ok else "unavailable"
        except (RedisError, OSError, TimeoutError):
            return "unavailable"
