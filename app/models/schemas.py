from __future__ import annotations

from datetime import datetime
from enum import Enum
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from app.core.security import sanitize_text

LookupQueryType = Literal["company_name", "registration_number", "tax_id", "lei"]
ComplianceState = Literal["ACTIVE", "INACTIVE", "SUSPENDED", "DISSOLVED", "PENDING", "UNKNOWN"]

MAX_COMPANY_NAME_LENGTH = 160
MAX_IDENTIFIER_LENGTH = 64

DEFAULT_DISCLAIMER = (
    "Informational use only. Data is aggregated from public business registries, VAT validation "
    "services, and LEI directories on an as-is basis without warranty of completeness or timeliness. "
    "This API does not provide legal advice, statutory certificates of good standing, regulated "
    "KYB/AML/KYC verification, or credit bureau reporting."
)


class CoverageLevel(str, Enum):
    """Honest disclosure of data coverage exposed by each regional registry adapter."""

    FULL_REGISTRY = "full_registry"
    PUBLIC_FILINGS_ONLY = "public_filings_only"
    VAT_AND_ENTITY_CHECK = "vat_and_entity_check"
    OPEN_DATA_BASIC = "open_data_basic"
    REGISTRY_ADAPTER_BETA = "registry_adapter_beta"


class LookupRequest(BaseModel):
    """Unified request payload for regional business registry and compliance lookups."""

    model_config = ConfigDict(
        extra="forbid",
        json_schema_extra={
            "examples": [
                {
                    "region": "GB",
                    "registration_number": "00048839",
                    "include_officers": True,
                },
                {
                    "region": "US",
                    "company_name": "Apple Inc.",
                },
                {
                    "region": "EU",
                    "tax_id": "DE811128135",
                },
                {
                    "region": "NG",
                    "registration_number": "RC-1334432",
                },
                {
                    "region": "SG",
                    "registration_number": "201201936C",
                },
            ]
        },
    )

    region: str = Field(
        ...,
        min_length=2,
        max_length=10,
        description="Region code (e.g., GB, US, EU, NG, SG). Must be enabled in ALLOWED_REGIONS.",
        examples=["GB", "US", "EU", "NG", "SG"],
    )
    company_name: str | None = Field(
        default=None,
        max_length=MAX_COMPANY_NAME_LENGTH,
        description="Company or legal entity name to search in the regional registry.",
        examples=["Barclays PLC", "Apple Inc.", "Paystack Payments Limited"],
    )
    registration_number: str | None = Field(
        default=None,
        max_length=MAX_IDENTIFIER_LENGTH,
        description="Official registry number (e.g., UK company number 00048839, US CIK 0000320193, NG RC-1334432).",
        examples=["00048839", "0000320193", "RC-1334432"],
    )
    tax_id: str | None = Field(
        default=None,
        max_length=MAX_IDENTIFIER_LENGTH,
        description="Regional tax/VAT identifier (e.g., EU VAT DE811128135, Nigerian TIN, US EIN).",
        examples=["DE811128135", "TIN-20161334432-0001"],
    )
    lei: str | None = Field(
        default=None,
        max_length=MAX_IDENTIFIER_LENGTH,
        description="20-character Legal Entity Identifier (ISO 17442) for GLEIF entity resolution.",
        examples=["HWUPKR0MPOU8FGXBT394"],
    )
    include_officers: bool = Field(
        default=False,
        description="When true and supported by the regional adapter (e.g., GB Companies House), fetch officers and PSC summaries.",
        examples=[False, True],
    )
    limit: int = Field(
        default=10,
        ge=1,
        le=20,
        description="Maximum number of results to return for keyword searches (clamped to 1 for exact identifier lookups and <= 20 for searches).",
        examples=[10],
    )

    @field_validator("region", mode="before")
    @classmethod
    def _clean_region(cls, value: object) -> str:
        if not isinstance(value, str):
            raise ValueError("region must be a string.")
        cleaned = sanitize_text(value, max_length=10).upper()
        if not cleaned:
            raise ValueError("region must not be empty.")
        return cleaned

    @field_validator("company_name", mode="before")
    @classmethod
    def _clean_company_name(cls, value: object) -> str | None:
        if value is None:
            return None
        if not isinstance(value, str):
            raise ValueError("company_name must be a string.")
        cleaned = sanitize_text(value, max_length=MAX_COMPANY_NAME_LENGTH + 1)
        if len(cleaned) > MAX_COMPANY_NAME_LENGTH:
            raise ValueError(
                f"company_name exceeds maximum allowed length of {MAX_COMPANY_NAME_LENGTH} characters."
            )
        return cleaned or None

    @field_validator("registration_number", "tax_id", "lei", mode="before")
    @classmethod
    def _clean_identifier(cls, value: object) -> str | None:
        if value is None:
            return None
        if not isinstance(value, str):
            raise ValueError("Identifier must be a string.")
        cleaned = sanitize_text(value, max_length=MAX_IDENTIFIER_LENGTH + 1)
        if len(cleaned) > MAX_IDENTIFIER_LENGTH:
            raise ValueError(
                f"Identifier exceeds maximum allowed length of {MAX_IDENTIFIER_LENGTH} characters."
            )
        return cleaned or None

    @model_validator(mode="after")
    def _validate_at_least_one_identifier(self) -> "LookupRequest":
        provided = [
            field
            for field in (self.company_name, self.registration_number, self.tax_id, self.lei)
            if field is not None
        ]
        if not provided:
            raise ValueError(
                "Provide at least one of 'company_name', 'registration_number', 'tax_id', or 'lei'."
            )
        return self

    def resolve_query(self) -> tuple[LookupQueryType, str]:
        """Determine primary lookup strategy in order of specificity."""
        if self.registration_number:
            return ("registration_number", self.registration_number)
        if self.tax_id:
            return ("tax_id", self.tax_id)
        if self.lei:
            return ("lei", self.lei)
        assert self.company_name is not None
        return ("company_name", self.company_name)


