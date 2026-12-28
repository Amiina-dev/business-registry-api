from __future__ import annotations

import asyncio
import base64
from typing import Any

import httpx
import pytest

from app.adapters.base import UpstreamTimeoutError, UpstreamUnavailableError
from app.adapters.eu_vies_gleif import EUViesGleifAdapter
from app.adapters.gb_companies_house import UKCompaniesHouseAdapter
from app.adapters.us_sec_gleif import USSecGleifAdapter
from app.core.config import Settings
from app.main import create_app
from app.models.schemas import CoverageLevel
from app.services.cache import CacheService
from tests.test_api import FakeAsyncRedis

PROXY_SECRET = "multi-region-rapidapi-secret"


def _multi_region_settings(**overrides: Any) -> Settings:
    defaults: dict[str, Any] = {
        "ENV": "production",
        "RAPIDAPI_PROXY_SECRET": PROXY_SECRET,
        "REDIS_URL": "redis://localhost:6379/0",
        "CACHE_TTL_SECONDS": 300,
        "RATE_LIMIT_PER_MIN": 50,
        "REQUEST_TIMEOUT_SECONDS": 5.0,
        "MAX_CONCURRENT_SCRAPES": 2,
        "ALLOWED_REGIONS": ["NG", "GB", "US", "EU"],
        "COMPANIES_HOUSE_API_KEY": "ch-super-secret-live-key-999",
        "SEC_USER_AGENT": "RegionalBusinessRegistryAPI/1.1 (compliance-test@example.com)",
        "GLEIF_BASE_URL": "https://api.gleif.org/api/v1",
        "VIES_BASE_URL": "https://ec.europa.eu/taxation_customs/vies/rest-api",
        "MOCK_MODE": True,
    }
    defaults.update(overrides)
    return Settings(**defaults)


def _auth_headers(user: str = "multi-region-tester") -> dict[str, str]:
    return {
        "X-RapidAPI-Proxy-Secret": PROXY_SECRET,
        "X-RapidAPI-User": user,
    }


@pytest.mark.asyncio
async def test_regions_lists_ng_gb_us_eu_with_coverage_levels() -> None:
    app = create_app(_multi_region_settings(), redis_client=FakeAsyncRedis())

    async with app.router.lifespan_context(app):
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
            resp = await client.get("/v1/regions", headers=_auth_headers())

    assert resp.status_code == 200
    regions = {item["code"]: item for item in resp.json()["regions"]}
    assert set(regions.keys()) == {"NG", "GB", "US", "EU"}
    assert regions["GB"]["coverage_level"] == CoverageLevel.FULL_REGISTRY.value
    assert regions["US"]["coverage_level"] == CoverageLevel.PUBLIC_FILINGS_ONLY.value
    assert regions["EU"]["coverage_level"] == CoverageLevel.VAT_AND_ENTITY_CHECK.value
    assert regions["NG"]["coverage_level"] == CoverageLevel.REGISTRY_ADAPTER_BETA.value


@pytest.mark.asyncio
async def test_gb_lookup_by_company_number_and_name_with_optional_officers() -> None:
    app = create_app(_multi_region_settings(), redis_client=FakeAsyncRedis())

    async with app.router.lifespan_context(app):
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
            # Lookup by short company number (zero-padded to 00048839) without officers
            basic = await client.post(
                "/v1/lookup/company",
                headers=_auth_headers(),
                json={"region": "GB", "registration_number": "48839"},
            )
            assert basic.status_code == 200
            basic_data = basic.json()
            assert basic_data["source_region"] == "GB"
            assert basic_data["jurisdiction_code"] == "GB"
            assert basic_data["coverage_level"] == "full_registry"
            assert basic_data["cached"] is False
            rec = basic_data["results"][0]
            assert rec["legal_name"] == "BARCLAYS PLC"
            assert rec["identifiers"]["company_number"] == "00048839"
            assert rec["sic_codes"] == ["64205"]
            assert rec["registration_date"] == "1896-07-20"
            assert rec["compliance"]["status"] == "ACTIVE"
            assert rec["compliance"]["annual_returns_up_to_date"] is True
            assert rec["officers"] == []
            assert rec["pscs"] == []
            assert any("company-information.service.gov.uk" in u for u in basic_data["source_urls"])

            # Same company with include_officers=True must NOT collide with basic cache entry
            enriched = await client.post(
                "/v1/lookup/company",
                headers=_auth_headers(),
                json={"region": "GB", "registration_number": "00048839", "include_officers": True},
            )
            assert enriched.status_code == 200
            enriched_data = enriched.json()
            assert enriched_data["cached"] is False
            assert len(enriched_data["results"][0]["officers"]) == 2  # Resigned officer excluded
            assert len(enriched_data["results"][0]["pscs"]) == 1

            # Search by name
            by_name = await client.post(
                "/v1/lookup/company",
                headers=_auth_headers(),
                json={"region": "GB", "company_name": "Monzo Bank", "include_officers": True},
            )
            assert by_name.status_code == 200
            monzo = by_name.json()["results"][0]
            assert monzo["legal_name"] == "MONZO BANK LIMITED"
            assert monzo["identifiers"]["company_number"] == "09446231"
            assert monzo["pscs"]


