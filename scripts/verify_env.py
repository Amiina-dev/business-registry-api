#!/usr/bin/env python3
"""Fail-fast pre-launch environment verifier for Regional Business Registry & Compliance Lookup API.

Validates that required production secrets, upstream credentials, Redis settings,
SEC User-Agent format, and timeout/TTL bounds are safely configured without ever
printing secret values to stdout/stderr.
"""

from __future__ import annotations

import argparse
import os
import re
import sys
from collections.abc import Mapping
from pathlib import Path
from urllib.parse import urlparse

PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from app.core.config import Settings  # noqa: E402

_WEAK_SECRET_SUBSTRINGS = (
    "replace-with",
    "changeme",
    "dev-proxy-secret",
    "test-secret",
    "secret123",
    "password",
    "example",
    "dummy",
    "placeholder",
    "your-secret",
)
_MIN_PROXY_SECRET_LENGTH = 24
_MIN_API_KEY_LENGTH = 16
_SEC_EMAIL_RE = re.compile(r"\(([^()@\s]+@([^()@\s]+\.[^()@\s]+))\)$")
_PLACEHOLDER_DOMAINS = ("example.com", "example.org", "example.net", "localhost", "test.local")


def _looks_weak_secret(value: str, *, min_length: int) -> str | None:
    cleaned = value.strip()
    if not cleaned:
        return "value is empty"
    if len(cleaned) < min_length:
        return f"length is {len(cleaned)} (minimum required: {min_length} characters)"
    lower = cleaned.lower()
    for pattern in _WEAK_SECRET_SUBSTRINGS:
        if pattern in lower:
            return f"contains weak/placeholder pattern '{pattern}'"
    if len(set(cleaned)) < 8:
        return "insufficient character diversity (low entropy)"
    return None


def _parse_bool(raw: str | None, *, default: bool = False) -> bool:
    if raw is None:
        return default
    return raw.strip().lower() in {"1", "true", "yes", "on"}