class ComplianceStatus(BaseModel):
    """Normalized regulatory and tax compliance signals."""

    model_config = ConfigDict(extra="forbid")

    status: ComplianceState = Field(
        ...,
        description="Normalized registry standing.",
        examples=["ACTIVE"],
    )
    tax_id: str | None = Field(
        default=None,
        description="Tax or VAT identification number associated with the entity, if available.",
        examples=["DE811128135"],
    )
    tax_clearance_valid: bool | None = Field(
        default=None,
        description="Whether tax or VAT registration appears valid based on official registry signals.",
        examples=[True],
    )
    annual_returns_up_to_date: bool | None = Field(
        default=None,
        description="Whether mandatory annual filings or confirmation statements are up to date.",
        examples=[True],
    )
    filings_last_updated: str | None = Field(
        default=None,
        description="ISO-8601 date of the latest observed compliance filing.",
        examples=["2026-06-15"],
    )
    notes: list[str] = Field(
        default_factory=list,
        description="Additional normalized compliance notes or flags.",
    )


class CompanyRecord(BaseModel):
    """Normalized business entity record returned from a regional registry."""

    model_config = ConfigDict(extra="forbid")

    legal_name: str = Field(..., description="Registered legal name of the entity.")
    registration_number: str | None = Field(
        default=None,
        description="Primary official company or business registration number.",
    )
    jurisdiction_code: str = Field(
        default="",
        description="Specific jurisdiction code (e.g., GB, US-CA, US-DE, DE, NG).",
    )
    identifiers: dict[str, str] = Field(
        default_factory=dict,
        description="Structured registry identifiers (e.g., company_number, cik, lei, vat_number, ein, ticker).",
    )
    entity_type: str | None = Field(
        default=None,
        description="Normalized legal entity classification (e.g., PUBLIC_LIMITED_COMPANY, PRIVATE_COMPANY_LIMITED_BY_SHARES).",
    )
    sic_codes: list[str] = Field(
        default_factory=list,
        description="Standard Industrial Classification (SIC) codes reported by the registry.",
    )
    registration_date: str | None = Field(
        default=None,
        description="Date of incorporation/registration in ISO-8601 format (YYYY-MM-DD) when available.",
    )
    registered_address: str | None = Field(
        default=None,
        description="Registered office address on record.",
    )
    state_or_province: str | None = Field(
        default=None,
        description="State, province, or administrative division.",
    )
    country_code: str = Field(
        ...,
        min_length=2,
        max_length=2,
        description="ISO-3166 alpha-2 country code.",
    )
    officers: list[str] = Field(
        default_factory=list,
        description="Publicly listed directors, secretaries, trustees, or proprietors.",
    )
    pscs: list[str] = Field(
        default_factory=list,
        description="Persons with Significant Control (PSCs) or beneficial owners when available.",
    )
    raw_status: str | None = Field(
        default=None,
        description="Original un-normalized status label from the upstream registry.",
    )
    issuance_agency: str | None = Field(
        default=None,
        description="Issuing registration agency description (e.g., ACRA for Singapore UEN records).",
    )
    source_registry: str = Field(
        ...,
        description="Name of the official upstream registry portal or API.",
    )
    source_urls: list[str] = Field(
        default_factory=list,
        description="Official public reference URLs for the underlying entity record.",
    )
    compliance: ComplianceStatus = Field(
        ...,
        description="Normalized compliance and standing information.",
    )

    @model_validator(mode="after")
    def _default_jurisdiction(self) -> "CompanyRecord":
        if not self.jurisdiction_code:
            self.jurisdiction_code = self.country_code
        return self