@pytest.mark.asyncio
async def test_us_lookup_sec_and_gleif_includes_private_llc_coverage_warning() -> None:
    app = create_app(_multi_region_settings(), redis_client=FakeAsyncRedis())

    async with app.router.lifespan_context(app):
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
            by_name = await client.post(
                "/v1/lookup/company",
                headers=_auth_headers(),
                json={"region": "US", "company_name": "Apple Inc."},
            )
            assert by_name.status_code == 200
            data = by_name.json()
            assert data["source_region"] == "US"
            assert data["jurisdiction_code"] == "US-CA"
            assert data["coverage_level"] == "public_filings_only"
            assert any("private state-level LLCs" in w for w in data["warnings"])
            rec = data["results"][0]
            assert rec["identifiers"]["cik"] == "0000320193"
            assert rec["identifiers"]["lei"] == "HWUPKR0MPOU8FGXBT394"
            assert rec["identifiers"]["ticker"] == "AAPL"
            assert any("sec.gov" in u for u in data["source_urls"])
            assert any("gleif.org" in u for u in data["source_urls"])

            # CIK lookup
            by_cik = await client.post(
                "/v1/lookup/company",
                headers=_auth_headers(),
                json={"region": "US", "registration_number": "320193"},
            )
            assert by_cik.status_code == 200
            assert by_cik.json()["results"][0]["legal_name"] == "Apple Inc."

            # LEI-only entity lookup
            by_lei = await client.post(
                "/v1/lookup/company",
                headers=_auth_headers(),
                json={"region": "US", "lei": "5493007W9Q877X3V0U41"},
            )
            assert by_lei.status_code == 200
            lei_data = by_lei.json()
            assert lei_data["coverage_level"] == "public_filings_only"
            assert lei_data["jurisdiction_code"] == "US-DE"
            assert lei_data["results"][0]["legal_name"] == "Stripe, Inc."
            assert lei_data["results"][0]["identifiers"]["lei"] == "5493007W9Q877X3V0U41"


@pytest.mark.asyncio
async def test_eu_vies_vat_validation_across_member_states_and_gleif_fallback() -> None:
    app = create_app(_multi_region_settings(), redis_client=FakeAsyncRedis())

    async with app.router.lifespan_context(app):
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
            vat_cases = [
                ("DE811128135", "DE", "SAP SE"),
                ("FR40303265045", "FR", "LVMH MOET HENNESSY LOUIS VUITTON"),
                ("NL817154243B01", "NL", "Adyen N.V."),
                ("IE3206488LH", "IE", "STRIPE TECHNOLOGY EUROPE, LIMITED"),
                ("ESA39000013", "ES", "BANCO SANTANDER, S.A."),
                ("IT00811720580", "IT", "ENEL S.P.A."),
            ]
            for vat, expected_country, expected_name in vat_cases:
                resp = await client.post(
                    "/v1/lookup/company",
                    headers=_auth_headers(),
                    json={"region": "EU", "tax_id": vat},
                )
                assert resp.status_code == 200
                body = resp.json()
                assert body["source_region"] == "EU"
                assert body["jurisdiction_code"] == expected_country
                assert body["coverage_level"] == "vat_and_entity_check"
                rec = body["results"][0]
                assert rec["legal_name"] == expected_name
                assert rec["identifiers"]["vat_number"] == vat
                assert "lei" in rec["identifiers"]
                assert rec["compliance"]["tax_clearance_valid"] is True
                assert rec["compliance"]["status"] == "ACTIVE"

            # Invalid EU VAT number returns INACTIVE / tax_clearance_valid=False
            invalid_vat = await client.post(
                "/v1/lookup/company",
                headers=_auth_headers(),
                json={"region": "EU", "tax_id": "DE000000000"},
            )
            assert invalid_vat.status_code == 200
            assert invalid_vat.json()["results"][0]["compliance"]["tax_clearance_valid"] is False
            assert invalid_vat.json()["results"][0]["compliance"]["status"] == "INACTIVE"

            # Malformed VAT prefix returns 400
            bad_vat = await client.post(
                "/v1/lookup/company",
                headers=_auth_headers(),
                json={"region": "EU", "tax_id": "ZZ123456"},
            )
            assert bad_vat.status_code == 400
            assert bad_vat.json()["error"] == "INVALID_VAT_FORMAT"

            # GLEIF company name search in EU
            by_name = await client.post(
                "/v1/lookup/company",
                headers=_auth_headers(),
                json={"region": "EU", "company_name": "Adyen"},
            )
            assert by_name.status_code == 200
            assert by_name.json()["results"][0]["identifiers"]["lei"] == "72450076714122575051"
            assert by_name.json()["warnings"]


