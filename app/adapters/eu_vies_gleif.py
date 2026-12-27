from __future__ import annotations

import asyncio
import logging
import re
from collections.abc import Sequence
from datetime import datetime, timezone
from typing import Any
from urllib.parse import quote

import httpx

from app.adapters.base import (
    AdapterError,
    AdapterResult,
    RegistryAdapter,
    UpstreamParseError,
)
from app.adapters.fixtures import load_fixture_json
from app.models.schemas import (
    CompanyRecord,
    ComplianceState,
    ComplianceStatus,
    CoverageLevel,
    LookupQueryType,
)

logger = logging.getLogger(__name__)

EU_VIES_MEMBER_STATES = frozenset(
    {
        "AT", "BE", "BG", "CY", "CZ", "DE", "DK", "EE", "EL", "ES",
        "FI", "FR", "HR", "HU", "IE", "IT", "LT", "LU", "LV", "MT",
        "NL", "PL", "PT", "RO", "SE", "SI", "SK", "XI",
    }
)

_NON_ALNUM_RE = re.compile(r"[^A-Z0-9]")
_LEI_RE = re.compile(r"^[A-Z0-9]{20}$")
_VIES_PUBLIC_URL = "https://ec.europa.eu/taxation_customs/vies/"


def parse_eu_vat(raw_vat: str) -> tuple[str, str] | None:
    """Parse an EU VAT number into (member_state_prefix, vat_body)."""
    cleaned = _NON_ALNUM_RE.sub("", raw_vat.strip().upper())
    if len(cleaned) < 4:
        return None
    prefix = cleaned[:2]
    body = cleaned[2:]
    if prefix not in EU_VIES_MEMBER_STATES or len(body) < 2:
        return None
    return (prefix, body)


def _vies_country_to_iso2(prefix: str) -> str:
    if prefix == "EL":
        return "GR"
    if prefix == "XI":
        return "GB"
    return prefix


def _normalize_gleif_status(raw_status: str | None) -> ComplianceState:
    if not raw_status:
        return "UNKNOWN"
    upper = raw_status.strip().upper()
    if upper in {"ACTIVE", "ISSUED"}:
        return "ACTIVE"
    if upper in {"INACTIVE", "LAPSED"}:
        return "INACTIVE"
    if upper in {"RETIRED", "MERGED", "ANNULLED"}:
        return "DISSOLVED"
    return "UNKNOWN"


