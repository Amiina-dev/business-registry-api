from __future__ import annotations

import math
import time
from typing import Any

import httpx
import pytest
from pydantic import ValidationError
from redis.exceptions import ConnectionError as RedisConnectionError

from app.adapters.ng_cac import NigeriaCACAdapter
from app.core.config import Settings
from app.main import create_app


class FakeAsyncRedis:
    """In-memory async Redis double supporting GET, SET, PING, and the rate-limit Lua eval."""

    def __init__(self) -> None:
        self._store: dict[str, tuple[str, float | None]] = {}
        self._counters: dict[str, tuple[int, float]] = {}

    async def ping(self) -> bool:
        return True

    async def get(self, key: str) -> str | None:
        item = self._store.get(key)
        if item is None:
            return None
        value, expires_at = item
        if expires_at is not None and time.time() >= expires_at:
            self._store.pop(key, None)
            return None
        return value

    async def set(self, key: str, value: str, ex: int | None = None) -> bool:
        expires_at = (time.time() + ex) if ex is not None else None
        self._store[key] = (value, expires_at)
        return True

    async def eval(self, script: str, numkeys: int, key: str, window: int) -> list[int]:
        now = time.time()
        count, expires_at = self._counters.get(key, (0, 0.0))
        if expires_at <= now:
            count = 0
            expires_at = now + int(window)
        count += 1
        self._counters[key] = (count, expires_at)
        ttl = max(1, math.ceil(expires_at - now))
        return [count, ttl]

    async def aclose(self) -> None:
        return None


class FailingAsyncRedis:
    """Async Redis double that simulates a Redis outage for graceful degradation tests."""

    async def ping(self) -> bool:
        raise RedisConnectionError("Redis connection refused")

    async def get(self, key: str) -> Any:
        raise RedisConnectionError("Redis connection refused")

    async def set(self, key: str, value: str, ex: int | None = None) -> bool:
        raise RedisConnectionError("Redis connection refused")

    async def eval(self, script: str, numkeys: int, key: str, window: int) -> list[int]:
        raise RedisConnectionError("Redis connection refused")

    async def aclose(self) -> None:
        return None


def _build_test_settings(**overrides: Any) -> Settings:
    defaults: dict[str, Any] = {
        "ENV": "production",
        "RAPIDAPI_PROXY_SECRET": "test-rapidapi-secret-value",
        "REDIS_URL": "redis://localhost:6379/0",
        "CACHE_TTL_SECONDS": 300,
        "RATE_LIMIT_PER_MIN": 20,
        "REQUEST_TIMEOUT_SECONDS": 5.0,
        "MAX_CONCURRENT_SCRAPES": 2,
        "ALLOWED_REGIONS": ["NG"],
        "MOCK_MODE": True,
    }
    defaults.update(overrides)
    return Settings(**defaults)


@pytest.mark.asyncio
async def test_healthz_bypasses_proxy_secret_and_reports_ok() -> None:
    fake_redis = FakeAsyncRedis()
    app = create_app(_build_test_settings(), redis_client=fake_redis)

    async with app.router.lifespan_context(app):
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
            resp = await client.get("/healthz")

    assert resp.status_code == 200
    body = resp.json()
    assert body["status"] == "ok"
    assert body["redis"] == "connected"
    assert body["browser"] == "mock"
    assert body["mock_mode"] is True
    assert body["allowed_regions"] == ["NG"]
    # CORS must remain disabled for direct browser callers.
    assert "access-control-allow-origin" not in resp.headers


@pytest.mark.asyncio
async def test_production_fails_fast_when_proxy_secret_is_empty() -> None:
    with pytest.raises(ValidationError, match="RAPIDAPI_PROXY_SECRET"):
        Settings(ENV="production", RAPIDAPI_PROXY_SECRET="", MOCK_MODE=True)


