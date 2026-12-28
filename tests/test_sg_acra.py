from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlparse

import httpx
import pytest

from app.adapters.base import UpstreamParseError, UpstreamTimeoutError, UpstreamUnavailableError
from app.adapters.sg_acra import (
    SG_ACRA_CACHE_TTL_SECONDS,
    SG_ACRA_RESOURCE_ID,
    SG_ACRA_SOURCE_NAME,
    SingaporeACRAAdapter,
    is_valid_uen,
    normalize_sg_token,
)
from app.core.config import Settings
from app.main import create_app
from app.models.schemas import CoverageLevel
from tests.test_api import FakeAsyncRedis

PROJECT_ROOT = Path(__file__).resolve().parents[1]
PROXY_SECRET = "sg-test-rapidapi-proxy-secret-123456"


class RecordingAsyncRedis(FakeAsyncRedis):
    """FakeAsyncRedis subclass that records TTL arguments passed to SET."""

    def __init__(self) -> None:
        super().__init__()
        self.recorded_ttls: list[int | None] = []

    async def set(self, key: str, value: str, ex: int | None = None) -> bool:
        self.recorded_ttls.append(ex)
        return await super().set(key, value, ex=ex)


def test_sg_uen_normalization_and_regex_detection() -> None:
    assert normalize_sg_token(" 2012-01936-c ") == "201201936C"
    assert is_valid_uen("201201936C") is True   # 9 digits + letter (Local Company)
    assert is_valid_uen("53123456A") is True    # 8 digits + letter (Business)
    assert is_valid_uen("T19LL1234A") is True   # T/S/R + 2 digits + 2 letters + 4 digits + letter
    assert is_valid_uen("S98SS0012B") is True
    assert is_valid_uen("R01FC0001Z") is True
    assert is_valid_uen("GRAB") is False
    assert is_valid_uen("12345") is False


@pytest.mark.asyncio
async def test_sg_exact_uen_lookup_via_mocked_httpx() -> None:
    captured: dict[str, Any] = {}

    def _handler(request: httpx.Request) -> httpx.Response:
        parsed = urlparse(str(request.url))
        qs = parse_qs(parsed.query)
        captured["path"] = parsed.path
        captured["params"] = qs
        captured["headers"] = dict(request.headers)
        return httpx.Response(
            200,
            json={
                "success": True,
                "result": {
                    "records": [
                        {
                            "uen": "201201936C",
                            "entity_name": "GRABTAXI HOLDINGS PTE. LTD.",
                            "entity_type": "LP",
                            "entity_type_description": "Local Company",
                            "entity_status_description": "Live Company",
                            "registration_incorporation_date": "2012-01-25",
                            "issuance_agency_desc": "ACRA",
                            "reg_street_name": "ONE-NORTH CRESCENT",
                            "reg_postal_code": "138539",
                        }
                    ]
                },
            },
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(_handler)) as http_client:
        adapter = SingaporeACRAAdapter(
            http_client=http_client,
            semaphore=asyncio.Semaphore(2),
            timeout_seconds=15.0,
            mock_mode=False,
        )
        # Verify timeout is clamped to 10 seconds
        assert adapter.timeout_seconds == 10.0
        result = await adapter.lookup_by_reg_number(" 2012-01936-c ")

    assert captured["path"] == "/api/action/datastore_search"
    assert captured["params"]["resource_id"] == [SG_ACRA_RESOURCE_ID]
    assert json.loads(captured["params"]["filters"][0]) == {"uen": "201201936C"}
    assert captured["params"]["limit"] == ["1"]
    assert "q" not in captured["params"]
    assert "x-api-key" not in captured["headers"]

    assert len(result.records) == 1
    rec = result.records[0]
    assert rec.registration_number == "201201936C"
    assert rec.identifiers["uen"] == "201201936C"
    assert rec.legal_name == "GRABTAXI HOLDINGS PTE. LTD."
    assert rec.entity_type == "Local Company"
    assert rec.raw_status == "Live Company"
    assert rec.compliance.status == "ACTIVE"
    assert rec.registration_date == "2012-01-25"
    assert rec.issuance_agency == "ACRA"
    assert rec.source_registry == SG_ACRA_SOURCE_NAME
    assert rec.country_code == "SG"
    assert rec.jurisdiction_code == "SG"
    assert result.confidence == 0.99


