from __future__ import annotations

import asyncio
import json
import os
import re
from collections.abc import Sequence
from datetime import datetime, timezone
from typing import Any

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

SG_ACRA_DATASTORE_URL = "https://data.gov.sg/api/action/datastore_search"
SG_ACRA_RESOURCE_ID = "d_3f960c10fed6145404ca7b821f263b87"
SG_ACRA_PUBLIC_URL = f"https://data.gov.sg/datasets/{SG_ACRA_RESOURCE_ID}/view"
SG_ACRA_SOURCE_NAME = "ACRA Open Data (data.gov.sg)"
SG_ACRA_DEFAULT_TIMEOUT = 10.0
SG_ACRA_CACHE_TTL_SECONDS = 86400  # 24 hours (ACRA updates dataset monthly)

_NON_ALNUM_RE = re.compile(r"[^A-Z0-9]")
UEN_REGEX = re.compile(r"^(\d{8}[A-Z]|\d{9}[A-Z]|[TSR]\d{2}[A-Z]{2}\d{4}[A-Z])$")

SG_OPEN_DATA_WARNING = (
    "ACRA Open Data (data.gov.sg) provides basic entity registration metadata updated monthly; "
    "officers, shareholders, and paid-up capital are not included."
)


def normalize_sg_token(raw: str) -> str:
    """Strip non-alphanumeric characters and uppercase for Singapore UEN matching."""
    return _NON_ALNUM_RE.sub("", raw.strip().upper())


def is_valid_uen(cleaned: str) -> bool:
    """Return True if a normalized alphanumeric uppercase token matches Singapore UEN format."""
    return bool(UEN_REGEX.match(cleaned))


def _normalize_sg_status(raw_status: str | None) -> ComplianceState:
    if not raw_status:
        return "UNKNOWN"
    upper = raw_status.strip().upper()
    if any(token in upper for token in ("LIVE", "REGISTERED", "ACTIVE")):
        return "ACTIVE"
    if any(
        token in upper
        for token in ("STRUCK", "DISSOLV", "CANCEL", "CEASED", "TERMINAT", "REMOVED", "CONVERTED")
    ):
        return "DISSOLVED"
    if any(token in upper for token in ("LIQUIDAT", "RECEIVER", "JUDICIAL", "SUSPEND")):
        return "SUSPENDED"
    if "INACTIVE" in upper or "DORMANT" in upper:
        return "INACTIVE"
    if "PEND" in upper:
        return "PENDING"
    return "UNKNOWN"


def _format_sg_address(record: dict[str, Any]) -> str | None:
    street = str(record.get("reg_street_name") or "").strip()
    postal = str(record.get("reg_postal_code") or "").strip()
    parts = [p for p in (street, f"Singapore {postal}".strip() if postal else "") if p]
    if not parts:
        return None
    if postal:
        return ", ".join(parts)
    return f"{parts[0]}, Singapore"