@pytest.mark.asyncio
async def test_missing_and_invalid_proxy_secret_rejected_in_production() -> None:
    fake_redis = FakeAsyncRedis()
    app = create_app(_build_test_settings(), redis_client=fake_redis)

    async with app.router.lifespan_context(app):
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
            # Missing header -> 401
            missing_resp = await client.post(
                "/v1/lookup/company",
                json={"region": "NG", "company_name": "Paystack"},
            )
            assert missing_resp.status_code == 401
            assert missing_resp.json()["error"] == "MISSING_PROXY_SECRET"

            # Invalid secret -> 403
            invalid_resp = await client.post(
                "/v1/lookup/company",
                headers={"X-RapidAPI-Proxy-Secret": "wrong-secret"},
                json={"region": "NG", "company_name": "Paystack"},
            )
            assert invalid_resp.status_code == 403
            assert invalid_resp.json()["error"] == "INVALID_PROXY_SECRET"

            # Missing on /v1/regions -> 401
            regions_missing = await client.get("/v1/regions")
            assert regions_missing.status_code == 401


@pytest.mark.asyncio
async def test_valid_lookup_with_mock_mode_and_cache_miss_then_hit() -> None:
    fake_redis = FakeAsyncRedis()
    secret = "test-rapidapi-secret-value"
    app = create_app(_build_test_settings(RAPIDAPI_PROXY_SECRET=secret), redis_client=fake_redis)
    headers = {
        "X-RapidAPI-Proxy-Secret": secret,
        "X-RapidAPI-User": "alice-enterprise",
    }

    async with app.router.lifespan_context(app):
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
            # First request: cache miss
            resp_miss = await client.post(
                "/v1/lookup/company",
                headers=headers,
                json={"region": "NG", "registration_number": "RC-1334432"},
            )
            assert resp_miss.status_code == 200
            data_miss = resp_miss.json()
            assert data_miss["source_region"] == "NG"
            assert data_miss["query_type"] == "registration_number"
            assert data_miss["cached"] is False
            assert data_miss["confidence"] >= 0.9
            assert data_miss["total_results"] == 1
            assert data_miss["results"][0]["legal_name"] == "PAYSTACK PAYMENTS LIMITED"
            assert data_miss["results"][0]["compliance"]["status"] == "ACTIVE"
            assert data_miss["results"][0]["compliance"]["tax_id"] == "TIN-20161334432-0001"
            assert "X-RateLimit-Limit" in resp_miss.headers
            assert "X-RateLimit-Remaining" in resp_miss.headers

            # Second identical request: cache hit
            resp_hit = await client.post(
                "/v1/lookup/company",
                headers=headers,
                json={"region": "ng", "registration_number": "  RC-1334432\x00\n "},
            )
            assert resp_hit.status_code == 200
            data_hit = resp_hit.json()
            assert data_hit["cached"] is True
            assert data_hit["fetched_at"] == data_miss["fetched_at"]
            assert data_hit["results"] == data_miss["results"]

            # Company name lookup + tax ID lookup
            name_resp = await client.post(
                "/v1/lookup/company",
                headers=headers,
                json={"region": "NG", "company_name": "Flutterwave"},
            )
            assert name_resp.status_code == 200
            assert name_resp.json()["results"][0]["registration_number"] == "RC-1347956"

            tin_resp = await client.post(
                "/v1/lookup/company",
                headers=headers,
                json={"region": "NG", "tax_id": "TIN-19920208767-0001"},
            )
            assert tin_resp.status_code == 200
            assert tin_resp.json()["results"][0]["legal_name"] == "DANGOTE CEMENT PLC"


@pytest.mark.asyncio
async def test_unsupported_region_returns_400() -> None:
    fake_redis = FakeAsyncRedis()
    secret = "test-rapidapi-secret-value"
    app = create_app(_build_test_settings(RAPIDAPI_PROXY_SECRET=secret), redis_client=fake_redis)
    headers = {
        "X-RapidAPI-Proxy-Secret": secret,
        "X-RapidAPI-User": "bob-user",
    }

    async with app.router.lifespan_context(app):
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
            resp = await client.post(
                "/v1/lookup/company",
                headers=headers,
                json={"region": "XX", "company_name": "Acme Corp"},
            )

    assert resp.status_code == 400
    body = resp.json()
    assert body["error"] == "UNSUPPORTED_REGION"
    assert body["details"]["allowed_regions"] == ["NG"]