@pytest.mark.asyncio
async def test_sg_name_keyword_search_clamps_limit_and_attaches_optional_api_key() -> None:
    captured: dict[str, Any] = {}
    sg_api_key = "datagovsg-optional-secret-key-777"

    def _handler(request: httpx.Request) -> httpx.Response:
        parsed = urlparse(str(request.url))
        captured["params"] = parse_qs(parsed.query)
        captured["x_api_key"] = request.headers.get("x-api-key")
        return httpx.Response(
            200,
            json={
                "success": True,
                "result": {
                    "records": [
                        {
                            "uen": "201201936C",
                            "entity_name": "GRABTAXI HOLDINGS PTE. LTD.",
                            "entity_type": "LP",
                            "entity_type_description": "Local Company",
                            "entity_status_description": "Live Company",
                            "registration_incorporation_date": "2012-01-25",
                            "issuance_agency_desc": "ACRA",
                        },
                        {
                            "uen": "201627808K",
                            "entity_name": "GRAB HOLDINGS PTE. LTD.",
                            "entity_type": "LOCAL_COMPANY_FALLBACK",
                            "entity_type_description": "",
                            "entity_status_description": "Struck Off",
                            "registration_incorporation_date": "2016-10-12",
                            "issuance_agency_desc": "ACRA",
                        },
                    ]
                },
            },
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(_handler)) as http_client:
        adapter = SingaporeACRAAdapter(
            http_client=http_client,
            mock_mode=False,
            api_key=sg_api_key,
        )
        # Passing limit=50 must be clamped to 20
        result = await adapter.search_by_name("  GRAB  ", limit=50)

    assert captured["params"]["resource_id"] == [SG_ACRA_RESOURCE_ID]
    assert captured["params"]["q"] == ["GRAB"]
    assert captured["params"]["limit"] == ["20"]
    assert "filters" not in captured["params"]
    assert captured["x_api_key"] == sg_api_key

    assert len(result.records) == 2
    assert result.records[0].entity_type == "Local Company"
    assert result.records[1].entity_type == "LOCAL_COMPANY_FALLBACK"
    assert result.records[1].compliance.status == "DISSOLVED"


@pytest.mark.asyncio
async def test_sg_empty_result_handling() -> None:
    def _handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"success": True, "result": {"records": []}})

    async with httpx.AsyncClient(transport=httpx.MockTransport(_handler)) as http_client:
        adapter = SingaporeACRAAdapter(http_client=http_client, mock_mode=False)
        result = await adapter.lookup_by_reg_number("209999999Z")

    assert result.records == []
    assert result.confidence == 0.0
    assert result.jurisdiction_code == "SG"


@pytest.mark.asyncio
async def test_sg_upstream_http_errors_and_timeouts() -> None:
    # 1. HTTP 500 -> 502 UpstreamUnavailableError
    def _500_handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(500, json={"error": "internal"})

    async with httpx.AsyncClient(transport=httpx.MockTransport(_500_handler)) as http_client:
        adapter = SingaporeACRAAdapter(http_client=http_client, mock_mode=False)
        with pytest.raises(UpstreamUnavailableError) as exc_500:
            await adapter.search_by_name("GRAB")
    assert exc_500.value.status_code == 502

    # 2. HTTP 200 with success=false -> 502 UpstreamUnavailableError
    def _unsuccessful_handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"success": False, "error": {"message": "Not found"}})

    async with httpx.AsyncClient(transport=httpx.MockTransport(_unsuccessful_handler)) as http_client:
        adapter = SingaporeACRAAdapter(http_client=http_client, mock_mode=False)
        with pytest.raises(UpstreamUnavailableError) as exc_unsuc:
            await adapter.lookup_by_reg_number("201201936C")
    assert exc_unsuc.value.status_code == 502

    # 3. Malformed JSON -> 502 UpstreamParseError
    def _bad_json_handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, text="<html>not json</html>")

    async with httpx.AsyncClient(transport=httpx.MockTransport(_bad_json_handler)) as http_client:
        adapter = SingaporeACRAAdapter(http_client=http_client, mock_mode=False)
        with pytest.raises(UpstreamParseError) as exc_parse:
            await adapter.lookup_by_reg_number("201201936C")
    assert exc_parse.value.status_code == 502

    # 4. ReadTimeout -> 504 UpstreamTimeoutError
    def _timeout_handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ReadTimeout("Simulated data.gov.sg timeout")

    async with httpx.AsyncClient(transport=httpx.MockTransport(_timeout_handler)) as http_client:
        adapter = SingaporeACRAAdapter(http_client=http_client, mock_mode=False)
        with pytest.raises(UpstreamTimeoutError) as exc_to:
            await adapter.lookup_by_reg_number("201201936C")
    assert exc_to.value.status_code == 504


