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
    UpstreamUnavailableError,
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

_NON_ALNUM_RE = re.compile(r"[^A-Z0-9]")

_ENTITY_TYPE_MAP = {
    "ltd": "PRIVATE_COMPANY_LIMITED_BY_SHARES",
    "plc": "PUBLIC_LIMITED_COMPANY",
    "llp": "LIMITED_LIABILITY_PARTNERSHIP",
    "private-limited-guarant-nsc": "PRIVATE_LIMITED_BY_GUARANTEE",
    "oversea-company": "OVERSEAS_COMPANY",
    "royal-charter": "ROYAL_CHARTER_COMPANY",
}


def _normalize_gb_company_number(raw: str) -> str:
    cleaned = _NON_ALNUM_RE.sub("", raw.strip().upper())
    if cleaned.isdigit() and len(cleaned) < 8:
        return cleaned.zfill(8)
    return cleaned


def _normalize_gb_status(raw_status: str | None) -> ComplianceState:
    if not raw_status:
        return "UNKNOWN"
    lower = raw_status.strip().lower()
    if lower == "active":
        return "ACTIVE"
    if lower in {"dissolved", "converted-closed", "closed", "removed"}:
        return "DISSOLVED"
    if lower in {"liquidation", "receivership", "administration", "insolvency-proceedings", "voluntary-arrangement"}:
        return "SUSPENDED"
    if lower in {"open", "registered"}:
        return "ACTIVE"
    return "UNKNOWN"


def _format_ch_address(address: dict[str, Any] | None) -> tuple[str | None, str | None]:
    if not isinstance(address, dict):
        return (None, None)
    parts = [
        str(address.get(key)).strip()
        for key in (
            "premises",
            "address_line_1",
            "address_line_2",
            "locality",
            "region",
            "postal_code",
            "country",
        )
        if address.get(key) and str(address.get(key)).strip()
    ]
    state = str(address.get("region") or address.get("locality") or "").strip() or None
    return (", ".join(parts) if parts else None, state)


def _public_profile_url(company_number: str) -> str:
    return f"https://find-and-update.company-information.service.gov.uk/company/{quote(company_number)}"