@pytest.mark.asyncio
async def test_rate_limit_returns_429_with_retry_after_and_headers() -> None:
    fake_redis = FakeAsyncRedis()
    secret = "test-rapidapi-secret-value"
    app = create_app(
        _build_test_settings(RAPIDAPI_PROXY_SECRET=secret, RATE_LIMIT_PER_MIN=2),
        redis_client=fake_redis,
    )
    user_a_headers = {
        "X-RapidAPI-Proxy-Secret": secret,
        "X-RapidAPI-User": "rate-limited-user",
    }
    user_b_headers = {
        "X-RapidAPI-Proxy-Secret": secret,
        "X-RapidAPI-User": "other-user",
    }

    async with app.router.lifespan_context(app):
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
            r1 = await client.get("/v1/regions", headers=user_a_headers)
            r2 = await client.get("/v1/regions", headers=user_a_headers)
            r3 = await client.get("/v1/regions", headers=user_a_headers)
            # Separate user should still have their own quota bucket
            r_other = await client.get("/v1/regions", headers=user_b_headers)

    assert r1.status_code == 200
    assert r1.headers["X-RateLimit-Limit"] == "2"
    assert r1.headers["X-RateLimit-Remaining"] == "1"

    assert r2.status_code == 200
    assert r2.headers["X-RateLimit-Remaining"] == "0"

    assert r3.status_code == 429
    assert r3.json()["error"] == "RATE_LIMIT_EXCEEDED"
    assert int(r3.headers["Retry-After"]) >= 1
    assert r3.headers["X-RateLimit-Limit"] == "2"
    assert r3.headers["X-RateLimit-Remaining"] == "0"
    assert "X-RateLimit-Reset" in r3.headers

    assert r_other.status_code == 200


@pytest.mark.asyncio
async def test_redis_outage_gracefully_degrades() -> None:
    secret = "test-rapidapi-secret-value"
    app = create_app(
        _build_test_settings(RAPIDAPI_PROXY_SECRET=secret),
        redis_client=FailingAsyncRedis(),
    )
    headers = {"X-RapidAPI-Proxy-Secret": secret}

    async with app.router.lifespan_context(app):
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
            health = await client.get("/healthz")
            assert health.status_code == 200
            assert health.json()["status"] == "degraded"
            assert health.json()["redis"] == "unavailable"

            lookup = await client.post(
                "/v1/lookup/company",
                headers=headers,
                json={"region": "NG", "company_name": "Paystack Payments Limited"},
            )
            assert lookup.status_code == 200
            assert lookup.json()["cached"] is False
            assert lookup.json()["total_results"] == 1


@pytest.mark.asyncio
async def test_regions_endpoint_and_openapi_schema_ready_for_rapidapi() -> None:
    fake_redis = FakeAsyncRedis()
    secret = "test-rapidapi-secret-value"
    app = create_app(_build_test_settings(RAPIDAPI_PROXY_SECRET=secret), redis_client=fake_redis)

    async with app.router.lifespan_context(app):
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
            regions_resp = await client.get(
                "/v1/regions",
                headers={"X-RapidAPI-Proxy-Secret": secret},
            )
            assert regions_resp.status_code == 200
            regions = regions_resp.json()["regions"]
            assert len(regions) == 1
            assert regions[0]["code"] == "NG"

            openapi_resp = await client.get("/openapi.json")
            assert openapi_resp.status_code == 200
            schema = openapi_resp.json()
            lookup_op = schema["paths"]["/v1/lookup/company"]["post"]
            for code in ("400", "401", "403", "429", "502", "504"):
                assert code in lookup_op["responses"]