@pytest.mark.asyncio
async def test_sg_api_route_caches_for_24_hours_and_exposes_version_1_2_0() -> None:
    redis = RecordingAsyncRedis()
    settings = Settings(
        ENV="production",
        RAPIDAPI_PROXY_SECRET=PROXY_SECRET,
        ALLOWED_REGIONS=["NG", "GB", "US", "EU", "SG"],
        CACHE_TTL_SECONDS=900,
        MOCK_MODE=True,
    )
    app = create_app(settings, redis_client=redis)
    headers = {"X-RapidAPI-Proxy-Secret": PROXY_SECRET, "X-RapidAPI-User": "sg-tester"}

    async with app.router.lifespan_context(app):
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
            # Verify /v1/regions includes SG with open_data_basic
            regions_resp = await client.get("/v1/regions", headers=headers)
            assert regions_resp.status_code == 200
            regions_map = {r["code"]: r for r in regions_resp.json()["regions"]}
            assert "SG" in regions_map
            assert regions_map["SG"]["coverage_level"] == CoverageLevel.OPEN_DATA_BASIC.value

            # First lookup: cache miss, stored with 24-hour (86400s) TTL
            first = await client.post(
                "/v1/lookup/company",
                headers=headers,
                json={"region": "SG", "registration_number": "201201936C"},
            )
            assert first.status_code == 200
            body = first.json()
            assert body["source_region"] == "SG"
            assert body["coverage_level"] == "open_data_basic"
            assert body["cached"] is False
            assert body["results"][0]["legal_name"] == "GRABTAXI HOLDINGS PTE. LTD."
            assert body["results"][0]["issuance_agency"] == "ACRA"
            assert body["results"][0]["source_registry"] == SG_ACRA_SOURCE_NAME
            assert redis.recorded_ttls == [SG_ACRA_CACHE_TTL_SECONDS]

            # Repeat lookup: cache hit
            second = await client.post(
                "/v1/lookup/company",
                headers=headers,
                json={"region": "SG", "registration_number": "201201936C"},
            )
            assert second.status_code == 200
            assert second.json()["cached"] is True

            # Verify OpenAPI version bumped to 1.2.0 and includes SG
            openapi = (await client.get("/openapi.json")).json()
            assert openapi["info"]["version"] == "1.2.0"
            assert "SG" in openapi["info"]["description"]

    # Exported openapi.json at repo root matches 1.2.0
    exported = json.loads((PROJECT_ROOT / "openapi.json").read_text(encoding="utf-8"))
    assert exported["info"]["version"] == "1.2.0"
    assert "SG" in exported["info"]["description"]


@pytest.mark.asyncio
async def test_sg_env_api_key_auto_loaded_and_redacted_on_403(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from scripts.verify_env import verify_environment

    secret_key = "dgsg_live_test_key_998877665544"
    monkeypatch.setenv("DATA_GOV_SG_API_KEY", secret_key)

    seen_headers: list[str | None] = []

    def _forbidden_handler(request: httpx.Request) -> httpx.Response:
        seen_headers.append(request.headers.get("x-api-key"))
        return httpx.Response(403, text=f"Invalid key {secret_key}")

    async with httpx.AsyncClient(transport=httpx.MockTransport(_forbidden_handler)) as http_client:
        adapter = SingaporeACRAAdapter(http_client=http_client, mock_mode=False)
        with pytest.raises(UpstreamUnavailableError) as exc_info:
            await adapter.lookup_by_reg_number("201201936C")

    assert seen_headers == [secret_key]
    assert exc_info.value.status_code == 502
    assert secret_key not in exc_info.value.message
    assert secret_key not in str(exc_info.value.details)

    # verify_env rejects weak placeholder DATA_GOV_SG_API_KEY but allows blank or strong key
    base_prod = {
        "ENV": "production",
        "RAPIDAPI_PROXY_SECRET": "RbrclProdProxySecret_9f8e7d6c5b4a3210!",
        "COMPANIES_HOUSE_API_KEY": "CH_Live_ApiKey_88442211aabbccdd",
        "REDIS_URL": "rediss://default:RedisPass_9988!@redis.prod.internal:6380/0",
        "REDIS_OPTIONAL": "true",
        "CACHE_TTL_SECONDS": "900",
        "ALLOWED_REGIONS": "NG,GB,US,EU,SG",
        "SEC_USER_AGENT": "RegionalBusinessRegistryAPI/1.2 (ops@rbrcl-api.io)",
        "MOCK_MODE": "false",
    }
    assert verify_environment(base_prod) == []
    assert verify_environment({**base_prod, "DATA_GOV_SG_API_KEY": secret_key}) == []
    weak_errs = verify_environment({**base_prod, "DATA_GOV_SG_API_KEY": "placeholder-key"})
    assert any("DATA_GOV_SG_API_KEY" in err for err in weak_errs)

