from __future__ import annotations

import asyncio
import json
import logging
from pathlib import Path
from typing import Any

import httpx
import pytest
from pydantic import ValidationError
from redis.exceptions import ConnectionError as RedisConnectionError

from app.adapters.base import AdapterError
from app.adapters.gb_companies_house import UKCompaniesHouseAdapter
from app.core.config import Settings
from app.core.security import SecretRedactingFilter, redact_payload, redact_secrets
from app.main import create_app
from app.models.schemas import DEFAULT_DISCLAIMER
from scripts.verify_env import verify_environment
from tests.test_api import FakeAsyncRedis

PROJECT_ROOT = Path(__file__).resolve().parents[1]
PROD_PROXY_SECRET = "RbrclProdProxySecret_9f8e7d6c5b4a3210!"
PROD_CH_KEY = "CH_Live_ApiKey_88442211aabbccdd"
PROD_REDIS_PASS = "RedisUltraSecretPass_7733!"
PROD_REDIS_URL = f"rediss://default:{PROD_REDIS_PASS}@redis.prod.internal:6380/0"


class CredentialLeakingRedis:
    """Simulates a Redis outage whose exception message embeds raw Redis credentials."""

    async def ping(self) -> bool:
        raise RedisConnectionError(f"Error connecting to {PROD_REDIS_URL}")

    async def get(self, key: str) -> Any:
        raise RedisConnectionError(f"GET failed for {PROD_REDIS_URL}")

    async def set(self, key: str, value: str, ex: int | None = None) -> bool:
        raise RedisConnectionError(f"SET failed for {PROD_REDIS_URL}")

    async def eval(self, script: str, numkeys: int, key: str, window: int) -> list[int]:
        raise RedisConnectionError(f"EVAL failed for {PROD_REDIS_URL}")

    async def aclose(self) -> None:
        return None


def _prod_settings(**overrides: Any) -> Settings:
    defaults: dict[str, Any] = {
        "ENV": "production",
        "RAPIDAPI_PROXY_SECRET": PROD_PROXY_SECRET,
        "COMPANIES_HOUSE_API_KEY": PROD_CH_KEY,
        "REDIS_URL": PROD_REDIS_URL,
        "REDIS_OPTIONAL": True,
        "CACHE_TTL_SECONDS": 900,
        "RATE_LIMIT_PER_MIN": 50,
        "REQUEST_TIMEOUT_SECONDS": 5.0,
        "MAX_CONCURRENT_SCRAPES": 2,
        "ALLOWED_REGIONS": ["NG", "GB", "US", "EU"],
        "SEC_USER_AGENT": "RegionalBusinessRegistryAPI/1.1 (ops@rbrcl-api.io)",
        "MOCK_MODE": True,
    }
    defaults.update(overrides)
    return Settings(**defaults)


@pytest.mark.asyncio
async def test_proxy_secret_enforced_on_v1_and_bypassed_only_on_healthz() -> None:
    app = create_app(_prod_settings(), redis_client=FakeAsyncRedis())

    async with app.router.lifespan_context(app):
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
            # /healthz bypasses auth
            health = await client.get("/healthz")
            assert health.status_code == 200

            # /docs and /redoc disabled in production
            assert (await client.get("/docs")).status_code == 404
            assert (await client.get("/redoc")).status_code == 404

            # Missing secret on /v1/* -> 401
            assert (
                await client.post(
                    "/v1/lookup/company",
                    json={"region": "GB", "registration_number": "00048839"},
                )
            ).status_code == 401
            assert (await client.get("/v1/regions")).status_code == 401

            # Wrong secret on /v1/* -> 403
            bad = await client.post(
                "/v1/lookup/company",
                headers={"X-RapidAPI-Proxy-Secret": "wrong-secret"},
                json={"region": "GB", "registration_number": "00048839"},
            )
            assert bad.status_code == 403
            assert PROD_PROXY_SECRET not in bad.text

            # Correct secret -> 200
            ok = await client.get(
                "/v1/regions",
                headers={"X-RapidAPI-Proxy-Secret": PROD_PROXY_SECRET},
            )
            assert ok.status_code == 200


@pytest.mark.asyncio
async def test_redis_optional_true_bypasses_cache_and_redacts_logs(
    caplog: pytest.LogCaptureFixture,
) -> None:
    app = create_app(
        _prod_settings(REDIS_OPTIONAL=True),
        redis_client=CredentialLeakingRedis(),
    )
    caplog.set_level(logging.WARNING)

    async with app.router.lifespan_context(app):
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
            resp = await client.post(
                "/v1/lookup/company",
                headers={"X-RapidAPI-Proxy-Secret": PROD_PROXY_SECRET},
                json={"region": "GB", "registration_number": "00048839"},
            )

    assert resp.status_code == 200
    body = resp.json()
    assert body["cached"] is False
    assert body["results"][0]["legal_name"] == "BARCLAYS PLC"

    # Redis warning logged, but Redis password must NEVER appear in logs or response
    combined_logs = "\n".join(record.getMessage() for record in caplog.records)
    assert "bypassing cache" in combined_logs.lower()
    assert PROD_REDIS_PASS not in combined_logs
    assert PROD_REDIS_PASS not in resp.text