@pytest.mark.asyncio
async def test_ng_response_includes_coverage_level_identifiers_and_sources() -> None:
    app = create_app(_multi_region_settings(), redis_client=FakeAsyncRedis())

    async with app.router.lifespan_context(app):
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
            resp = await client.post(
                "/v1/lookup/company",
                headers=_auth_headers(),
                json={"region": "NG", "registration_number": "RC-1334432"},
            )

    assert resp.status_code == 200
    body = resp.json()
    assert body["source_region"] == "NG"
    assert body["jurisdiction_code"] == "NG"
    assert body["coverage_level"] == "registry_adapter_beta"
    assert body["adapter_version"] == "1.0.0"
    assert body["results"][0]["identifiers"]["registration_number"] == "RC-1334432"
    assert body["source_urls"]


@pytest.mark.asyncio
async def test_invalid_or_disallowed_regions_return_400() -> None:
    app = create_app(
        _multi_region_settings(ALLOWED_REGIONS=["GB", "US"]),
        redis_client=FakeAsyncRedis(),
    )

    async with app.router.lifespan_context(app):
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
            for bad_region in ("ZZ", "EU", "NG"):
                resp = await client.post(
                    "/v1/lookup/company",
                    headers=_auth_headers(),
                    json={"region": bad_region, "company_name": "Acme"},
                )
                assert resp.status_code == 400
                body = resp.json()
                assert body["error"] == "UNSUPPORTED_REGION"
                assert body["details"]["allowed_regions"] == ["GB", "US"]


@pytest.mark.asyncio
async def test_gb_live_retry_backoff_on_429_and_api_key_redaction_on_502() -> None:
    api_key = "ch-live-secret-key-do-not-leak"
    attempts = {"count": 0}

    def _retry_handler(request: httpx.Request) -> httpx.Response:
        attempts["count"] += 1
        # Verify HTTP Basic Auth header matches Companies House specification
        expected_auth = "Basic " + base64.b64encode(f"{api_key}:".encode()).decode()
        assert request.headers.get("authorization") == expected_auth
        if attempts["count"] == 1:
            return httpx.Response(429, headers={"Retry-After": "0.05"})
        return httpx.Response(
            200,
            json={
                "company_number": "00048839",
                "company_name": "BARCLAYS PLC",
                "company_status": "active",
                "type": "plc",
                "date_of_creation": "1896-07-20",
                "sic_codes": ["64205"],
            },
        )

    transport = httpx.MockTransport(_retry_handler)
    async with httpx.AsyncClient(transport=transport) as http_client:
        adapter = UKCompaniesHouseAdapter(
            http_client=http_client,
            browser=None,
            semaphore=asyncio.Semaphore(2),
            timeout_seconds=5.0,
            mock_mode=False,
            api_key=api_key,
            backoff_base_seconds=0.02,
        )
        result = await adapter.lookup_by_reg_number("00048839")

    assert attempts["count"] == 2
    assert result.records[0].legal_name == "BARCLAYS PLC"

    # Persistent 503 maps to 502 and never leaks API key
    def _failing_handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(503, text=f"Upstream failure for {api_key}")

    async with httpx.AsyncClient(transport=httpx.MockTransport(_failing_handler)) as http_client:
        adapter = UKCompaniesHouseAdapter(
            http_client=http_client,
            browser=None,
            semaphore=asyncio.Semaphore(2),
            timeout_seconds=5.0,
            mock_mode=False,
            api_key=api_key,
            max_retries=1,
            backoff_base_seconds=0.01,
        )
        with pytest.raises(UpstreamUnavailableError) as exc_info:
            await adapter.lookup_by_reg_number("00048839")

    assert exc_info.value.status_code == 502
    assert api_key not in exc_info.value.message
    assert api_key not in str(exc_info.value.details)