class SingaporeACRAAdapter(RegistryAdapter):
    """Singapore ACRA Open Data adapter via data.gov.sg CKAN datastore API (`SG`)."""

    region_code: str = "SG"
    region_name: str = "Singapore"
    registry_name: str = SG_ACRA_SOURCE_NAME
    adapter_version: str = "1.0.0"
    coverage_level: CoverageLevel = CoverageLevel.OPEN_DATA_BASIC
    cache_ttl_seconds: int | None = SG_ACRA_CACHE_TTL_SECONDS
    base_url: str = SG_ACRA_DATASTORE_URL
    allowed_hosts: tuple[str, ...] = ("data.gov.sg",)
    supported_lookup_types: tuple[LookupQueryType, ...] = (
        "company_name",
        "registration_number",
    )

    def __init__(
        self,
        *,
        http_client: httpx.AsyncClient,
        browser: Any | None = None,
        semaphore: asyncio.Semaphore | None = None,
        timeout_seconds: float = SG_ACRA_DEFAULT_TIMEOUT,
        mock_mode: bool = False,
        api_key: str | None = None,
        sensitive_values: Sequence[str] = (),
        max_retries: int = 2,
        backoff_base_seconds: float = 0.25,
    ) -> None:
        resolved_key = (
            os.getenv("DATA_GOV_SG_API_KEY", "") if api_key is None else api_key
        ).strip()
        all_secrets = tuple(s for s in (*sensitive_values, resolved_key) if s)
        super().__init__(
            http_client=http_client,
            browser=browser,
            semaphore=semaphore or asyncio.Semaphore(4),
            timeout_seconds=min(timeout_seconds, SG_ACRA_DEFAULT_TIMEOUT),
            mock_mode=mock_mode,
            sensitive_values=all_secrets,
            max_retries=max_retries,
            backoff_base_seconds=backoff_base_seconds,
        )
        self.api_key = resolved_key

    async def lookup_by_reg_number(
        self,
        reg_number: str,
        *,
        include_officers: bool = False,
        limit: int = 1,
    ) -> AdapterResult:
        return await self._lookup(reg_number, limit=limit)

    async def search_by_name(
        self,
        company_name: str,
        *,
        include_officers: bool = False,
        limit: int = 10,
    ) -> AdapterResult:
        return await self._lookup(company_name, limit=limit)

    async def _lookup(self, query: str, *, limit: int = 10) -> AdapterResult:
        cleaned_token = normalize_sg_token(query)
        uen_match = is_valid_uen(cleaned_token)
        bounded_limit = 1 if uen_match else max(1, min(int(limit), 20))

        if self.mock_mode:
            return self._mock_lookup(
                raw_query=query,
                cleaned_token=cleaned_token,
                is_uen=uen_match,
                limit=bounded_limit,
            )

        now = datetime.now(timezone.utc)
        params: dict[str, Any] = {
            "resource_id": SG_ACRA_RESOURCE_ID,
            "limit": bounded_limit,
        }
        if uen_match:
            params["filters"] = json.dumps({"uen": cleaned_token})
        else:
            params["q"] = query.strip()

        headers: dict[str, str] = {"Accept": "application/json"}
        if self.api_key:
            headers["x-api-key"] = self.api_key

        operation = "sg_acra_uen_lookup" if uen_match else "sg_acra_name_search"
        try:
            response = await self._request_with_retry(
                "GET",
                SG_ACRA_DATASTORE_URL,
                operation=operation,
                headers=headers,
                params=params,
            )
            if response.status_code in {401, 403}:
                raise UpstreamUnavailableError(
                    "data.gov.sg rejected the configured DATA_GOV_SG_API_KEY; verify or clear DATA_GOV_SG_API_KEY.",
                    details={"region": "SG", "upstream_status": response.status_code},
                )
            response.raise_for_status()
            payload = self._parse_json(response)
        except Exception as exc:
            raise self.map_exception(exc, operation=operation) from exc

        if payload.get("success") is False:
            raise UpstreamUnavailableError(
                "ACRA Open Data API (data.gov.sg) reported an unsuccessful datastore response.",
                details={"region": "SG", "operation": operation},
            )

        result_obj = payload.get("result")
        raw_records = result_obj.get("records") if isinstance(result_obj, dict) else []
        if not isinstance(raw_records, list):
            raise UpstreamParseError(
                "Unexpected records payload returned by ACRA Open Data API (data.gov.sg).",
                details={"region": "SG"},
            )

        records = [
            self._normalize_record(item)
            for item in raw_records[:bounded_limit]
            if isinstance(item, dict) and (item.get("entity_name") or item.get("uen"))
        ]
        confidence = self._compute_confidence(records, raw_query=query, is_uen=uen_match)
        return AdapterResult(
            records=records,
            confidence=confidence,
            fetched_at=now,
            warnings=[SG_OPEN_DATA_WARNING],
            source_urls=[SG_ACRA_PUBLIC_URL] if records else [],
            jurisdiction_code="SG",
        )

    def _parse_json(self, response: httpx.Response) -> dict[str, Any]:
        try:
            data = response.json()
        except ValueError as exc:
            raise UpstreamParseError(
                "Invalid JSON returned by ACRA Open Data API (data.gov.sg).",
                details={"region": "SG"},
            ) from exc
        if not isinstance(data, dict):
            raise UpstreamParseError(
                "Unexpected JSON structure returned by ACRA Open Data API (data.gov.sg).",
                details={"region": "SG"},
            )
        return data

    def _normalize_record(self, item: dict[str, Any]) -> CompanyRecord:
        uen = str(item.get("uen") or "").strip().upper() or None
        entity_name = str(item.get("entity_name") or "").strip() or (uen or "UNKNOWN ENTITY")
        entity_type = (
            str(item.get("entity_type_description") or item.get("entity_type") or "").strip()
            or None
        )
        raw_status = str(item.get("entity_status_description") or "").strip() or None
        norm_status = _normalize_sg_status(raw_status)
        reg_date = str(item.get("registration_incorporation_date") or "").strip()[:10] or None
        issuance_agency = str(item.get("issuance_agency_desc") or "").strip() or None

        identifiers: dict[str, str] = {}
        if uen:
            identifiers["uen"] = uen

        notes: list[str] = []
        if issuance_agency:
            notes.append(f"UEN issued by {issuance_agency}")

        return CompanyRecord(
            legal_name=entity_name,
            registration_number=uen,
            jurisdiction_code="SG",
            identifiers=identifiers,
            entity_type=entity_type,
            sic_codes=[],
            registration_date=reg_date,
            registered_address=_format_sg_address(item),
            state_or_province=None,
            country_code="SG",
            officers=[],
            pscs=[],
            raw_status=raw_status,
            issuance_agency=issuance_agency,
            source_registry=SG_ACRA_SOURCE_NAME,
            source_urls=[SG_ACRA_PUBLIC_URL],
            compliance=ComplianceStatus(
                status=norm_status,
                tax_id=None,
                tax_clearance_valid=None,
                annual_returns_up_to_date=None,
                filings_last_updated=None,
                notes=notes,
            ),
        )

    def _mock_lookup(
        self,
        *,
        raw_query: str,
        cleaned_token: str,
        is_uen: bool,
        limit: int,
    ) -> AdapterResult:
        now = datetime.now(timezone.utc)
        fixtures: list[dict[str, Any]] = load_fixture_json("sg_acra.json")
        matched: list[dict[str, Any]] = []

        if is_uen:
            for item in fixtures:
                if normalize_sg_token(str(item.get("uen") or "")) == cleaned_token:
                    matched.append(item)
                    break
        else:
            target = raw_query.strip().upper()
            for item in fixtures:
                name = str(item.get("entity_name") or "").upper()
                if name == target:
                    matched.insert(0, item)
                elif target in name or all(tok in name for tok in target.split() if len(tok) >= 2):
                    matched.append(item)

        records = [self._normalize_record(item) for item in matched[:limit]]
        confidence = self._compute_confidence(records, raw_query=raw_query, is_uen=is_uen)
        return AdapterResult(
            records=records,
            confidence=confidence,
            fetched_at=now,
            warnings=[SG_OPEN_DATA_WARNING],
            source_urls=[SG_ACRA_PUBLIC_URL] if records else [],
            jurisdiction_code="SG",
        )

    @staticmethod
    def _compute_confidence(
        records: list[CompanyRecord],
        *,
        raw_query: str,
        is_uen: bool,
    ) -> float:
        if not records:
            return 0.0
        if is_uen:
            return 0.99
        target = raw_query.strip().upper()
        if any(rec.legal_name.upper() == target for rec in records):
            return 0.95
        return 0.85 if len(records) == 1 else 0.78