@pytest.mark.asyncio
async def test_redis_optional_false_returns_503_without_leaking_credentials() -> None:
    app = create_app(
        _prod_settings(REDIS_OPTIONAL=False),
        redis_client=CredentialLeakingRedis(),
    )

    async with app.router.lifespan_context(app):
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
            resp = await client.post(
                "/v1/lookup/company",
                headers={"X-RapidAPI-Proxy-Secret": PROD_PROXY_SECRET},
                json={"region": "GB", "registration_number": "00048839"},
            )

    assert resp.status_code == 503
    assert resp.json()["error"] == "CACHE_UNAVAILABLE"
    assert PROD_REDIS_PASS not in resp.text
    assert PROD_PROXY_SECRET not in resp.text
    assert PROD_CH_KEY not in resp.text


def test_secret_redaction_helper_and_logging_filter() -> None:
    secrets = (PROD_PROXY_SECRET, PROD_CH_KEY, PROD_REDIS_PASS)
    raw = (
        f"Failed calling {PROD_REDIS_URL} with X-RapidAPI-Proxy-Secret={PROD_PROXY_SECRET} "
        f"and api_key={PROD_CH_KEY} and Authorization: Basic Q0hfTGl2ZV9BcGlLZXk6"
    )
    redacted = redact_secrets(raw, secrets)
    assert PROD_PROXY_SECRET not in redacted
    assert PROD_CH_KEY not in redacted
    assert PROD_REDIS_PASS not in redacted
    assert "Q0hfTGl2ZV9BcGlLZXk6" not in redacted
    assert "[REDACTED]" in redacted

    payload = redact_payload(
        {"message": raw, "nested": [PROD_CH_KEY, {"url": PROD_REDIS_URL}]},
        secrets,
    )
    serialized = json.dumps(payload)
    assert PROD_PROXY_SECRET not in serialized
    assert PROD_CH_KEY not in serialized
    assert PROD_REDIS_PASS not in serialized

    # Verify logging filter scrubs LogRecord.msg and LogRecord.args
    filt = SecretRedactingFilter(secrets)
    rec = logging.LogRecord(
        name="test",
        level=logging.ERROR,
        pathname=__file__,
        lineno=1,
        msg="Upstream failed for %s using key %s",
        args=(PROD_REDIS_URL, PROD_CH_KEY),
        exc_info=None,
    )
    assert filt.filter(rec) is True
    rendered = rec.getMessage()
    assert PROD_REDIS_PASS not in rendered
    assert PROD_CH_KEY not in rendered


@pytest.mark.asyncio
async def test_error_handler_redacts_secrets_in_json_error_responses() -> None:
    app = create_app(_prod_settings(), redis_client=FakeAsyncRedis())

    @app.get("/_test_leaky_error")
    async def _leaky() -> None:
        raise AdapterError(
            f"Leaked {PROD_CH_KEY} and {PROD_PROXY_SECRET} and {PROD_REDIS_URL}",
            status_code=502,
            error_code="UPSTREAM_UNAVAILABLE",
            details={"raw": f"key={PROD_CH_KEY}", "redis": PROD_REDIS_URL},
        )

    async with app.router.lifespan_context(app):
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
            resp = await client.get("/_test_leaky_error")

    assert resp.status_code == 502
    assert PROD_CH_KEY not in resp.text
    assert PROD_PROXY_SECRET not in resp.text
    assert PROD_REDIS_PASS not in resp.text
    assert "[REDACTED]" in resp.text


@pytest.mark.asyncio
async def test_every_region_lookup_response_includes_coverage_level_and_disclaimer() -> None:
    app = create_app(_prod_settings(), redis_client=FakeAsyncRedis())
    headers = {"X-RapidAPI-Proxy-Secret": PROD_PROXY_SECRET}

    cases = [
        ({"region": "GB", "registration_number": "00048839"}, "full_registry"),
        ({"region": "US", "company_name": "Apple Inc."}, "public_filings_only"),
        ({"region": "EU", "tax_id": "DE811128135"}, "vat_and_entity_check"),
        ({"region": "NG", "registration_number": "RC-1334432"}, "registry_adapter_beta"),
    ]

    async with app.router.lifespan_context(app):
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
            for payload, expected_coverage in cases:
                resp = await client.post("/v1/lookup/company", headers=headers, json=payload)
                assert resp.status_code == 200
                body = resp.json()
                assert body["coverage_level"] == expected_coverage
                assert isinstance(body["warnings"], list)
                assert isinstance(body["source_urls"], list)
                assert len(body["source_urls"]) >= 1
                assert body["disclaimer"] == DEFAULT_DISCLAIMER
                assert "informational" in body["disclaimer"].lower()