@pytest.mark.asyncio
async def test_us_sec_timeout_maps_to_504_and_sends_sec_user_agent() -> None:
    seen_ua: list[str] = []

    def _timeout_handler(request: httpx.Request) -> httpx.Response:
        seen_ua.append(request.headers.get("user-agent", ""))
        raise httpx.ReadTimeout("Simulated SEC EDGAR timeout")

    async with httpx.AsyncClient(transport=httpx.MockTransport(_timeout_handler)) as http_client:
        adapter = USSecGleifAdapter(
            http_client=http_client,
            browser=None,
            semaphore=asyncio.Semaphore(2),
            timeout_seconds=1.0,
            mock_mode=False,
            sec_user_agent="TestAgent/1.0 (ops@example.com)",
        )
        with pytest.raises(UpstreamTimeoutError) as exc_info:
            await adapter.lookup_by_reg_number("0000320193")

    assert exc_info.value.status_code == 504
    assert exc_info.value.error_code == "UPSTREAM_TIMEOUT"
    assert seen_ua == ["TestAgent/1.0 (ops@example.com)"]


@pytest.mark.asyncio
async def test_eu_vies_upstream_500_maps_to_502() -> None:
    def _error_handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(500, json={"error": "MS_UNAVAILABLE"})

    async with httpx.AsyncClient(transport=httpx.MockTransport(_error_handler)) as http_client:
        adapter = EUViesGleifAdapter(
            http_client=http_client,
            browser=None,
            semaphore=asyncio.Semaphore(2),
            timeout_seconds=2.0,
            mock_mode=False,
        )
        with pytest.raises(UpstreamUnavailableError) as exc_info:
            await adapter.lookup_by_tax_id("DE811128135")

    assert exc_info.value.status_code == 502


def test_cache_key_includes_region_query_type_normalized_query_and_adapter_version() -> None:
    cache = CacheService(None)
    k1 = cache.build_key(
        region="gb",
        query_type="registration_number",
        query=" 00048839 ",
        adapter_version="1.0.0",
    )
    k2 = cache.build_key(
        region="GB",
        query_type="registration_number",
        query="00048839",
        adapter_version="1.0.0",
    )
    k_new_version = cache.build_key(
        region="GB",
        query_type="registration_number",
        query="00048839",
        adapter_version="1.1.0",
    )
    k_officers = cache.build_key(
        region="GB",
        query_type="registration_number",
        query="00048839",
        adapter_version="1.0.0",
        include_officers=True,
    )

    assert k1 == k2
    assert ":GB:1.0.0:registration_number:" in k1
    assert k1 != k_new_version
    assert k1 != k_officers


@pytest.mark.asyncio
async def test_openapi_schema_includes_multi_region_examples_and_coverage_enum() -> None:
    app = create_app(_multi_region_settings(), redis_client=FakeAsyncRedis())

    async with app.router.lifespan_context(app):
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
            resp = await client.get("/openapi.json")

    assert resp.status_code == 200
    schema = resp.json()
    examples = schema["paths"]["/v1/lookup/company"]["post"]["requestBody"]["content"][
        "application/json"
    ]["examples"]
    assert {
        "gb_company_number",
        "us_sec_gleif_name",
        "eu_vies_vat",
        "ng_cac_rc",
        "sg_acra_uen",
        "sg_acra_name",
    }.issubset(examples.keys())
    coverage_enum = schema["components"]["schemas"]["CoverageLevel"]["enum"]
    assert set(coverage_enum) == {
        "full_registry",
        "public_filings_only",
        "vat_and_entity_check",
        "open_data_basic",
        "registry_adapter_beta",
    }
