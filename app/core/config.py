from __future__ import annotations

import re
from functools import lru_cache
from typing import Annotated, Literal
from urllib.parse import urlparse

from pydantic import Field, field_validator, model_validator
from pydantic_settings import BaseSettings, NoDecode, SettingsConfigDict

_ALLOWED_GLEIF_HOSTS = ("api.gleif.org",)
_ALLOWED_VIES_HOSTS = ("ec.europa.eu",)
_SEC_UA_RE = re.compile(
    r"^[A-Za-z0-9][A-Za-z0-9._/\-\s]{2,80}\s+\([^()@\s]+@[^()@\s]+\.[^()@\s]+\)$"
)


class Settings(BaseSettings):
    """Application settings loaded from environment variables."""

    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        case_sensitive=True,
        extra="ignore",
    )

    APP_NAME: str = "Regional Business Registry & Compliance Lookup API"
    APP_VERSION: str = "1.2.0"
    ENV: Literal["development", "staging", "production", "test"] = "development"

    RAPIDAPI_PROXY_SECRET: str = Field(
        default="",
        description="Shared secret sent by RapidAPI in the X-RapidAPI-Proxy-Secret header.",
    )
    REDIS_URL: str = Field(
        default="redis://localhost:6379/0",
        description="Redis connection URL used for response caching and rate limiting.",
    )
    REDIS_OPTIONAL: bool = Field(
        default=True,
        description="When true, degrade gracefully and bypass cache if Redis is temporarily unavailable.",
    )
    CACHE_TTL_SECONDS: int = Field(
        default=900,
        ge=60,
        le=86400,
        description="Short privacy-minimized TTL in seconds for cached registry responses (default 15 minutes; max 24h).",
    )
    RATE_LIMIT_PER_MIN: int = Field(
        default=60,
        ge=1,
        le=100000,
        description="Maximum allowed requests per minute per caller.",
    )
    REQUEST_TIMEOUT_SECONDS: float = Field(
        default=15.0,
        gt=0.1,
        le=120.0,
        description="Strict upper bound in seconds for outbound upstream HTTP/Playwright calls.",
    )
    MAX_CONCURRENT_SCRAPES: int = Field(
        default=4,
        ge=1,
        le=64,
        description="Maximum concurrent Playwright scrape operations guarded by asyncio.Semaphore.",
    )
    ALLOWED_REGIONS: Annotated[list[str], NoDecode] = Field(
        default_factory=lambda: ["NG", "GB", "US", "EU", "SG"],
        description="Allowlisted region codes permitted for registry lookups.",
    )
    MOCK_MODE: bool = Field(
        default=False,
        description="When true, adapters return realistic offline fixture data without external calls.",
    )

    # Regional upstream provider configuration
    COMPANIES_HOUSE_API_KEY: str = Field(
        default="",
        description="UK Companies House REST API key (used with HTTP Basic authentication).",
    )
    SEC_USER_AGENT: str = Field(
        default="RegionalBusinessRegistryAPI/1.1 (compliance-api@example.com)",
        description="Descriptive User-Agent header ('AppName/Version (contact@domain.tld)') required by SEC EDGAR policy.",
    )
    GLEIF_BASE_URL: str = Field(
        default="https://api.gleif.org/api/v1",
        description="Official GLEIF LEI REST API base URL.",
    )
    VIES_BASE_URL: str = Field(
        default="https://ec.europa.eu/taxation_customs/vies/rest-api",
        description="Official European Commission VIES VAT validation REST base URL.",
    )
    DATA_GOV_SG_API_KEY: str = Field(
        default="",
        description="Optional data.gov.sg API key attached via x-api-key header for Singapore ACRA lookups.",
    )

    LOG_LEVEL: str = Field(default="INFO")

    @field_validator("ENV", mode="before")
    @classmethod
    def _normalize_env(cls, value: str) -> str:
        if isinstance(value, str):
            return value.strip().lower()
        return value

    @field_validator("ALLOWED_REGIONS", mode="before")
    @classmethod
    def _parse_allowed_regions(cls, value: object) -> list[str]:
        if isinstance(value, str):
            raw_items = value.strip()
            if raw_items.startswith("[") and raw_items.endswith("]"):
                import json

                parsed = json.loads(raw_items)
                items = [str(item) for item in parsed]
            else:
                items = [part.strip() for part in raw_items.split(",") if part.strip()]
        elif isinstance(value, (list, tuple, set)):
            items = [str(item).strip() for item in value if str(item).strip()]
        else:
            raise ValueError("ALLOWED_REGIONS must be a comma-separated string or list of region codes.")

        normalized: list[str] = []
        seen: set[str] = set()
        for code in items:
            upper = code.upper()
            if len(upper) != 2 or not upper.isalpha():
                raise ValueError(f"Invalid region code in ALLOWED_REGIONS: {code!r}")
            if upper not in seen:
                seen.add(upper)
                normalized.append(upper)

        if not normalized:
            raise ValueError("ALLOWED_REGIONS must contain at least one valid 2-letter region code.")
        return normalized

    @field_validator("GLEIF_BASE_URL")
    @classmethod
    def _validate_gleif_url(cls, value: str) -> str:
        cleaned = value.strip().rstrip("/")
        parsed = urlparse(cleaned)
        if parsed.scheme != "https" or parsed.hostname not in _ALLOWED_GLEIF_HOSTS:
            raise ValueError(
                f"GLEIF_BASE_URL must use HTTPS on an official GLEIF host ({', '.join(_ALLOWED_GLEIF_HOSTS)})."
            )
        return cleaned

    @field_validator("VIES_BASE_URL")
    @classmethod
    def _validate_vies_url(cls, value: str) -> str:
        cleaned = value.strip().rstrip("/")
        parsed = urlparse(cleaned)
        if parsed.scheme != "https" or parsed.hostname not in _ALLOWED_VIES_HOSTS:
            raise ValueError(
                f"VIES_BASE_URL must use HTTPS on an official VIES host ({', '.join(_ALLOWED_VIES_HOSTS)})."
            )
        return cleaned

    @field_validator("SEC_USER_AGENT")
    @classmethod
    def _validate_sec_user_agent(cls, value: str) -> str:
        cleaned = value.strip()
        if not _SEC_UA_RE.match(cleaned):
            raise ValueError(
                "SEC_USER_AGENT must follow 'AppName/Version (contact@domain.tld)' format per SEC EDGAR fair-access policy."
            )
        return cleaned

    @model_validator(mode="after")
    def _validate_production_secrets(self) -> "Settings":
        if self.ENV == "production" and not self.RAPIDAPI_PROXY_SECRET.strip():
            raise ValueError(
                "RAPIDAPI_PROXY_SECRET must be set to a non-empty value when ENV=production."
            )
        return self

    @property
    def is_production(self) -> bool:
        return self.ENV == "production"

    @property
    def sensitive_values(self) -> tuple[str, ...]:
        """Secrets (proxy secret, API keys, Redis password) that must be redacted everywhere."""
        values: list[str] = [
            self.RAPIDAPI_PROXY_SECRET.strip(),
            self.COMPANIES_HOUSE_API_KEY.strip(),
            self.DATA_GOV_SG_API_KEY.strip(),
        ]
        try:
            parsed_redis = urlparse(self.REDIS_URL)
            if parsed_redis.password:
                values.append(parsed_redis.password)
        except ValueError:
            pass
        return tuple(v for v in values if v)


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    """Return cached application settings instance."""
    return Settings()
