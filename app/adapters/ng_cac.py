from __future__ import annotations

import logging
import re
from datetime import datetime, timezone
from typing import Any
from urllib.parse import urlencode

from bs4 import BeautifulSoup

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

_REG_PREFIX_RE = re.compile(r"^(?:RC|BN|IT)[\s\-]*", re.IGNORECASE)
_NON_ALNUM_RE = re.compile(r"[^A-Z0-9]")

_DEFAULT_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36"
    ),
    "Accept": "application/json, text/html;q=0.9, */*;q=0.8",
    "Accept-Language": "en-US,en;q=0.9",
}

_NG_PORTAL_URL = "https://search.cac.gov.ng/home"


def _build_ng_fixtures() -> list[CompanyRecord]:
    """Load deterministic Nigerian CAC registry fixture records from tests/fixtures/ng_cac.json."""
    registry = "Corporate Affairs Commission (CAC Nigeria)"
    raw_items: list[dict[str, Any]] = load_fixture_json("ng_cac.json")
    records: list[CompanyRecord] = []
    for item in raw_items:
        identifiers: dict[str, str] = {}
        if item.get("registration_number"):
            identifiers["registration_number"] = str(item["registration_number"])
        if item.get("tax_id"):
            identifiers["tax_id"] = str(item["tax_id"])
        records.append(
            CompanyRecord(
                legal_name=str(item["legal_name"]),
                registration_number=item.get("registration_number"),
                jurisdiction_code="NG",
                identifiers=identifiers,
                entity_type=item.get("entity_type"),
                sic_codes=[],
                registration_date=item.get("registration_date"),
                registered_address=item.get("registered_address"),
                state_or_province=item.get("state_or_province"),
                country_code="NG",
                officers=list(item.get("officers") or []),
                pscs=[],
                raw_status=item.get("raw_status"),
                source_registry=registry,
                source_urls=[_NG_PORTAL_URL],
                compliance=ComplianceStatus(
                    status=_normalize_status(item.get("raw_status")),
                    tax_id=item.get("tax_id"),
                    tax_clearance_valid=item.get("tax_clearance_valid"),
                    annual_returns_up_to_date=item.get("annual_returns_up_to_date"),
                    filings_last_updated=item.get("filings_last_updated"),
                    notes=list(item.get("notes") or []),
                ),
            )
        )
    return records


def _normalize_status(raw_status: str | None) -> ComplianceState:
    if not raw_status:
        return "UNKNOWN"
    upper = raw_status.strip().upper()
    if upper in {"ACTIVE", "REGISTERED", "IN GOOD STANDING"}:
        return "ACTIVE"
    if upper in {"INACTIVE", "DORMANT"}:
        return "INACTIVE"
    if "SUSPEND" in upper:
        return "SUSPENDED"
    if any(token in upper for token in ("DISSOLV", "STRUCK", "WOUND", "CANCEL", "DE-REG")):
        return "DISSOLVED"
    if "PEND" in upper:
        return "PENDING"
    return "UNKNOWN"


def _normalize_reg_token(value: str) -> str:
    return _NON_ALNUM_RE.sub("", value.upper())