class UKCompaniesHouseAdapter(RegistryAdapter):
    """Official UK Companies House REST API adapter (`GB`)."""

    region_code: str = "GB"
    region_name: str = "United Kingdom"
    registry_name: str = "Companies House (UK)"
    adapter_version: str = "1.0.0"
    coverage_level: CoverageLevel = CoverageLevel.FULL_REGISTRY
    base_url: str = "https://api.company-information.service.gov.uk"
    allowed_hosts: tuple[str, ...] = ("api.company-information.service.gov.uk",)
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
        api_key: str = "",
        sensitive_values: Sequence[str] = (),
        max_retries: int = 2,
        backoff_base_seconds: float = 0.25,
    ) -> None:
        all_secrets = tuple(s for s in (*sensitive_values, api_key) if s)
        super().__init__(
            http_client=http_client,
            browser=browser,
            semaphore=semaphore,
            timeout_seconds=timeout_seconds,
            mock_mode=mock_mode,
            sensitive_values=all_secrets,
            max_retries=max_retries,
            backoff_base_seconds=backoff_base_seconds,
        )
        self.api_key = api_key.strip()

    async def lookup_by_reg_number(
        self,
        reg_number: str,
        *,
        include_officers: bool = False,
    ) -> AdapterResult:
        normalized_num = _normalize_gb_company_number(reg_number)
        if self.mock_mode:
            return self._mock_lookup_by_number(normalized_num, include_officers=include_officers)

        self._ensure_api_key()
        now = datetime.now(timezone.utc)
        url = f"{self.base_url}/company/{quote(normalized_num)}"

        try:
            response = await self._request_with_retry(
                "GET",
                url,
                operation="gb_company_profile",
                auth=(self.api_key, ""),
                headers={"Accept": "application/json"},
            )
            if response.status_code == 404:
                return AdapterResult(
                    records=[],
                    confidence=0.0,
                    fetched_at=now,
                    jurisdiction_code="GB",
                )
            if response.status_code in {401, 403}:
                raise UpstreamUnavailableError(
                    "Companies House rejected API credentials; verify COMPANIES_HOUSE_API_KEY.",
                    details={"region": "GB", "upstream_status": response.status_code},
                )
            response.raise_for_status()
            profile = self._parse_json(response, context="company profile")
        except Exception as exc:
            raise self.map_exception(exc, operation="gb_company_profile") from exc

        warnings: list[str] = []
        officers: list[str] = []
        pscs: list[str] = []
        if include_officers:
            officers, pscs, sub_warnings = await self._fetch_officers_and_pscs(normalized_num)
            warnings.extend(sub_warnings)

        record = self._normalize_profile(profile, officers=officers, pscs=pscs)
        return AdapterResult(
            records=[record],
            confidence=0.99,
            fetched_at=now,
            warnings=warnings,
            source_urls=list(record.source_urls),
            jurisdiction_code="GB",
        )

    async def search_by_name(
        self,
        company_name: str,
        *,
        include_officers: bool = False,
    ) -> AdapterResult:
        if self.mock_mode:
            return self._mock_search_by_name(company_name, include_officers=include_officers)

        self._ensure_api_key()
        now = datetime.now(timezone.utc)
        url = f"{self.base_url}/search/companies"

        try:
            response = await self._request_with_retry(
                "GET",
                url,
                operation="gb_company_search",
                auth=(self.api_key, ""),
                headers={"Accept": "application/json"},
                params={"q": company_name, "items_per_page": 10},
            )
            if response.status_code in {401, 403}:
                raise UpstreamUnavailableError(
                    "Companies House rejected API credentials; verify COMPANIES_HOUSE_API_KEY.",
                    details={"region": "GB", "upstream_status": response.status_code},
                )
            response.raise_for_status()
            payload = self._parse_json(response, context="company search")
        except Exception as exc:
            raise self.map_exception(exc, operation="gb_company_search") from exc

        items = payload.get("items") if isinstance(payload, dict) else []
        if not isinstance(items, list) or not items:
            return AdapterResult(records=[], confidence=0.0, fetched_at=now, jurisdiction_code="GB")

        records: list[CompanyRecord] = []
        warnings: list[str] = []
        source_urls: list[str] = []

        for idx, item in enumerate(items[:10]):
            if not isinstance(item, dict):
                continue
            comp_num = str(item.get("company_number") or "").strip()
            officers: list[str] = []
            pscs: list[str] = []
            if include_officers and idx == 0 and comp_num:
                officers, pscs, sub_warnings = await self._fetch_officers_and_pscs(comp_num)
                warnings.extend(sub_warnings)

            rec = self._normalize_search_item(item, officers=officers, pscs=pscs)
            records.append(rec)
            for src in rec.source_urls:
                if src not in source_urls:
                    source_urls.append(src)

        exact = any(rec.legal_name.upper() == company_name.strip().upper() for rec in records)
        confidence = 0.95 if exact else (0.85 if len(records) == 1 else 0.78)
        return AdapterResult(
            records=records,
            confidence=confidence,
            fetched_at=now,
            warnings=warnings,
            source_urls=source_urls,
            jurisdiction_code="GB",
        )

    def _ensure_api_key(self) -> None:
        if not self.api_key:
            raise UpstreamUnavailableError(
                "COMPANIES_HOUSE_API_KEY is not configured for live GB registry lookups.",
                details={"region": "GB", "error_hint": "COMPANIES_HOUSE_API_KEY_MISSING"},
            )

    def _parse_json(self, response: httpx.Response, *, context: str) -> dict[str, Any]:
        try:
            data = response.json()
        except ValueError as exc:
            raise UpstreamParseError(
                f"Invalid JSON returned by Companies House for {context}.",
                details={"region": "GB"},
            ) from exc
        if not isinstance(data, dict):
            raise UpstreamParseError(
                f"Unexpected response structure from Companies House for {context}.",
                details={"region": "GB"},
            )
        return data

    async def _fetch_officers_and_pscs(
        self,
        company_number: str,
    ) -> tuple[list[str], list[str], list[str]]:
        officers: list[str] = []
        pscs: list[str] = []
        warnings: list[str] = []

        # Officers
        try:
            resp = await self._request_with_retry(
                "GET",
                f"{self.base_url}/company/{quote(company_number)}/officers",
                operation="gb_company_officers",
                auth=(self.api_key, ""),
                headers={"Accept": "application/json"},
                params={"items_per_page": 20},
            )
            if resp.status_code == 200:
                data = self._parse_json(resp, context="officers")
                officers = self._format_officers(data.get("items") or [])
        except Exception as exc:
            logger.warning(
                "GB officers enrichment failed for %s: %s",
                company_number,
                self._redact(str(exc)),
            )
            warnings.append("Officers summary could not be retrieved from Companies House.")

        # Persons with Significant Control (PSCs)
        try:
            resp = await self._request_with_retry(
                "GET",
                f"{self.base_url}/company/{quote(company_number)}/persons-with-significant-control",
                operation="gb_company_pscs",
                auth=(self.api_key, ""),
                headers={"Accept": "application/json"},
                params={"items_per_page": 20},
            )
            if resp.status_code == 200:
                data = self._parse_json(resp, context="pscs")
                pscs = self._format_pscs(data.get("items") or [])
        except Exception as exc:
            logger.warning(
                "GB PSC enrichment failed for %s: %s",
                company_number,
                self._redact(str(exc)),
            )
            warnings.append("PSC summary could not be retrieved from Companies House.")

        return officers, pscs, warnings

    @staticmethod
    def _format_officers(items: list[Any]) -> list[str]:
        formatted: list[str] = []
        for item in items:
            if not isinstance(item, dict) or item.get("resigned_on"):
                continue
            name = str(item.get("name") or "").strip()
            role = str(item.get("officer_role") or "").strip()
            if name:
                formatted.append(f"{name} ({role})" if role else name)
        return formatted

    @staticmethod
    def _format_pscs(items: list[Any]) -> list[str]:
        formatted: list[str] = []
        for item in items:
            if not isinstance(item, dict) or item.get("ceased_on"):
                continue
            name = str(item.get("name") or "").strip()
            controls = item.get("natures_of_control") or []
            if name:
                if isinstance(controls, list) and controls:
                    formatted.append(f"{name} ({', '.join(str(c) for c in controls[:2])})")
                else:
                    formatted.append(name)
        return formatted

    def _normalize_profile(
        self,
        profile: dict[str, Any],
        *,
        officers: list[str],
        pscs: list[str],
    ) -> CompanyRecord:
        comp_num = str(profile.get("company_number") or "").strip()
        raw_status = str(profile.get("company_status") or "").strip() or None
        status = _normalize_gb_status(raw_status)
        address, state = _format_ch_address(profile.get("registered_office_address"))

        raw_type = str(profile.get("type") or "").strip().lower()
        entity_type = _ENTITY_TYPE_MAP.get(raw_type, raw_type.upper() if raw_type else None)

        accounts = profile.get("accounts") if isinstance(profile.get("accounts"), dict) else {}
        conf_stmt = (
            profile.get("confirmation_statement")
            if isinstance(profile.get("confirmation_statement"), dict)
            else {}
        )
        accounts_overdue = accounts.get("overdue")
        conf_overdue = conf_stmt.get("overdue")

        annual_up_to_date: bool | None = None
        notes: list[str] = []
        if accounts_overdue is not None or conf_overdue is not None:
            overdue = bool(accounts_overdue) or bool(conf_overdue)
            annual_up_to_date = not overdue
            if overdue:
                notes.append("Accounts or confirmation statement marked overdue at Companies House")
            else:
                notes.append("Accounts and confirmation statement up to date")

        last_filing = (
            conf_stmt.get("last_made_up_to")
            or (accounts.get("last_accounts") or {}).get("made_up_to")
            if isinstance(accounts.get("last_accounts"), dict)
            else conf_stmt.get("last_made_up_to")
        )
        sic_codes = [str(code).strip() for code in (profile.get("sic_codes") or []) if str(code).strip()]
        identifiers = {"company_number": comp_num} if comp_num else {}
        source_urls = [_public_profile_url(comp_num)] if comp_num else []

        return CompanyRecord(
            legal_name=str(profile.get("company_name") or "").strip() or comp_num,
            registration_number=comp_num or None,
            jurisdiction_code="GB",
            identifiers=identifiers,
            entity_type=entity_type,
            sic_codes=sic_codes,
            registration_date=str(profile.get("date_of_creation") or "").strip()[:10] or None,
            registered_address=address,
            state_or_province=state,
            country_code="GB",
            officers=officers,
            pscs=pscs,
            raw_status=raw_status,
            source_registry=self.registry_name,
            source_urls=source_urls,
            compliance=ComplianceStatus(
                status=status,
                tax_id=None,
                tax_clearance_valid=None,
                annual_returns_up_to_date=annual_up_to_date,
                filings_last_updated=str(last_filing).strip()[:10] if last_filing else None,
                notes=notes,
            ),
        )

    def _normalize_search_item(
        self,
        item: dict[str, Any],
        *,
        officers: list[str],
        pscs: list[str],
    ) -> CompanyRecord:
        comp_num = str(item.get("company_number") or "").strip()
        raw_status = str(item.get("company_status") or "").strip() or None
        status = _normalize_gb_status(raw_status)
        address_str = str(item.get("address_snippet") or "").strip() or None
        addr_dict = item.get("address") if isinstance(item.get("address"), dict) else None
        if not address_str and addr_dict:
            address_str, state = _format_ch_address(addr_dict)
        else:
            state = str((addr_dict or {}).get("region") or (addr_dict or {}).get("locality") or "").strip() or None

        raw_type = str(item.get("company_type") or "").strip().lower()
        entity_type = _ENTITY_TYPE_MAP.get(raw_type, raw_type.upper() if raw_type else None)
        identifiers = {"company_number": comp_num} if comp_num else {}
        source_urls = [_public_profile_url(comp_num)] if comp_num else []

        return CompanyRecord(
            legal_name=str(item.get("title") or "").strip() or comp_num,
            registration_number=comp_num or None,
            jurisdiction_code="GB",
            identifiers=identifiers,
            entity_type=entity_type,
            sic_codes=[],
            registration_date=str(item.get("date_of_creation") or "").strip()[:10] or None,
            registered_address=address_str,
            state_or_province=state,
            country_code="GB",
            officers=officers,
            pscs=pscs,
            raw_status=raw_status,
            source_registry=self.registry_name,
            source_urls=source_urls,
            compliance=ComplianceStatus(
                status=status,
                tax_id=None,
                tax_clearance_valid=None,
                annual_returns_up_to_date=None,
                filings_last_updated=None,
                notes=[],
            ),
        )

    def _mock_lookup_by_number(
        self,
        normalized_num: str,
        *,
        include_officers: bool,
    ) -> AdapterResult:
        now = datetime.now(timezone.utc)
        fixtures: list[dict[str, Any]] = load_fixture_json("gb_companies_house.json")
        for item in fixtures:
            if _normalize_gb_company_number(str(item.get("company_number", ""))) == normalized_num:
                officers = self._format_officers(item.get("officers") or []) if include_officers else []
                pscs = self._format_pscs(item.get("pscs") or []) if include_officers else []
                record = self._normalize_profile(item, officers=officers, pscs=pscs)
                return AdapterResult(
                    records=[record],
                    confidence=0.99,
                    fetched_at=now,
                    source_urls=list(record.source_urls),
                    jurisdiction_code="GB",
                )
        return AdapterResult(records=[], confidence=0.0, fetched_at=now, jurisdiction_code="GB")

    def _mock_search_by_name(
        self,
        company_name: str,
        *,
        include_officers: bool,
    ) -> AdapterResult:
        now = datetime.now(timezone.utc)
        target = company_name.strip().upper()
        fixtures: list[dict[str, Any]] = load_fixture_json("gb_companies_house.json")

        matched: list[dict[str, Any]] = []
        exact_match = False
        for item in fixtures:
            name = str(item.get("company_name", "")).upper()
            if name == target:
                exact_match = True
                matched.insert(0, item)
            elif target in name or all(tok in name for tok in target.split() if len(tok) >= 2):
                matched.append(item)

        records: list[CompanyRecord] = []
        source_urls: list[str] = []
        for idx, item in enumerate(matched):
            officers = (
                self._format_officers(item.get("officers") or [])
                if include_officers and idx == 0
                else []
            )
            pscs = (
                self._format_pscs(item.get("pscs") or [])
                if include_officers and idx == 0
                else []
            )
            record = self._normalize_profile(item, officers=officers, pscs=pscs)
            records.append(record)
            source_urls.extend(src for src in record.source_urls if src not in source_urls)

        confidence = 0.96 if exact_match else (0.86 if records else 0.0)
        return AdapterResult(
            records=records,
            confidence=confidence,
            fetched_at=now,
            source_urls=source_urls,
            jurisdiction_code="GB",
        )
