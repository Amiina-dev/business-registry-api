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

_LEI_RE = re.compile(r"^[A-Z0-9]{20}$")
_DIGITS_RE = re.compile(r"\D+")

US_COVERAGE_WARNING = (
    "Federal SEC EDGAR and GLEIF records cover public issuers and LEI-registered entities only; "
    "private state-level LLCs and corporations are not covered."
)


def _normalize_cik(raw: str) -> str | None:
    digits = _DIGITS_RE.sub("", raw)
    if not digits or len(digits) > 10:
        return None
    return digits.zfill(10)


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
    if "PEND" in upper:
        return "PENDING"
    return "UNKNOWN"


class USSecGleifAdapter(RegistryAdapter):
    """US SEC EDGAR + GLEIF LEI entity lookup adapter (`US`)."""

    region_code: str = "US"
    region_name: str = "United States"
    registry_name: str = "SEC EDGAR & GLEIF"
    adapter_version: str = "1.0.0"
    coverage_level: CoverageLevel = CoverageLevel.PUBLIC_FILINGS_ONLY
    base_url: str = "https://data.sec.gov"
    allowed_hosts: tuple[str, ...] = ("data.sec.gov", "www.sec.gov", "api.gleif.org")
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
        sec_user_agent: str = "RegionalBusinessRegistryAPI/1.1 (compliance-api@example.com)",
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
        self.sec_user_agent = sec_user_agent.strip()
        self.gleif_base_url = gleif_base_url.rstrip("/")

    def _sec_headers(self) -> dict[str, str]:
        return {
            "User-Agent": self.sec_user_agent,
            "Accept": "application/json",
            "Accept-Encoding": "gzip, deflate",
        }

    async def lookup_by_reg_number(
        self,
        reg_number: str,
        *,
        include_officers: bool = False,
    ) -> AdapterResult:
        cleaned = reg_number.strip().upper().replace(" ", "")
        if _LEI_RE.match(cleaned):
            return await self.lookup_by_lei(cleaned, include_officers=include_officers)

        if self.mock_mode:
            return self._mock_lookup(reg_number=cleaned)

        cik = _normalize_cik(cleaned)
        if not cik:
            return AdapterResult(
                records=[],
                confidence=0.0,
                fetched_at=datetime.now(timezone.utc),
                warnings=[
                    US_COVERAGE_WARNING,
                    "Provided US registration_number is neither a valid 10-digit SEC CIK nor a 20-character LEI.",
                ],
                jurisdiction_code="US",
            )

        return await self._live_lookup_by_cik(cik)

    async def lookup_by_lei(
        self,
        lei: str,
        *,
        include_officers: bool = False,
    ) -> AdapterResult:
        cleaned = lei.strip().upper()
        if self.mock_mode:
            return self._mock_lookup(lei=cleaned)

        now = datetime.now(timezone.utc)
        url = f"{self.gleif_base_url}/lei-records/{quote(cleaned)}"
        try:
            resp = await self._request_with_retry(
                "GET",
                url,
                operation="us_gleif_lei_lookup",
                headers={"Accept": "application/vnd.api+json, application/json"},
            )
            if resp.status_code == 404:
                return AdapterResult(
                    records=[],
                    confidence=0.0,
                    fetched_at=now,
                    warnings=[US_COVERAGE_WARNING],
                    jurisdiction_code="US",
                )
            resp.raise_for_status()
            payload = self._parse_json(resp, context="GLEIF LEI record")
        except Exception as exc:
            raise self.map_exception(exc, operation="us_gleif_lei_lookup") from exc

        data = payload.get("data")
        if not isinstance(data, dict):
            return AdapterResult(
                records=[],
                confidence=0.0,
                fetched_at=now,
                warnings=[US_COVERAGE_WARNING],
                jurisdiction_code="US",
            )

        record = self._normalize_gleif_record(data)
        return AdapterResult(
            records=[record],
            confidence=0.97,
            fetched_at=now,
            warnings=[US_COVERAGE_WARNING],
            source_urls=list(record.source_urls),
            jurisdiction_code=record.jurisdiction_code,
        )

    async def lookup_by_tax_id(
        self,
        tax_id: str,
        *,
        include_officers: bool = False,
    ) -> AdapterResult:
        if self.mock_mode:
            return self._mock_lookup(tax_id=tax_id)

        return AdapterResult(
            records=[],
            confidence=0.0,
            fetched_at=datetime.now(timezone.utc),
            warnings=[
                US_COVERAGE_WARNING,
                "SEC EDGAR does not expose a direct public EIN-only search index; query by company_name, CIK (registration_number), or LEI instead.",
            ],
            jurisdiction_code="US",
        )

    async def search_by_name(
        self,
        company_name: str,
        *,
        include_officers: bool = False,
    ) -> AdapterResult:
        if self.mock_mode:
            return self._mock_lookup(company_name=company_name)

        now = datetime.now(timezone.utc)
        records: list[CompanyRecord] = []
        warnings = [US_COVERAGE_WARNING]
        source_urls: list[str] = []

        # 1. Try SEC EDGAR company_tickers index for public issuers
        sec_record = await self._search_sec_by_name(company_name)
        if sec_record is not None:
            records.append(sec_record)
            source_urls.extend(sec_record.source_urls)

        # 2. Query GLEIF LEI API for US entity resolution / enrichment
        gleif_records = await self._search_gleif_by_name(company_name)
        if gleif_records:
            if records:
                # Enrich top SEC record with matching GLEIF LEI if names align
                top_gleif = gleif_records[0]
                if "lei" in top_gleif.identifiers:
                    records[0].identifiers["lei"] = top_gleif.identifiers["lei"]
                for url in top_gleif.source_urls:
                    if url not in records[0].source_urls:
                        records[0].source_urls.append(url)
                    if url not in source_urls:
                        source_urls.append(url)
            else:
                records.extend(gleif_records)
                for rec in gleif_records:
                    for url in rec.source_urls:
                        if url not in source_urls:
                            source_urls.append(url)

        jurisdiction = records[0].jurisdiction_code if records else "US"
        exact = any(rec.legal_name.upper() == company_name.strip().upper() for rec in records)
        confidence = 0.96 if exact else (0.84 if records else 0.0)
        return AdapterResult(
            records=records,
            confidence=confidence,
            fetched_at=now,
            warnings=warnings,
            source_urls=source_urls,
            jurisdiction_code=jurisdiction,
        )

    async def _live_lookup_by_cik(self, cik: str) -> AdapterResult:
        now = datetime.now(timezone.utc)
        url = f"https://data.sec.gov/submissions/CIK{cik}.json"
        try:
            resp = await self._request_with_retry(
                "GET",
                url,
                operation="us_sec_submissions",
                headers=self._sec_headers(),
            )
            if resp.status_code == 404:
                return AdapterResult(
                    records=[],
                    confidence=0.0,
                    fetched_at=now,
                    warnings=[US_COVERAGE_WARNING],
                    jurisdiction_code="US",
                )
            resp.raise_for_status()
            payload = self._parse_json(resp, context="SEC submissions")
        except Exception as exc:
            raise self.map_exception(exc, operation="us_sec_submissions") from exc

        record = self._normalize_sec_submission(payload, cik=cik)
        return AdapterResult(
            records=[record],
            confidence=0.98,
            fetched_at=now,
            warnings=[US_COVERAGE_WARNING],
            source_urls=list(record.source_urls),
            jurisdiction_code=record.jurisdiction_code,
        )

    async def _search_sec_by_name(self, company_name: str) -> CompanyRecord | None:
        url = "https://www.sec.gov/files/company_tickers.json"
        try:
            resp = await self._request_with_retry(
                "GET",
                url,
                operation="us_sec_company_tickers",
                headers=self._sec_headers(),
            )
            resp.raise_for_status()
            tickers_data = self._parse_json(resp, context="SEC company tickers")
        except Exception as exc:
            raise self.map_exception(exc, operation="us_sec_company_tickers") from exc

        target = company_name.strip().upper()
        matched_cik: str | None = None
        for entry in tickers_data.values():
            if not isinstance(entry, dict):
                continue
            title = str(entry.get("title") or "").upper()
            ticker = str(entry.get("ticker") or "").upper()
            if title == target or ticker == target:
                matched_cik = _normalize_cik(str(entry.get("cik_str") or ""))
                break
            if matched_cik is None and target in title:
                matched_cik = _normalize_cik(str(entry.get("cik_str") or ""))

        if not matched_cik:
            return None

        sub_result = await self._live_lookup_by_cik(matched_cik)
        return sub_result.records[0] if sub_result.records else None

    async def _search_gleif_by_name(self, company_name: str) -> list[CompanyRecord]:
        url = f"{self.gleif_base_url}/lei-records"
        try:
            resp = await self._request_with_retry(
                "GET",
                url,
                operation="us_gleif_search",
                headers={"Accept": "application/vnd.api+json, application/json"},
                params={
                    "filter[entity.legalName]": company_name,
                    "filter[entity.legalAddress.country]": "US",
                    "page[size]": 5,
                },
            )
            if resp.status_code == 404:
                return []
            resp.raise_for_status()
            payload = self._parse_json(resp, context="GLEIF search")
        except Exception as exc:
            logger.warning("US GLEIF enrichment failed: %s", self._redact(str(exc)))
            return []

        items = payload.get("data") if isinstance(payload, dict) else []
        if not isinstance(items, list):
            return []
        return [self._normalize_gleif_record(item) for item in items if isinstance(item, dict)]

    def _parse_json(self, response: httpx.Response, *, context: str) -> dict[str, Any]:
        try:
            data = response.json()
        except ValueError as exc:
            raise UpstreamParseError(
                f"Invalid JSON returned by upstream during {context}.",
                details={"region": "US"},
            ) from exc
        if not isinstance(data, dict):
            raise UpstreamParseError(
                f"Unexpected JSON structure during {context}.",
                details={"region": "US"},
            )
        return data

    def _normalize_sec_submission(self, payload: dict[str, Any], *, cik: str) -> CompanyRecord:
        legal_name = str(payload.get("name") or "").strip() or f"CIK {cik}"
        state = str(payload.get("stateOfIncorporation") or "").strip().upper() or None
        jurisdiction = f"US-{state}" if state and len(state) == 2 else "US"
        ein = str(payload.get("ein") or "").strip() or None
        tickers = payload.get("tickers") if isinstance(payload.get("tickers"), list) else []
        sic = str(payload.get("sic") or "").strip()

        addresses = payload.get("addresses") if isinstance(payload.get("addresses"), dict) else {}
        biz_addr = addresses.get("business") or addresses.get("mailing") or {}
        address_parts = [
            str(biz_addr.get(k)).strip()
            for k in ("street1", "street2", "city", "stateOrCountry", "zipCode")
            if isinstance(biz_addr, dict) and biz_addr.get(k)
        ]

        recent = (
            (payload.get("filings") or {}).get("recent")
            if isinstance(payload.get("filings"), dict)
            else {}
        )
        filing_dates = recent.get("filingDate") if isinstance(recent, dict) else []
        latest_filing = str(filing_dates[0])[:10] if isinstance(filing_dates, list) and filing_dates else None

        identifiers: dict[str, str] = {"cik": cik}
        if ein:
            identifiers["ein"] = ein
        if tickers and str(tickers[0]).strip():
            identifiers["ticker"] = str(tickers[0]).strip().upper()

        sec_url = f"https://www.sec.gov/edgar/browse/?CIK={cik}"
        return CompanyRecord(
            legal_name=legal_name,
            registration_number=cik,
            jurisdiction_code=jurisdiction,
            identifiers=identifiers,
            entity_type=str(payload.get("entityType") or "PUBLIC_ISSUER").upper(),
            sic_codes=[sic] if sic else [],
            registration_date=None,
            registered_address=", ".join(address_parts) if address_parts else None,
            state_or_province=state,
            country_code="US",
            officers=[],
            pscs=[],
            raw_status="ACTIVE",
            source_registry=self.registry_name,
            source_urls=[sec_url],
            compliance=ComplianceStatus(
                status="ACTIVE",
                tax_id=ein,
                tax_clearance_valid=None,
                annual_returns_up_to_date=True if latest_filing else None,
                filings_last_updated=latest_filing,
                notes=["SEC EDGAR issuer profile resolved"],
            ),
        )

    def _normalize_gleif_record(self, data: dict[str, Any]) -> CompanyRecord:
        lei = str(data.get("id") or "").strip().upper()
        attrs = data.get("attributes") if isinstance(data.get("attributes"), dict) else {}
        entity = attrs.get("entity") if isinstance(attrs.get("entity"), dict) else {}
        reg = attrs.get("registration") if isinstance(attrs.get("registration"), dict) else {}

        legal_name_obj = entity.get("legalName") if isinstance(entity.get("legalName"), dict) else {}
        legal_name = str(legal_name_obj.get("name") or "").strip() or lei
        jurisdiction = str(entity.get("jurisdiction") or "US").strip().upper()
        country = jurisdiction.split("-")[0][:2] if jurisdiction else "US"
        state = jurisdiction.split("-")[1] if "-" in jurisdiction else None

        legal_addr = entity.get("legalAddress") if isinstance(entity.get("legalAddress"), dict) else {}
        addr_lines = legal_addr.get("addressLines") if isinstance(legal_addr.get("addressLines"), list) else []
        addr_parts = [str(line).strip() for line in addr_lines if str(line).strip()]
        for key in ("city", "region", "postalCode", "country"):
            if legal_addr.get(key):
                addr_parts.append(str(legal_addr[key]).strip())

        raw_status = str(entity.get("status") or reg.get("status") or "").strip() or None
        norm_status = _normalize_gleif_status(raw_status)
        gleif_url = f"https://search.gleif.org/#/record/{quote(lei)}" if lei else None

        identifiers: dict[str, str] = {}
        if lei:
            identifiers["lei"] = lei
        reg_as = str(entity.get("registeredAs") or "").strip()
        if reg_as:
            identifiers["registration_number"] = reg_as

        return CompanyRecord(
            legal_name=legal_name,
            registration_number=reg_as or lei or None,
            jurisdiction_code=jurisdiction,
            identifiers=identifiers,
            entity_type="LEI_REGISTERED_ENTITY",
            sic_codes=[],
            registration_date=str(entity.get("creationDate") or "").strip()[:10] or None,
            registered_address=", ".join(addr_parts) if addr_parts else None,
            state_or_province=state,
            country_code=country if len(country) == 2 else "US",
            officers=[],
            pscs=[],
            raw_status=raw_status,
            source_registry=self.registry_name,
            source_urls=[gleif_url] if gleif_url else [],
            compliance=ComplianceStatus(
                status=norm_status,
                tax_id=None,
                tax_clearance_valid=None,
                annual_returns_up_to_date=None,
                filings_last_updated=str(reg.get("lastUpdateDate") or "").strip()[:10] or None,
                notes=[f"GLEIF LEI registration status: {reg.get('status') or raw_status or 'UNKNOWN'}"],
            ),
        )

    def _mock_lookup(
        self,
        *,
        company_name: str | None = None,
        reg_number: str | None = None,
        tax_id: str | None = None,
        lei: str | None = None,
    ) -> AdapterResult:
        now = datetime.now(timezone.utc)
        fixtures: list[dict[str, Any]] = load_fixture_json("us_sec_gleif.json")
        matched: list[dict[str, Any]] = []
        exact = False

        for item in fixtures:
            if reg_number:
                norm_cik = _normalize_cik(reg_number)
                if (norm_cik and item.get("cik") == norm_cik) or (
                    item.get("lei") and item["lei"].upper() == reg_number.upper()
                ):
                    matched.append(item)
                    exact = True
            elif lei:
                if item.get("lei") and item["lei"].upper() == lei.upper():
                    matched.append(item)
                    exact = True
            elif tax_id:
                clean_ein = _DIGITS_RE.sub("", tax_id)
                item_ein = _DIGITS_RE.sub("", str(item.get("ein") or ""))
                if clean_ein and clean_ein == item_ein:
                    matched.append(item)
                    exact = True
            elif company_name:
                target = company_name.strip().upper()
                name = str(item.get("legal_name") or "").upper()
                ticker = str(item.get("ticker") or "").upper()
                if name == target or (ticker and ticker == target):
                    matched.insert(0, item)
                    exact = True
                elif target in name or all(tok in name for tok in target.split() if len(tok) >= 2):
                    matched.append(item)

        records: list[CompanyRecord] = []
        source_urls: list[str] = []
        for item in matched:
            state = item.get("state_of_incorporation")
            jurisdiction = f"US-{state}" if state else "US"
            identifiers: dict[str, str] = {}
            for key in ("cik", "lei", "ein", "ticker"):
                if item.get(key):
                    identifiers[key] = str(item[key])
            urls = [str(u) for u in (item.get("sec_url"), item.get("gleif_url")) if u]
            source_urls.extend(u for u in urls if u not in source_urls)

            records.append(
                CompanyRecord(
                    legal_name=str(item["legal_name"]),
                    registration_number=item.get("cik") or item.get("lei"),
                    jurisdiction_code=jurisdiction,
                    identifiers=identifiers,
                    entity_type=item.get("entity_type"),
                    sic_codes=list(item.get("sic_codes") or []),
                    registration_date=item.get("registration_date"),
                    registered_address=item.get("registered_address"),
                    state_or_province=state,
                    country_code="US",
                    officers=[],
                    pscs=[],
                    raw_status=item.get("raw_status"),
                    source_registry=self.registry_name,
                    source_urls=urls,
                    compliance=ComplianceStatus(
                        status=_normalize_gleif_status(item.get("raw_status")),
                        tax_id=item.get("ein"),
                        tax_clearance_valid=None,
                        annual_returns_up_to_date=True if item.get("cik") else None,
                        filings_last_updated=item.get("filings_last_updated"),
                        notes=list(item.get("notes") or []),
                    ),
                )
            )

        confidence = 0.97 if exact else (0.85 if records else 0.0)
        jurisdiction = records[0].jurisdiction_code if records else "US"
        return AdapterResult(
            records=records,
            confidence=confidence,
            fetched_at=now,
            warnings=[US_COVERAGE_WARNING],
            source_urls=source_urls,
            jurisdiction_code=jurisdiction,
        )