class NigeriaCACAdapter(RegistryAdapter):
    """Nigeria Corporate Affairs Commission (CAC) public search adapter (`NG`)."""

    region_code: str = "NG"
    region_name: str = "Nigeria"
    registry_name: str = "Corporate Affairs Commission (CAC Nigeria)"
    adapter_version: str = "1.0.0"
    coverage_level: CoverageLevel = CoverageLevel.REGISTRY_ADAPTER_BETA
    base_url: str = "https://search.cac.gov.ng"
    allowed_hosts: tuple[str, ...] = ("search.cac.gov.ng", "icrp.cac.gov.ng")
    supported_lookup_types: tuple[LookupQueryType, ...] = (
        "company_name",
        "registration_number",
        "tax_id",
    )

    _API_SEARCH_URL = "https://icrp.cac.gov.ng/public-search/api/v1/search"
    _PORTAL_SEARCH_URL = _NG_PORTAL_URL

    async def search_by_name(
        self,
        company_name: str,
        *,
        include_officers: bool = False,
    ) -> AdapterResult:
        if self.mock_mode:
            return self._mock_search_by_name(company_name)
        return await self._live_lookup(query=company_name, mode="company_name")

    async def lookup_by_reg_number(
        self,
        reg_number: str,
        *,
        include_officers: bool = False,
    ) -> AdapterResult:
        if self.mock_mode:
            return self._mock_lookup_by_reg_number(reg_number)
        return await self._live_lookup(query=reg_number, mode="registration_number")

    async def lookup_by_tax_id(
        self,
        tax_id: str,
        *,
        include_officers: bool = False,
    ) -> AdapterResult:
        if self.mock_mode:
            return self._mock_lookup_by_tax_id(tax_id)
        return await self._live_lookup(query=tax_id, mode="tax_id")

    def _mock_search_by_name(self, company_name: str) -> AdapterResult:
        now = datetime.now(timezone.utc)
        target = company_name.strip().upper()
        fixtures = _build_ng_fixtures()

        exact = [rec for rec in fixtures if rec.legal_name.upper() == target]
        if exact:
            return AdapterResult(
                records=exact,
                confidence=0.96,
                fetched_at=now,
                source_urls=[_NG_PORTAL_URL],
                jurisdiction_code="NG",
            )

        partial = [
            rec
            for rec in fixtures
            if target in rec.legal_name.upper()
            or all(tok in rec.legal_name.upper() for tok in target.split() if len(tok) >= 2)
        ]
        if partial:
            return AdapterResult(
                records=partial,
                confidence=0.84,
                fetched_at=now,
                source_urls=[_NG_PORTAL_URL],
                jurisdiction_code="NG",
            )

        return AdapterResult(records=[], confidence=0.0, fetched_at=now, jurisdiction_code="NG")

    def _mock_lookup_by_reg_number(self, reg_number: str) -> AdapterResult:
        now = datetime.now(timezone.utc)
        target_full = _normalize_reg_token(reg_number)
        target_digits = _normalize_reg_token(_REG_PREFIX_RE.sub("", reg_number))

        matches: list[CompanyRecord] = []
        for rec in _build_ng_fixtures():
            if not rec.registration_number:
                continue
            rec_full = _normalize_reg_token(rec.registration_number)
            rec_digits = _normalize_reg_token(_REG_PREFIX_RE.sub("", rec.registration_number))
            if target_full == rec_full or (target_digits and target_digits == rec_digits):
                matches.append(rec)

        confidence = 0.98 if matches else 0.0
        return AdapterResult(
            records=matches,
            confidence=confidence,
            fetched_at=now,
            source_urls=[_NG_PORTAL_URL] if matches else [],
            jurisdiction_code="NG",
        )

    def _mock_lookup_by_tax_id(self, tax_id: str) -> AdapterResult:
        now = datetime.now(timezone.utc)
        target = _normalize_reg_token(tax_id)
        matches = [
            rec
            for rec in _build_ng_fixtures()
            if rec.compliance.tax_id and _normalize_reg_token(rec.compliance.tax_id) == target
        ]
        confidence = 0.97 if matches else 0.0
        return AdapterResult(
            records=matches,
            confidence=confidence,
            fetched_at=now,
            source_urls=[_NG_PORTAL_URL] if matches else [],
            jurisdiction_code="NG",
        )

    async def _live_lookup(self, *, query: str, mode: LookupQueryType) -> AdapterResult:
        """Query CAC via httpx first, falling back to Playwright Chromium when JS rendering is required."""
        now = datetime.now(timezone.utc)

        try:
            records = await self._fetch_via_httpx(query=query, mode=mode)
            if records is not None:
                confidence = self._compute_confidence(records, mode)
                return AdapterResult(
                    records=records,
                    confidence=confidence,
                    fetched_at=now,
                    source_urls=[_NG_PORTAL_URL] if records else [],
                    jurisdiction_code="NG",
                )
        except Exception as exc:
            mapped = self.map_exception(exc, operation=f"httpx_{mode}")
            if self.browser is None:
                raise mapped from exc
            logger.info(
                "NG CAC httpx lookup fell back to Playwright (%s): %s",
                mapped.error_code,
                mapped.message,
            )

        if self.browser is None:
            raise UpstreamUnavailableError(
                "Live CAC portal requires Playwright browser scraping, but browser runtime is unavailable.",
                details={"region": self.region_code},
            )

        try:
            records = await self._fetch_via_playwright(query=query, mode=mode)
            confidence = self._compute_confidence(records, mode)
            return AdapterResult(
                records=records,
                confidence=confidence,
                fetched_at=now,
                source_urls=[_NG_PORTAL_URL] if records else [],
                jurisdiction_code="NG",
            )
        except Exception as exc:
            raise self.map_exception(exc, operation=f"playwright_{mode}") from exc

    async def _fetch_via_httpx(
        self,
        *,
        query: str,
        mode: LookupQueryType,
    ) -> list[CompanyRecord] | None:
        search_term = query.strip()
        params = {"searchTerm": search_term}
        url = f"{self._API_SEARCH_URL}?{urlencode(params)}"

        response = await self._request_with_retry(
            "GET",
            url,
            operation=f"httpx_{mode}",
            headers=_DEFAULT_HEADERS,
        )

        if response.status_code == 404:
            return []
        if response.status_code >= 500:
            response.raise_for_status()

        content_type = response.headers.get("content-type", "").lower()
        if "application/json" in content_type:
            try:
                payload = response.json()
            except ValueError as exc:
                raise UpstreamParseError(
                    "Invalid JSON payload returned by CAC registry.",
                    details={"region": self.region_code},
                ) from exc
            return self._parse_cac_json(payload)

        if "text/html" in content_type:
            parsed = self._parse_cac_html(response.text)
            if parsed:
                return parsed
            return None

        response.raise_for_status()
        return None

    async def _fetch_via_playwright(
        self,
        *,
        query: str,
        mode: LookupQueryType,
    ) -> list[CompanyRecord]:
        portal_url = self._validate_outbound_url(self._PORTAL_SEARCH_URL)

        async with self.semaphore:
            return await self._run_with_timeout(
                self._scrape_cac_portal(portal_url, query=query),
                operation=f"playwright_{mode}",
            )

    async def _scrape_cac_portal(self, portal_url: str, *, query: str) -> list[CompanyRecord]:
        context = await self.browser.new_context(
            user_agent=_DEFAULT_HEADERS["User-Agent"],
            locale="en-US",
            java_script_enabled=True,
        )
        page = await context.new_page()
        timeout_ms = int(self.timeout_seconds * 1000)

        async def _filter_route(route: Any) -> None:
            if route.request.resource_type in {"image", "media", "font"}:
                await route.abort()
                return
            await route.continue_()

        try:
            await page.route("**/*", _filter_route)
            await page.goto(portal_url, wait_until="domcontentloaded", timeout=timeout_ms)

            search_input = page.locator("input[type='search'], input[type='text']").first
            await search_input.wait_for(state="visible", timeout=min(timeout_ms, 5000))
            await search_input.fill(query)
            await search_input.press("Enter")

            await page.wait_for_load_state("networkidle", timeout=min(timeout_ms, 8000))
            html = await page.content()
            return self._parse_cac_html(html)
        finally:
            await page.close()
            await context.close()

    def _parse_cac_json(self, payload: Any) -> list[CompanyRecord]:
        items: list[dict[str, Any]] = []
        if isinstance(payload, list):
            items = [item for item in payload if isinstance(item, dict)]
        elif isinstance(payload, dict):
            raw_data = payload.get("data") or payload.get("results") or payload.get("items")
            if isinstance(raw_data, list):
                items = [item for item in raw_data if isinstance(item, dict)]

        records: list[CompanyRecord] = []
        for item in items:
            legal_name = str(
                item.get("approvedName")
                or item.get("companyName")
                or item.get("name")
                or ""
            ).strip()
            if not legal_name:
                continue

            raw_status = str(item.get("status") or item.get("companyStatus") or "").strip() or None
            normalized_status = _normalize_status(raw_status)
            reg_num = item.get("rcNumber") or item.get("registrationNumber") or item.get("bnNumber")
            reg_str = str(reg_num).strip() if reg_num else None
            tax_id = str(item.get("taxId") or item.get("tin") or "").strip() or None

            identifiers: dict[str, str] = {}
            if reg_str:
                identifiers["registration_number"] = reg_str
            if tax_id:
                identifiers["tax_id"] = tax_id

            records.append(
                CompanyRecord(
                    legal_name=legal_name,
                    registration_number=reg_str,
                    jurisdiction_code="NG",
                    identifiers=identifiers,
                    entity_type=str(item.get("classification") or item.get("entityType") or "").strip()
                    or None,
                    sic_codes=[],
                    registration_date=str(
                        item.get("registrationDate") or item.get("dateOfIncorporation") or ""
                    ).strip()[:10]
                    or None,
                    registered_address=str(item.get("address") or item.get("branchAddress") or "").strip()
                    or None,
                    state_or_province=str(item.get("state") or "").strip() or None,
                    country_code=self.region_code,
                    officers=[
                        str(o).strip()
                        for o in (item.get("officers") or item.get("directors") or [])
                        if str(o).strip()
                    ],
                    pscs=[],
                    raw_status=raw_status,
                    source_registry=self.registry_name,
                    source_urls=[_NG_PORTAL_URL],
                    compliance=ComplianceStatus(
                        status=normalized_status,
                        tax_id=tax_id,
                        tax_clearance_valid=True if normalized_status == "ACTIVE" else None,
                        annual_returns_up_to_date=True if normalized_status == "ACTIVE" else None,
                        filings_last_updated=str(item.get("lastFilingDate") or "").strip()[:10] or None,
                        notes=[],
                    ),
                )
            )
        return records

    def _parse_cac_html(self, html: str) -> list[CompanyRecord]:
        """Parse CAC search result cards or table rows from portal HTML."""
        soup = BeautifulSoup(html, "html.parser")
        records: list[CompanyRecord] = []

        cards = soup.select(".company-card, .search-result-item, [data-company-record]")
        for card in cards:
            name_el = card.select_one(".company-name, h3, h4, [data-field='name']")
            if not name_el:
                continue
            legal_name = " ".join(name_el.get_text(" ", strip=True).split())
            if not legal_name:
                continue

            rc_el = card.select_one(".rc-number, [data-field='rc']")
            status_el = card.select_one(".status, .badge, [data-field='status']")
            addr_el = card.select_one(".address, [data-field='address']")
            date_el = card.select_one(".reg-date, [data-field='date']")

            reg_num = rc_el.get_text(" ", strip=True) if rc_el else None
            raw_status = status_el.get_text(" ", strip=True) if status_el else None
            normalized_status = _normalize_status(raw_status)
            records.append(
                CompanyRecord(
                    legal_name=legal_name,
                    registration_number=reg_num,
                    jurisdiction_code="NG",
                    identifiers={"registration_number": reg_num} if reg_num else {},
                    entity_type=None,
                    sic_codes=[],
                    registration_date=date_el.get_text(" ", strip=True)[:10] if date_el else None,
                    registered_address=addr_el.get_text(" ", strip=True) if addr_el else None,
                    state_or_province=None,
                    country_code=self.region_code,
                    officers=[],
                    pscs=[],
                    raw_status=raw_status,
                    source_registry=self.registry_name,
                    source_urls=[_NG_PORTAL_URL],
                    compliance=ComplianceStatus(
                        status=normalized_status,
                        tax_id=None,
                        tax_clearance_valid=None,
                        annual_returns_up_to_date=True if normalized_status == "ACTIVE" else None,
                        filings_last_updated=None,
                        notes=[],
                    ),
                )
            )

        if records:
            return records

        for row in soup.select("table tbody tr"):
            cells = [cell.get_text(" ", strip=True) for cell in row.select("td")]
            if len(cells) < 2 or not cells[0]:
                continue
            reg_num = cells[1] or None
            raw_status = cells[2] if len(cells) >= 3 else None
            normalized_status = _normalize_status(raw_status)
            records.append(
                CompanyRecord(
                    legal_name=cells[0],
                    registration_number=reg_num,
                    jurisdiction_code="NG",
                    identifiers={"registration_number": reg_num} if reg_num else {},
                    entity_type=None,
                    sic_codes=[],
                    registration_date=None,
                    registered_address=cells[3] if len(cells) >= 4 and cells[3] else None,
                    state_or_province=None,
                    country_code=self.region_code,
                    officers=[],
                    pscs=[],
                    raw_status=raw_status,
                    source_registry=self.registry_name,
                    source_urls=[_NG_PORTAL_URL],
                    compliance=ComplianceStatus(
                        status=normalized_status,
                        tax_id=None,
                        tax_clearance_valid=None,
                        annual_returns_up_to_date=None,
                        filings_last_updated=None,
                        notes=[],
                    ),
                )
            )
        return records

    @staticmethod
    def _compute_confidence(records: list[CompanyRecord], mode: LookupQueryType) -> float:
        if not records:
            return 0.0
        if mode in {"registration_number", "tax_id"}:
            return 0.95 if len(records) == 1 else 0.85
        return 0.85 if len(records) == 1 else 0.75