class EUViesGleifAdapter(RegistryAdapter):
    """EU VIES VAT validation + GLEIF entity enrichment adapter (`EU`)."""

    region_code: str = "EU"
    region_name: str = "European Union"
    registry_name: str = "EU VIES & GLEIF"
    adapter_version: str = "1.0.0"
    coverage_level: CoverageLevel = CoverageLevel.VAT_AND_ENTITY_CHECK
    base_url: str = "https://ec.europa.eu/taxation_customs/vies/rest-api"
    allowed_hosts: tuple[str, ...] = ("ec.europa.eu", "api.gleif.org")
    supported_lookup_types: tuple[LookupQueryType, ...] = (
        "company_name",
        "registration_number",
        "tax_id",
        "lei",
    )

    def __init__(
        self,
        *,
        http_client: httpx.AsyncClient,
        browser: Any | None,
        semaphore: asyncio.Semaphore,
        timeout_seconds: float,
        mock_mode: bool = False,
        vies_base_url: str = "https://ec.europa.eu/taxation_customs/vies/rest-api",
        gleif_base_url: str = "https://api.gleif.org/api/v1",
        sensitive_values: Sequence[str] = (),
        max_retries: int = 2,
        backoff_base_seconds: float = 0.25,
    ) -> None:
        super().__init__(
            http_client=http_client,
            browser=browser,
            semaphore=semaphore,
            timeout_seconds=timeout_seconds,
            mock_mode=mock_mode,
            sensitive_values=sensitive_values,
            max_retries=max_retries,
            backoff_base_seconds=backoff_base_seconds,
        )
        self.vies_base_url = vies_base_url.rstrip("/")
        self.gleif_base_url = gleif_base_url.rstrip("/")

    async def lookup_by_tax_id(
        self,
        tax_id: str,
        *,
        include_officers: bool = False,
    ) -> AdapterResult:
        parsed = parse_eu_vat(tax_id)
        if parsed is None:
            raise AdapterError(
                f"Invalid EU VAT identifier '{tax_id}'. Expected 2-letter EU member-state prefix followed by VAT digits (e.g., DE811128135).",
                status_code=400,
                error_code="INVALID_VAT_FORMAT",
                details={"region": "EU", "supported_prefixes": sorted(EU_VIES_MEMBER_STATES)},
            )

        prefix, vat_body = parsed
        full_vat = f"{prefix}{vat_body}"
        if self.mock_mode:
            return self._mock_vat_lookup(full_vat, prefix=prefix)

        return await self._live_vat_lookup(prefix=prefix, vat_body=vat_body)

    async def lookup_by_reg_number(
        self,
        reg_number: str,
        *,
        include_officers: bool = False,
    ) -> AdapterResult:
        cleaned = _NON_ALNUM_RE.sub("", reg_number.strip().upper())
        if _LEI_RE.match(cleaned):
            return await self.lookup_by_lei(cleaned, include_officers=include_officers)
        if parse_eu_vat(reg_number) is not None:
            return await self.lookup_by_tax_id(reg_number, include_officers=include_officers)

        if self.mock_mode:
            return self._mock_search(reg_number=reg_number)

        return AdapterResult(
            records=[],
            confidence=0.0,
            fetched_at=datetime.now(timezone.utc),
            warnings=[
                "EU adapter validates EU VAT numbers (via VIES) and LEI/company names (via GLEIF). "
                "Provide an EU VAT number (e.g., DE811128135), a 20-character LEI, or a company_name."
            ],
            jurisdiction_code="EU",
        )

    async def lookup_by_lei(
        self,
        lei: str,
        *,
        include_officers: bool = False,
    ) -> AdapterResult:
        cleaned = lei.strip().upper()
        if self.mock_mode:
            return self._mock_search(lei=cleaned)

        now = datetime.now(timezone.utc)
        url = f"{self.gleif_base_url}/lei-records/{quote(cleaned)}"
        try:
            resp = await self._request_with_retry(
                "GET",
                url,
                operation="eu_gleif_lei_lookup",
                headers={"Accept": "application/vnd.api+json, application/json"},
            )
            if resp.status_code == 404:
                return AdapterResult(
                    records=[],
                    confidence=0.0,
                    fetched_at=now,
                    warnings=["Provide an EU VAT number in tax_id to perform a VIES VAT validity check."],
                    jurisdiction_code="EU",
                )
            resp.raise_for_status()
            payload = self._parse_json(resp, context="GLEIF LEI record")
        except Exception as exc:
            raise self.map_exception(exc, operation="eu_gleif_lei_lookup") from exc

        data = payload.get("data")
        if not isinstance(data, dict):
            return AdapterResult(records=[], confidence=0.0, fetched_at=now, jurisdiction_code="EU")

        record = self._normalize_gleif_record(data)
        return AdapterResult(
            records=[record],
            confidence=0.95,
            fetched_at=now,
            warnings=["Resolved via GLEIF LEI metadata; supply an EU VAT number in tax_id for VIES VAT validation."],
            source_urls=list(record.source_urls),
            jurisdiction_code=record.jurisdiction_code,
        )

    async def search_by_name(
        self,
        company_name: str,
        *,
        include_officers: bool = False,
    ) -> AdapterResult:
        if self.mock_mode:
            return self._mock_search(company_name=company_name)

        now = datetime.now(timezone.utc)
        url = f"{self.gleif_base_url}/lei-records"
        try:
            resp = await self._request_with_retry(
                "GET",
                url,
                operation="eu_gleif_name_search",
                headers={"Accept": "application/vnd.api+json, application/json"},
                params={"filter[entity.legalName]": company_name, "page[size]": 10},
            )
            if resp.status_code == 404:
                return AdapterResult(
                    records=[],
                    confidence=0.0,
                    fetched_at=now,
                    warnings=["Provide an EU VAT number in tax_id to perform a VIES VAT check."],
                    jurisdiction_code="EU",
                )
            resp.raise_for_status()
            payload = self._parse_json(resp, context="GLEIF EU name search")
        except Exception as exc:
            raise self.map_exception(exc, operation="eu_gleif_name_search") from exc

        items = payload.get("data") if isinstance(payload, dict) else []
        records: list[CompanyRecord] = []
        source_urls: list[str] = []
        if isinstance(items, list):
            for item in items:
                if not isinstance(item, dict):
                    continue
                rec = self._normalize_gleif_record(item)
                if rec.country_code in EU_VIES_MEMBER_STATES or rec.country_code == "GR":
                    records.append(rec)
                    source_urls.extend(u for u in rec.source_urls if u not in source_urls)

        exact = any(rec.legal_name.upper() == company_name.strip().upper() for rec in records)
        confidence = 0.92 if exact else (0.82 if records else 0.0)
        jurisdiction = records[0].jurisdiction_code if records else "EU"
        return AdapterResult(
            records=records,
            confidence=confidence,
            fetched_at=now,
            warnings=["Resolved via GLEIF entity metadata; supply an EU VAT number in tax_id for VIES VAT validation."],
            source_urls=source_urls,
            jurisdiction_code=jurisdiction,
        )

    async def _live_vat_lookup(self, *, prefix: str, vat_body: str) -> AdapterResult:
        now = datetime.now(timezone.utc)
        full_vat = f"{prefix}{vat_body}"
        iso_country = _vies_country_to_iso2(prefix)
        url = f"{self.vies_base_url}/check-vat-number"

        try:
            resp = await self._request_with_retry(
                "POST",
                url,
                operation="eu_vies_check_vat",
                headers={"Accept": "application/json", "Content-Type": "application/json"},
                json_body={"countryCode": prefix, "vatNumber": vat_body},
            )
            resp.raise_for_status()
            payload = self._parse_json(resp, context="EU VIES VAT check")
        except Exception as exc:
            raise self.map_exception(exc, operation="eu_vies_check_vat") from exc

        valid = bool(payload.get("valid"))
        raw_name = str(payload.get("name") or "").strip()
        raw_address = str(payload.get("address") or "").strip()
        req_date = str(payload.get("requestDate") or "").strip()[:10] or now.date().isoformat()

        warnings: list[str] = []
        name_masked = raw_name in {"", "---"}
        if name_masked:
            warnings.append(
                f"Member state '{prefix}' did not disclose entity name/address via VIES; "
                "provide company_name or lei for GLEIF entity metadata."
            )

        legal_name = f"VAT ENTITY {full_vat}" if name_masked else raw_name
        address = None if raw_address in {"", "---"} else " ".join(raw_address.split())

        identifiers: dict[str, str] = {"vat_number": full_vat}
        source_urls = [_VIES_PUBLIC_URL]
        reg_number: str | None = None
        entity_type: str | None = None

        # Enrich with GLEIF when VIES returned a real legal name
        if valid and not name_masked:
            gleif_match = await self._enrich_via_gleif(legal_name, country_code=iso_country)
            if gleif_match is not None:
                if "lei" in gleif_match.identifiers:
                    identifiers["lei"] = gleif_match.identifiers["lei"]
                reg_number = gleif_match.registration_number
                entity_type = gleif_match.entity_type
                source_urls.extend(u for u in gleif_match.source_urls if u not in source_urls)

        record = CompanyRecord(
            legal_name=legal_name,
            registration_number=reg_number,
            jurisdiction_code=iso_country,
            identifiers=identifiers,
            entity_type=entity_type,
            sic_codes=[],
            registration_date=None,
            registered_address=address,
            state_or_province=None,
            country_code=iso_country,
            officers=[],
            pscs=[],
            raw_status="VALID_VAT" if valid else "INVALID_VAT",
            source_registry=self.registry_name,
            source_urls=source_urls,
            compliance=ComplianceStatus(
                status="ACTIVE" if valid else "INACTIVE",
                tax_id=full_vat,
                tax_clearance_valid=valid,
                annual_returns_up_to_date=None,
                filings_last_updated=req_date,
                notes=[
                    "EU VIES VAT number validated as active"
                    if valid
                    else "EU VIES reported VAT number as invalid or inactive"
                ],
            ),
        )

        return AdapterResult(
            records=[record],
            confidence=0.98 if valid else 0.90,
            fetched_at=now,
            warnings=warnings,
            source_urls=source_urls,
            jurisdiction_code=iso_country,
        )

    async def _enrich_via_gleif(self, legal_name: str, *, country_code: str) -> CompanyRecord | None:
        url = f"{self.gleif_base_url}/lei-records"
        try:
            resp = await self._request_with_retry(
                "GET",
                url,
                operation="eu_gleif_enrich",
                headers={"Accept": "application/vnd.api+json, application/json"},
                params={
                    "filter[entity.legalName]": legal_name,
                    "filter[entity.legalAddress.country]": country_code,
                    "page[size]": 1,
                },
            )
            if resp.status_code != 200:
                return None
            payload = self._parse_json(resp, context="GLEIF enrichment")
            items = payload.get("data")
            if isinstance(items, list) and items and isinstance(items[0], dict):
                return self._normalize_gleif_record(items[0])
        except Exception as exc:
            logger.warning("EU GLEIF enrichment skipped: %s", self._redact(str(exc)))
        return None

    def _parse_json(self, response: httpx.Response, *, context: str) -> dict[str, Any]:
        try:
            data = response.json()
        except ValueError as exc:
            raise UpstreamParseError(
                f"Invalid JSON returned during {context}.",
                details={"region": "EU"},
            ) from exc
        if not isinstance(data, dict):
            raise UpstreamParseError(
                f"Unexpected JSON structure during {context}.",
                details={"region": "EU"},
            )
        return data

    def _normalize_gleif_record(self, data: dict[str, Any]) -> CompanyRecord:
        lei = str(data.get("id") or "").strip().upper()
        attrs = data.get("attributes") if isinstance(data.get("attributes"), dict) else {}
        entity = attrs.get("entity") if isinstance(attrs.get("entity"), dict) else {}
        reg = attrs.get("registration") if isinstance(attrs.get("registration"), dict) else {}

        legal_name_obj = entity.get("legalName") if isinstance(entity.get("legalName"), dict) else {}
        legal_name = str(legal_name_obj.get("name") or "").strip() or lei
        jurisdiction = str(entity.get("jurisdiction") or "EU").strip().upper()
        country = jurisdiction.split("-")[0][:2] if jurisdiction else "EU"

        legal_addr = entity.get("legalAddress") if isinstance(entity.get("legalAddress"), dict) else {}
        addr_lines = legal_addr.get("addressLines") if isinstance(legal_addr.get("addressLines"), list) else []
        addr_parts = [str(line).strip() for line in addr_lines if str(line).strip()]
        for key in ("city", "postalCode", "country"):
            if legal_addr.get(key):
                addr_parts.append(str(legal_addr[key]).strip())

        raw_status = str(entity.get("status") or reg.get("status") or "").strip() or None
        gleif_url = f"https://search.gleif.org/#/record/{quote(lei)}" if lei else None
        reg_as = str(entity.get("registeredAs") or "").strip() or None

        identifiers: dict[str, str] = {}
        if lei:
            identifiers["lei"] = lei
        if reg_as:
            identifiers["registration_number"] = reg_as

        return CompanyRecord(
            legal_name=legal_name,
            registration_number=reg_as,
            jurisdiction_code=jurisdiction,
            identifiers=identifiers,
            entity_type="LEI_REGISTERED_ENTITY",
            sic_codes=[],
            registration_date=str(entity.get("creationDate") or "").strip()[:10] or None,
            registered_address=", ".join(addr_parts) if addr_parts else None,
            state_or_province=str(legal_addr.get("region") or "").strip() or None,
            country_code=country if len(country) == 2 else "EU",
            officers=[],
            pscs=[],
            raw_status=raw_status,
            source_registry=self.registry_name,
            source_urls=[gleif_url] if gleif_url else [],
            compliance=ComplianceStatus(
                status=_normalize_gleif_status(raw_status),
                tax_id=None,
                tax_clearance_valid=None,
                annual_returns_up_to_date=None,
                filings_last_updated=str(reg.get("lastUpdateDate") or "").strip()[:10] or None,
                notes=["GLEIF LEI entity metadata"],
            ),
        )

    def _mock_vat_lookup(self, full_vat: str, *, prefix: str) -> AdapterResult:
        now = datetime.now(timezone.utc)
        fixtures: list[dict[str, Any]] = load_fixture_json("eu_vies_gleif.json")
        iso_country = _vies_country_to_iso2(prefix)

        for item in fixtures:
            if _NON_ALNUM_RE.sub("", str(item.get("vat_number", "")).upper()) == full_vat:
                return self._build_mock_result([item], now=now, exact=True, from_vat=True)

        # Deterministic invalid-VAT response for unknown EU VAT numbers in MOCK_MODE
        record = CompanyRecord(
            legal_name=f"UNREGISTERED VAT ENTITY ({full_vat})",
            registration_number=None,
            jurisdiction_code=iso_country,
            identifiers={"vat_number": full_vat},
            entity_type=None,
            sic_codes=[],
            registration_date=None,
            registered_address=None,
            state_or_province=None,
            country_code=iso_country,
            officers=[],
            pscs=[],
            raw_status="INVALID_VAT",
            source_registry=self.registry_name,
            source_urls=[_VIES_PUBLIC_URL],
            compliance=ComplianceStatus(
                status="INACTIVE",
                tax_id=full_vat,
                tax_clearance_valid=False,
                annual_returns_up_to_date=None,
                filings_last_updated=now.date().isoformat(),
                notes=["EU VIES reported VAT number as invalid or inactive"],
            ),
        )
        return AdapterResult(
            records=[record],
            confidence=0.90,
            fetched_at=now,
            warnings=[],
            source_urls=[_VIES_PUBLIC_URL],
            jurisdiction_code=iso_country,
        )

    def _mock_search(
        self,
        *,
        company_name: str | None = None,
        lei: str | None = None,
        reg_number: str | None = None,
    ) -> AdapterResult:
        now = datetime.now(timezone.utc)
        fixtures: list[dict[str, Any]] = load_fixture_json("eu_vies_gleif.json")
        matched: list[dict[str, Any]] = []
        exact = False

        for item in fixtures:
            if not item.get("valid_vat"):
                continue
            if lei and item.get("lei") and str(item["lei"]).upper() == lei.upper():
                matched.append(item)
                exact = True
            elif reg_number and item.get("registration_number"):
                if _NON_ALNUM_RE.sub("", str(item["registration_number"]).upper()) == _NON_ALNUM_RE.sub(
                    "", reg_number.upper()
                ):
                    matched.append(item)
                    exact = True
            elif company_name:
                target = company_name.strip().upper()
                name = str(item.get("legal_name", "")).upper()
                if name == target:
                    matched.insert(0, item)
                    exact = True
                elif target in name or all(tok in name for tok in target.split() if len(tok) >= 2):
                    matched.append(item)

        return self._build_mock_result(matched, now=now, exact=exact, from_vat=False)

    def _build_mock_result(
        self,
        items: list[dict[str, Any]],
        *,
        now: datetime,
        exact: bool,
        from_vat: bool,
    ) -> AdapterResult:
        records: list[CompanyRecord] = []
        source_urls: list[str] = []
        for item in items:
            country = str(item.get("country_code") or "EU")
            valid = bool(item.get("valid_vat"))
            vat = str(item.get("vat_number") or "")
            lei = item.get("lei")
            identifiers: dict[str, str] = {}
            if vat:
                identifiers["vat_number"] = vat
            if lei:
                identifiers["lei"] = str(lei)
            if item.get("registration_number"):
                identifiers["registration_number"] = str(item["registration_number"])

            urls = [_VIES_PUBLIC_URL]
            if lei:
                urls.append(f"https://search.gleif.org/#/record/{quote(str(lei))}")
            source_urls.extend(u for u in urls if u not in source_urls)

            records.append(
                CompanyRecord(
                    legal_name=str(item["legal_name"]),
                    registration_number=item.get("registration_number"),
                    jurisdiction_code=country,
                    identifiers=identifiers,
                    entity_type=item.get("entity_type"),
                    sic_codes=[],
                    registration_date=item.get("registration_date"),
                    registered_address=item.get("registered_address"),
                    state_or_province=item.get("state_or_province"),
                    country_code=country,
                    officers=[],
                    pscs=[],
                    raw_status="VALID_VAT" if valid else "INVALID_VAT",
                    source_registry=self.registry_name,
                    source_urls=urls,
                    compliance=ComplianceStatus(
                        status="ACTIVE" if valid else "INACTIVE",
                        tax_id=vat or None,
                        tax_clearance_valid=valid,
                        annual_returns_up_to_date=None,
                        filings_last_updated=item.get("request_date") or now.date().isoformat(),
                        notes=[
                            "EU VIES VAT number validated as active"
                            if valid
                            else "EU VIES reported VAT number as invalid or inactive"
                        ],
                    ),
                )
            )

        warnings = (
            []
            if from_vat
            else ["Resolved via GLEIF entity metadata; supply an EU VAT number in tax_id for VIES VAT validation."]
        )
        confidence = (0.98 if exact else 0.85) if records else 0.0
        jurisdiction = records[0].jurisdiction_code if records else "EU"
        return AdapterResult(
            records=records,
            confidence=confidence,
            fetched_at=now,
            warnings=warnings,
            source_urls=source_urls,
            jurisdiction_code=jurisdiction,
        )