def verify_environment(
    env: Mapping[str, str],
    *,
    allow_mock: bool = False,
    strict_production: bool | None = None,
) -> list[str]:
    """Validate an environment mapping and return a list of failure descriptions."""
    errors: list[str] = []

    raw_env = (env.get("ENV") or "development").strip().lower()
    is_prod = strict_production if strict_production is not None else (raw_env == "production")

    # 1. Validate core Settings schema (types, URLs, allowed regions, SEC UA regex, TTL bounds)
    settings_kwargs = {
        key: env[key]
        for key in (
            "ENV",
            "RAPIDAPI_PROXY_SECRET",
            "REDIS_URL",
            "REDIS_OPTIONAL",
            "CACHE_TTL_SECONDS",
            "RATE_LIMIT_PER_MIN",
            "REQUEST_TIMEOUT_SECONDS",
            "MAX_CONCURRENT_SCRAPES",
            "ALLOWED_REGIONS",
            "MOCK_MODE",
            "COMPANIES_HOUSE_API_KEY",
            "SEC_USER_AGENT",
            "GLEIF_BASE_URL",
            "VIES_BASE_URL",
            "DATA_GOV_SG_API_KEY",
            "LOG_LEVEL",
        )
        if key in env and env[key] != ""
    }
    try:
        settings = Settings(_env_file=None, **settings_kwargs)
    except Exception as exc:
        errors.append(f"Settings validation failed: {exc}")
        return errors

    # 2. RapidAPI proxy secret checks
    if is_prod or env.get("RAPIDAPI_PROXY_SECRET"):
        weak_reason = _looks_weak_secret(
            settings.RAPIDAPI_PROXY_SECRET,
            min_length=_MIN_PROXY_SECRET_LENGTH,
        )
        if weak_reason:
            errors.append(f"RAPIDAPI_PROXY_SECRET is weak or invalid: {weak_reason}.")

    # 3. MOCK_MODE guard in production
    if is_prod and settings.MOCK_MODE and not allow_mock:
        errors.append("MOCK_MODE=true is disallowed in ENV=production (pass --allow-mock for staging/dry-run).")

    # 4. GB Companies House API key when GB enabled in live mode
    if "GB" in settings.ALLOWED_REGIONS and not settings.MOCK_MODE:
        weak_ch = _looks_weak_secret(
            settings.COMPANIES_HOUSE_API_KEY,
            min_length=_MIN_API_KEY_LENGTH,
        )
        if weak_ch:
            errors.append(f"COMPANIES_HOUSE_API_KEY is required for live GB lookups: {weak_ch}.")

    # 4b. Optional DATA_GOV_SG_API_KEY check (only validate if explicitly set, so placeholder values don't break live SG calls)
    if "SG" in settings.ALLOWED_REGIONS and settings.DATA_GOV_SG_API_KEY.strip():
        weak_sg = _looks_weak_secret(
            settings.DATA_GOV_SG_API_KEY,
            min_length=_MIN_API_KEY_LENGTH,
        )
        if weak_sg:
            errors.append(
                f"DATA_GOV_SG_API_KEY is set to a weak/placeholder value ({weak_sg}); set a real key or leave blank."
            )

    # 5. SEC_USER_AGENT contact domain check in production
    if "US" in settings.ALLOWED_REGIONS and is_prod:
        match = _SEC_EMAIL_RE.search(settings.SEC_USER_AGENT.strip())
        if not match:
            errors.append("SEC_USER_AGENT must end with a valid '(contact@domain.tld)' email.")
        else:
            domain = match.group(2).lower()
            if domain in _PLACEHOLDER_DOMAINS:
                errors.append(
                    f"SEC_USER_AGENT uses placeholder domain '{domain}'; configure your real operations contact email."
                )

    # 6. Redis URL validation
    redis_url = settings.REDIS_URL.strip()
    parsed_redis = urlparse(redis_url)
    if parsed_redis.scheme not in {"redis", "rediss"} or not parsed_redis.hostname:
        errors.append("REDIS_URL must be a valid redis:// or rediss:// URL with a hostname.")
    elif is_prod and not settings.REDIS_OPTIONAL:
        if parsed_redis.hostname in {"localhost", "127.0.0.1"}:
            errors.append(
                "REDIS_URL points to localhost in ENV=production with REDIS_OPTIONAL=false."
            )

    # 7. Short privacy-oriented cache TTL recommendation check (max 24h enforced by Settings)
    if is_prod and settings.CACHE_TTL_SECONDS > 3600:
        errors.append(
            f"CACHE_TTL_SECONDS={settings.CACHE_TTL_SECONDS} exceeds recommended 3600s privacy cap for production."
        )

    return errors


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Verify required production environment variables before deploying."
    )
    parser.add_argument(
        "--allow-mock",
        action="store_true",
        help="Permit MOCK_MODE=true during production dry-run verification.",
    )
    parser.add_argument(
        "--strict-prod",
        action="store_true",
        help="Enforce production checks regardless of ENV value.",
    )
    args = parser.parse_args(argv)

    env = dict(os.environ)
    strict = True if args.strict_prod else None
    failures = verify_environment(env, allow_mock=args.allow_mock, strict_production=strict)

    if failures:
        print("ENV VERIFICATION FAILED:", file=sys.stderr)
        for idx, issue in enumerate(failures, start=1):
            print(f"  {idx}. {issue}", file=sys.stderr)
        return 1

    active_env = env.get("ENV", "development")
    regions = env.get("ALLOWED_REGIONS", "NG,GB,US,EU,SG")
    redis_opt = _parse_bool(env.get("REDIS_OPTIONAL"), default=True)
    print(
        f"ENV VERIFICATION PASSED (ENV={active_env}, ALLOWED_REGIONS={regions}, "
        f"REDIS_OPTIONAL={str(redis_opt).lower()})"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
