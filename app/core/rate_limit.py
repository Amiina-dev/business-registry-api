from __future__ import annotations

import asyncio
import hashlib
import logging
import math
import time
from dataclasses import dataclass
from typing import Any

from fastapi import HTTPException, Request, Response, status
from redis.exceptions import RedisError

from app.core.config import Settings, get_settings
from app.core.security import redact_secrets, sanitize_text

logger = logging.getLogger(__name__)

RAPIDAPI_USER_HEADER = "X-RapidAPI-User"
WINDOW_SECONDS = 60

# Atomic fixed-window counter script executed in Redis.
_RATE_LIMIT_LUA = """
local current = redis.call('INCR', KEYS[1])
if current == 1 then
    redis.call('EXPIRE', KEYS[1], ARGV[1])
end
local ttl = redis.call('TTL', KEYS[1])
if ttl < 0 then
    ttl = tonumber(ARGV[1])
end
return {current, ttl}
"""


@dataclass(slots=True)
class RateLimitResult:
    allowed: bool
    limit: int
    remaining: int
    reset_after: int
    reset_epoch: int

    def as_headers(self, *, include_retry_after: bool = False) -> dict[str, str]:
        headers = {
            "X-RateLimit-Limit": str(self.limit),
            "X-RateLimit-Remaining": str(max(0, self.remaining)),
            "X-RateLimit-Reset": str(self.reset_epoch),
        }
        if include_retry_after:
            headers["Retry-After"] = str(max(1, self.reset_after))
        return headers


class RateLimiter:
    """Per-user Redis-backed rate limiter with graceful in-memory fallback."""

    def __init__(
        self,
        redis_client: Any | None,
        *,
        limit_per_min: int,
        window_seconds: int = WINDOW_SECONDS,
        key_prefix: str = "rbrcl:v1:ratelimit",
    ) -> None:
        self._redis = redis_client
        self._limit = limit_per_min
        self._window = window_seconds
        self._key_prefix = key_prefix
        self._local_lock = asyncio.Lock()
        self._local_buckets: dict[str, tuple[int, float]] = {}

    def _build_key(self, identifier: str) -> str:
        digest = hashlib.sha256(identifier.encode("utf-8")).hexdigest()[:32]
        return f"{self._key_prefix}:{digest}"

    async def check(self, identifier: str) -> RateLimitResult:
        now = time.time()
        key = self._build_key(identifier)

        if self._redis is not None:
            try:
                count, ttl = await self._redis.eval(_RATE_LIMIT_LUA, 1, key, self._window)
                count_int = int(count)
                ttl_int = max(1, int(ttl))
                remaining = max(0, self._limit - count_int)
                return RateLimitResult(
                    allowed=count_int <= self._limit,
                    limit=self._limit,
                    remaining=remaining,
                    reset_after=ttl_int,
                    reset_epoch=int(now) + ttl_int,
                )
            except (RedisError, OSError, TimeoutError, AttributeError) as exc:
                logger.warning(
                    "Redis rate limiter unavailable; falling back to local limiter: %s",
                    redact_secrets(str(exc)),
                )

        return await self._check_local(key, now)

    async def _check_local(self, key: str, now: float) -> RateLimitResult:
        async with self._local_lock:
            # Opportunistic cleanup for expired local buckets.
            if len(self._local_buckets) > 4096:
                expired = [k for k, (_, exp) in self._local_buckets.items() if exp <= now]
                for expired_key in expired:
                    self._local_buckets.pop(expired_key, None)

            count, expires_at = self._local_buckets.get(key, (0, 0.0))
            if expires_at <= now:
                count = 0
                expires_at = now + self._window

            count += 1
            self._local_buckets[key] = (count, expires_at)

            reset_after = max(1, math.ceil(expires_at - now))
            remaining = max(0, self._limit - count)
            return RateLimitResult(
                allowed=count <= self._limit,
                limit=self._limit,
                remaining=remaining,
                reset_after=reset_after,
                reset_epoch=int(expires_at),
            )


def extract_rate_limit_subject(request: Request) -> str:
    """Resolve rate-limit key from X-RapidAPI-User header, falling back to client IP."""
    rapidapi_user = request.headers.get(RAPIDAPI_USER_HEADER)
    if rapidapi_user:
        cleaned_user = sanitize_text(rapidapi_user, max_length=128)
        if cleaned_user:
            return f"user:{cleaned_user.lower()}"

    forwarded_for = request.headers.get("X-Forwarded-For")
    if forwarded_for:
        first_hop = sanitize_text(forwarded_for.split(",")[0], max_length=64)
        if first_hop:
            return f"ip:{first_hop}"

    client_host = request.client.host if request.client and request.client.host else "unknown"
    return f"ip:{client_host}"


async def enforce_rate_limit(request: Request, response: Response) -> None:
    """FastAPI dependency enforcing per-user rate limiting and setting X-RateLimit-* headers."""
    rate_limiter: RateLimiter | None = getattr(request.app.state, "rate_limiter", None)
    if rate_limiter is None:
        settings: Settings = getattr(request.app.state, "settings", None) or get_settings()
        redis_client = getattr(request.app.state, "redis", None)
        rate_limiter = RateLimiter(redis_client, limit_per_min=settings.RATE_LIMIT_PER_MIN)
        request.app.state.rate_limiter = rate_limiter

    subject = extract_rate_limit_subject(request)
    result = await rate_limiter.check(subject)

    if not result.allowed:
        raise HTTPException(
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            detail={
                "error": "RATE_LIMIT_EXCEEDED",
                "message": f"Rate limit of {result.limit} requests per minute exceeded. Retry after {result.reset_after} seconds.",
            },
            headers=result.as_headers(include_retry_after=True),
        )

    for header_name, header_value in result.as_headers().items():
        response.headers[header_name] = header_value