@pytest.mark.asyncio
async def test_ng_adapter_html_parser_normalizes_messy_portal_markup() -> None:
    import asyncio

    async with httpx.AsyncClient() as http_client:
        adapter = NigeriaCACAdapter(
            http_client=http_client,
            browser=None,
            semaphore=asyncio.Semaphore(1),
            timeout_seconds=5.0,
            mock_mode=False,
        )
        sample_html = """
        <html><body>
          <table>
            <tbody>
              <tr>
                <td>  ACME WEST AFRICA LIMITED </td>
                <td>RC-998877</td>
                <td>Struck Off</td>
                <td>14 Marina Road, Lagos</td>
              </tr>
            </tbody>
          </table>
        </body></html>
        """
        records = adapter._parse_cac_html(sample_html)
    assert len(records) == 1
    assert records[0].legal_name == "ACME WEST AFRICA LIMITED"
    assert records[0].registration_number == "RC-998877"
    assert records[0].compliance.status == "DISSOLVED"
    assert records[0].raw_status == "Struck Off"


@pytest.mark.asyncio
async def test_input_sanitization_rejects_extra_fields_and_excessive_length() -> None:
    fake_redis = FakeAsyncRedis()
    secret = "test-rapidapi-secret-value"
    app = create_app(_build_test_settings(RAPIDAPI_PROXY_SECRET=secret), redis_client=fake_redis)
    headers = {"X-RapidAPI-Proxy-Secret": secret}

    async with app.router.lifespan_context(app):
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
            # Arbitrary user-supplied URL field must be rejected (extra="forbid")
            ssrf_attempt = await client.post(
                "/v1/lookup/company",
                headers=headers,
                json={
                    "region": "NG",
                    "company_name": "Paystack",
                    "target_url": "http://169.254.169.254/latest/meta-data/",
                },
            )
            assert ssrf_attempt.status_code == 400
            assert ssrf_attempt.json()["error"] == "VALIDATION_ERROR"

            # Over-length query rejected
            too_long = await client.post(
                "/v1/lookup/company",
                headers=headers,
                json={"region": "NG", "company_name": "A" * 250},
            )
            assert too_long.status_code == 400
            assert too_long.json()["error"] == "VALIDATION_ERROR"

            # Only control chars becomes empty -> rejected
            ctrl_only = await client.post(
                "/v1/lookup/company",
                headers=headers,
                json={"region": "NG", "company_name": "\x00\x07\x1f\r\n"},
            )
            assert ctrl_only.status_code == 400
            assert ctrl_only.json()["error"] == "VALIDATION_ERROR"


@pytest.mark.asyncio
async def test_rate_limit_falls_back_to_client_ip_without_rapidapi_user_header() -> None:
    fake_redis = FakeAsyncRedis()
    secret = "test-rapidapi-secret-value"
    app = create_app(
        _build_test_settings(RAPIDAPI_PROXY_SECRET=secret, RATE_LIMIT_PER_MIN=1),
        redis_client=fake_redis,
    )
    headers = {"X-RapidAPI-Proxy-Secret": secret, "X-Forwarded-For": "203.0.113.42"}

    async with app.router.lifespan_context(app):
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
            first = await client.get("/v1/regions", headers=headers)
            second = await client.get("/v1/regions", headers=headers)

    assert first.status_code == 200
    assert second.status_code == 429
    assert int(second.headers["Retry-After"]) >= 1


@pytest.mark.asyncio
async def test_adapter_ssrf_guard_and_timeout_mapping() -> None:
    import asyncio

    from app.adapters.base import UpstreamTimeoutError, UpstreamUnavailableError

    async with httpx.AsyncClient() as http_client:
        adapter = NigeriaCACAdapter(
            http_client=http_client,
            browser=None,
            semaphore=asyncio.Semaphore(1),
            timeout_seconds=0.05,
            mock_mode=False,
        )

        # Defense-in-depth SSRF host check
        with pytest.raises(UpstreamUnavailableError):
            adapter._validate_outbound_url("http://169.254.169.254/latest/meta-data/")

        with pytest.raises(UpstreamUnavailableError):
            adapter._validate_outbound_url("https://evil.example.com/search")

        # Timeout enforcement via asyncio.wait_for
        async def _slow_coro() -> None:
            await asyncio.sleep(0.5)

        with pytest.raises(UpstreamTimeoutError) as exc_info:
            await adapter._run_with_timeout(_slow_coro(), operation="test_slow")
        assert exc_info.value.status_code == 504
        assert exc_info.value.error_code == "UPSTREAM_TIMEOUT"