def test_sec_user_agent_format_validation() -> None:
    with pytest.raises(ValidationError, match="SEC_USER_AGENT"):
        Settings(SEC_USER_AGENT="curl/8.0")

    with pytest.raises(ValidationError, match="SEC_USER_AGENT"):
        Settings(SEC_USER_AGENT="MyApp/1.0 no-email-here")

    valid = Settings(SEC_USER_AGENT="ComplianceLookup/1.1 (ops@company.co.uk)")
    assert valid.SEC_USER_AGENT == "ComplianceLookup/1.1 (ops@company.co.uk)"


@pytest.mark.asyncio
async def test_retry_backoff_applies_jitter_on_503(monkeypatch: pytest.MonkeyPatch) -> None:
    sleep_calls: list[float] = []

    async def _fake_sleep(seconds: float) -> None:
        sleep_calls.append(seconds)

    monkeypatch.setattr(asyncio, "sleep", _fake_sleep)
    monkeypatch.setattr("app.adapters.base.random.uniform", lambda a, b: b)

    attempts = {"n": 0}

    def _handler(request: httpx.Request) -> httpx.Response:
        attempts["n"] += 1
        if attempts["n"] < 3:
            return httpx.Response(503)
        return httpx.Response(
            200,
            json={
                "company_number": "00048839",
                "company_name": "BARCLAYS PLC",
                "company_status": "active",
                "type": "plc",
            },
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(_handler)) as client:
        adapter = UKCompaniesHouseAdapter(
            http_client=client,
            browser=None,
            semaphore=asyncio.Semaphore(1),
            timeout_seconds=10.0,
            mock_mode=False,
            api_key=PROD_CH_KEY,
            max_retries=2,
            backoff_base_seconds=0.2,
        )
        res = await adapter.lookup_by_reg_number("00048839")

    assert res.records[0].legal_name == "BARCLAYS PLC"
    assert len(sleep_calls) == 2
    # base*(2**0) + jitter = 0.2 + 0.1 = 0.3; base*(2**1) + jitter = 0.4 + 0.2 = 0.6
    assert sleep_calls[0] == pytest.approx(0.3, rel=0.05)
    assert sleep_calls[1] == pytest.approx(0.6, rel=0.05)


def test_verify_env_script_fails_on_weak_prod_and_passes_on_valid_prod() -> None:
    weak_env = {
        "ENV": "production",
        "RAPIDAPI_PROXY_SECRET": "dev-proxy-secret",
        "ALLOWED_REGIONS": "NG,GB,US,EU",
        "SEC_USER_AGENT": "RegionalBusinessRegistryAPI/1.1 (compliance-api@example.com)",
        "COMPANIES_HOUSE_API_KEY": "",
        "MOCK_MODE": "false",
    }
    failures = verify_environment(weak_env)
    assert len(failures) >= 3
    joined = "\n".join(failures)
    assert "RAPIDAPI_PROXY_SECRET" in joined
    assert "COMPANIES_HOUSE_API_KEY" in joined
    assert "SEC_USER_AGENT" in joined

    strong_env = {
        "ENV": "production",
        "RAPIDAPI_PROXY_SECRET": PROD_PROXY_SECRET,
        "COMPANIES_HOUSE_API_KEY": PROD_CH_KEY,
        "REDIS_URL": PROD_REDIS_URL,
        "REDIS_OPTIONAL": "true",
        "CACHE_TTL_SECONDS": "900",
        "RATE_LIMIT_PER_MIN": "60",
        "REQUEST_TIMEOUT_SECONDS": "15.0",
        "ALLOWED_REGIONS": "NG,GB,US,EU",
        "SEC_USER_AGENT": "RegionalBusinessRegistryAPI/1.1 (ops@rbrcl-api.io)",
        "GLEIF_BASE_URL": "https://api.gleif.org/api/v1",
        "VIES_BASE_URL": "https://ec.europa.eu/taxation_customs/vies/rest-api",
        "MOCK_MODE": "false",
    }
    assert verify_environment(strong_env) == []


def test_exported_openapi_json_contains_all_regions_examples_and_disclaimer() -> None:
    openapi_path = PROJECT_ROOT / "openapi.json"
    assert openapi_path.is_file(), "openapi.json must be exported at project root"

    schema = json.loads(openapi_path.read_text(encoding="utf-8"))
    lookup_post = schema["paths"]["/v1/lookup/company"]["post"]
    req_examples = lookup_post["requestBody"]["content"]["application/json"]["examples"]
    assert {"gb_company_number", "us_sec_gleif_name", "eu_vies_vat", "ng_cac_rc"}.issubset(
        req_examples.keys()
    )
    for code in ("400", "401", "403", "429", "502", "504"):
        assert code in lookup_post["responses"]

    lookup_resp_props = schema["components"]["schemas"]["LookupResponse"]["properties"]
    for required_field in ("coverage_level", "warnings", "source_urls", "disclaimer"):
        assert required_field in lookup_resp_props