class LookupResponse(BaseModel):
    """Standardized response envelope for multi-region business registry lookups."""

    model_config = ConfigDict(
        extra="forbid",
        json_schema_extra={
            "examples": [
                {
                    "source_region": "GB",
                    "jurisdiction_code": "GB",
                    "coverage_level": "full_registry",
                    "adapter_version": "1.0.0",
                    "query_type": "registration_number",
                    "query": "00048839",
                    "cached": False,
                    "fetched_at": "2026-12-27T19:00:00Z",
                    "confidence": 0.99,
                    "total_results": 1,
                    "warnings": [],
                    "source_urls": [
                        "https://find-and-update.company-information.service.gov.uk/company/00048839"
                    ],
                    "results": [
                        {
                            "legal_name": "BARCLAYS PLC",
                            "registration_number": "00048839",
                            "jurisdiction_code": "GB",
                            "identifiers": {"company_number": "00048839"},
                            "entity_type": "PLC",
                            "sic_codes": ["64205"],
                            "registration_date": "1896-07-20",
                            "registered_address": "1 Churchill Place, London, E14 5HP, United Kingdom",
                            "state_or_province": "London",
                            "country_code": "GB",
                            "officers": ["C.S. Venkatakrishnan (director)", "Anna Cross (director)"],
                            "pscs": ["No individual PSCs notified (exempt listed issuer)"],
                            "raw_status": "active",
                            "source_registry": "Companies House (UK)",
                            "source_urls": [
                                "https://find-and-update.company-information.service.gov.uk/company/00048839"
                            ],
                            "compliance": {
                                "status": "ACTIVE",
                                "tax_id": None,
                                "tax_clearance_valid": None,
                                "annual_returns_up_to_date": True,
                                "filings_last_updated": "2026-07-20",
                                "notes": ["Accounts and confirmation statement up to date"],
                            },
                        }
                    ],
                },
                {
                    "source_region": "US",
                    "jurisdiction_code": "US-CA",
                    "coverage_level": "public_filings_only",
                    "adapter_version": "1.0.0",
                    "query_type": "company_name",
                    "query": "Apple Inc.",
                    "cached": False,
                    "fetched_at": "2026-12-27T19:00:00Z",
                    "confidence": 0.96,
                    "total_results": 1,
                    "warnings": [
                        "Federal SEC EDGAR and GLEIF records cover public issuers and LEI-registered entities only; private state-level LLCs and corporations are not covered."
                    ],
                    "source_urls": [
                        "https://www.sec.gov/edgar/browse/?CIK=0000320193",
                        "https://search.gleif.org/#/record/HWUPKR0MPOU8FGXBT394",
                    ],
                    "results": [
                        {
                            "legal_name": "Apple Inc.",
                            "registration_number": "0000320193",
                            "jurisdiction_code": "US-CA",
                            "identifiers": {
                                "cik": "0000320193",
                                "lei": "HWUPKR0MPOU8FGXBT394",
                                "ein": "94-2404110",
                                "ticker": "AAPL",
                            },
                            "entity_type": "PUBLIC_CORPORATION",
                            "sic_codes": ["3571"],
                            "registration_date": "1977-01-03",
                            "registered_address": "One Apple Park Way, Cupertino, CA 95014, US",
                            "state_or_province": "CA",
                            "country_code": "US",
                            "officers": [],
                            "pscs": [],
                            "raw_status": "ACTIVE",
                            "source_registry": "SEC EDGAR & GLEIF",
                            "source_urls": [
                                "https://www.sec.gov/edgar/browse/?CIK=0000320193",
                                "https://search.gleif.org/#/record/HWUPKR0MPOU8FGXBT394",
                            ],
                            "compliance": {
                                "status": "ACTIVE",
                                "tax_id": "94-2404110",
                                "tax_clearance_valid": None,
                                "annual_returns_up_to_date": True,
                                "filings_last_updated": "2026-10-30",
                                "notes": ["SEC EDGAR periodic filings observed (10-K/10-Q)"],
                            },
                        }
                    ],
                },
                {
                    "source_region": "EU",
                    "jurisdiction_code": "DE",
                    "coverage_level": "vat_and_entity_check",
                    "adapter_version": "1.0.0",
                    "query_type": "tax_id",
                    "query": "DE811128135",
                    "cached": False,
                    "fetched_at": "2026-12-27T19:00:00Z",
                    "confidence": 0.98,
                    "total_results": 1,
                    "warnings": [],
                    "source_urls": [
                        "https://ec.europa.eu/taxation_customs/vies/",
                        "https://search.gleif.org/#/record/529900D6BF99LW9R2E68",
                    ],
                    "results": [
                        {
                            "legal_name": "SAP SE",
                            "registration_number": "HRB 719915",
                            "jurisdiction_code": "DE",
                            "identifiers": {
                                "vat_number": "DE811128135",
                                "lei": "529900D6BF99LW9R2E68",
                            },
                            "entity_type": "SOCIETAS_EUROPAEA",
                            "sic_codes": [],
                            "registration_date": "1972-04-01",
                            "registered_address": "Dietmar-Hopp-Allee 16, 69190 Walldorf, Germany",
                            "state_or_province": "Baden-Wuerttemberg",
                            "country_code": "DE",
                            "officers": [],
                            "pscs": [],
                            "raw_status": "VALID_VAT",
                            "source_registry": "EU VIES & GLEIF",
                            "source_urls": [
                                "https://ec.europa.eu/taxation_customs/vies/",
                                "https://search.gleif.org/#/record/529900D6BF99LW9R2E68",
                            ],
                            "compliance": {
                                "status": "ACTIVE",
                                "tax_id": "DE811128135",
                                "tax_clearance_valid": True,
                                "annual_returns_up_to_date": None,
                                "filings_last_updated": "2026-12-27",
                                "notes": ["EU VIES VAT number validated as active"],
                            },
                        }
                    ],
                },
            ]
        },
    )

    source_region: str = Field(..., description="Region code queried (e.g., GB, US, EU, NG, SG).")
    jurisdiction_code: str = Field(
        ...,
        description="Specific jurisdiction resolved for the lookup (e.g., GB, US-CA, DE, NG, SG).",
    )
    coverage_level: CoverageLevel = Field(
        ...,
        description="Honest coverage level of the backing official registry/data source.",
    )
    adapter_version: str = Field(
        ...,
        description="Semantic version of the regional adapter that produced this response.",
    )
    query_type: LookupQueryType = Field(..., description="Identifier type used for the lookup.")
    query: str = Field(..., description="Sanitized query value executed against the registry.")
    cached: bool = Field(..., description="True when served from Redis cache; false for live/fresh fetch.")
    fetched_at: datetime = Field(..., description="UTC timestamp when the underlying data was fetched.")
    confidence: float = Field(
        ...,
        ge=0.0,
        le=1.0,
        description="Match confidence score in [0.0, 1.0].",
    )
    total_results: int = Field(..., ge=0, description="Number of normalized records returned.")
    warnings: list[str] = Field(
        default_factory=list,
        description="Scope limitations, partial-enrichment notices, or compliance caveats.",
    )
    source_urls: list[str] = Field(
        default_factory=list,
        description="Official upstream reference URLs consulted for this response.",
    )
    disclaimer: str = Field(
        default=DEFAULT_DISCLAIMER,
        description="Informational and non-statutory use notice.",
    )
    results: list[CompanyRecord] = Field(default_factory=list, description="Matched company records.")


class RegionInfo(BaseModel):
    """Metadata describing an enabled regional registry adapter."""

    model_config = ConfigDict(extra="forbid")

    code: str = Field(..., description="2-letter region code.", examples=["GB"])
    name: str = Field(..., description="Human-readable country or region name.", examples=["United Kingdom"])
    registry_name: str = Field(
        ...,
        description="Official registry authority or data source name.",
        examples=["Companies House (UK)"],
    )
    coverage_level: CoverageLevel = Field(
        ...,
        description="Coverage scope exposed by this regional adapter.",
        examples=[CoverageLevel.FULL_REGISTRY],
    )
    adapter_version: str = Field(
        ...,
        description="Semantic version of the regional adapter.",
        examples=["1.0.0"],
    )
    supported_lookup_types: list[LookupQueryType] = Field(
        ...,
        description="Lookup types supported by this regional adapter.",
    )
    mock_mode: bool = Field(..., description="Whether this adapter is currently serving mock fixture data.")


class RegionsResponse(BaseModel):
    """List of enabled regions supported by this API instance."""

    model_config = ConfigDict(
        extra="forbid",
        json_schema_extra={
            "example": {
                "regions": [
                    {
                        "code": "NG",
                        "name": "Nigeria",
                        "registry_name": "Corporate Affairs Commission (CAC Nigeria)",
                        "coverage_level": "registry_adapter_beta",
                        "adapter_version": "1.0.0",
                        "supported_lookup_types": ["company_name", "registration_number", "tax_id"],
                        "mock_mode": False,
                    },
                    {
                        "code": "GB",
                        "name": "United Kingdom",
                        "registry_name": "Companies House (UK)",
                        "coverage_level": "full_registry",
                        "adapter_version": "1.0.0",
                        "supported_lookup_types": ["company_name", "registration_number"],
                        "mock_mode": False,
                    },
                    {
                        "code": "US",
                        "name": "United States",
                        "registry_name": "SEC EDGAR & GLEIF",
                        "coverage_level": "public_filings_only",
                        "adapter_version": "1.0.0",
                        "supported_lookup_types": ["company_name", "registration_number", "tax_id", "lei"],
                        "mock_mode": False,
                    },
                    {
                        "code": "EU",
                        "name": "European Union",
                        "registry_name": "EU VIES & GLEIF",
                        "coverage_level": "vat_and_entity_check",
                        "adapter_version": "1.0.0",
                        "supported_lookup_types": ["company_name", "registration_number", "tax_id", "lei"],
                        "mock_mode": False,
                    },
                    {
                        "code": "SG",
                        "name": "Singapore",
                        "registry_name": "ACRA Open Data (data.gov.sg)",
                        "coverage_level": "open_data_basic",
                        "adapter_version": "1.0.0",
                        "supported_lookup_types": ["company_name", "registration_number"],
                        "mock_mode": False,
                    },
                ]
            }
        },
    )

    regions: list[RegionInfo]


class HealthResponse(BaseModel):
    """Service liveness and dependency health payload."""

    model_config = ConfigDict(
        extra="forbid",
        json_schema_extra={
            "example": {
                "status": "ok",
                "environment": "production",
                "redis": "connected",
                "browser": "ready",
                "mock_mode": False,
                "allowed_regions": ["NG", "GB", "US", "EU", "SG"],
            }
        },
    )

    status: Literal["ok", "degraded"]
    environment: str
    redis: Literal["connected", "unavailable", "disabled"]
    browser: Literal["ready", "mock", "unavailable"]
    mock_mode: bool
    allowed_regions: list[str]


class ErrorResponse(BaseModel):
    """Consistent error envelope returned across all 4xx/5xx responses."""

    model_config = ConfigDict(
        extra="forbid",
        json_schema_extra={
            "example": {
                "error": "UNSUPPORTED_REGION",
                "message": "Region 'XX' is not enabled or supported by this API.",
                "request_id": "req_9f2c8d1a4b6e",
                "details": {"allowed_regions": ["NG", "GB", "US", "EU", "SG"]},
            }
        },
    )

    error: str = Field(..., description="Stable machine-readable error code.")
    message: str = Field(..., description="Human-readable description of the error.")
    request_id: str | None = Field(default=None, description="Correlation ID for troubleshooting.")
    details: dict[str, Any] | list[Any] | None = Field(
        default=None,
        description="Optional structured error details.",
    )
