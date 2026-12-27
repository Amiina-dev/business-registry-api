from __future__ import annotations

import base64
import hmac
import logging
import re
import unicodedata
from collections.abc import Sequence

from fastapi import Depends, HTTPException, Request, status
from fastapi.security import APIKeyHeader

from app.core.config import Settings, get_settings

RAPIDAPI_PROXY_SECRET_HEADER = "X-RapidAPI-Proxy-Secret"
_CONTROL_CHAR_RE = re.compile(r"[\x00-\x1f\x7f-\x9f]")
_WHITESPACE_RE = re.compile(r"\s+")
_AUTH_HEADER_RE = re.compile(r"(Basic|Bearer)\s+[A-Za-z0-9+/=._\-]+", re.IGNORECASE)
_REDIS_CRED_RE = re.compile(r"(rediss?://[^:@/\s]*:)([^@\s]+)(@)", re.IGNORECASE)
_GENERIC_KEY_PARAM_RE = re.compile(
    r"((?:api[_-]?key|secret|password|token)\s*[=:]\s*)([^\s,;\"'&]+)",
    re.IGNORECASE,
)

rapidapi_secret_scheme = APIKeyHeader(
    name=RAPIDAPI_PROXY_SECRET_HEADER,
    auto_error=False,
    description="RapidAPI proxy secret header used to verify requests originate from RapidAPI.",
)


def sanitize_text(value: str, *, max_length: int) -> str:
    """Strip control characters, normalize whitespace, and enforce maximum length."""
    normalized = unicodedata.normalize("NFKC", value)
    cleaned = _CONTROL_CHAR_RE.sub("", normalized)
    cleaned = _WHITESPACE_RE.sub(" ", cleaned).strip()
    if len(cleaned) > max_length:
        cleaned = cleaned[:max_length].strip()
    return cleaned


def redact_secrets(text: str, secrets: Sequence[str] = ()) -> str:
    """Redact API keys, RapidAPI proxy secrets, Basic/Bearer tokens, and Redis URL credentials."""
    if not text:
        return text

    redacted = _REDIS_CRED_RE.sub(r"\1[REDACTED]\3", text)
    redacted = _AUTH_HEADER_RE.sub(r"\1 [REDACTED]", redacted)
    redacted = _GENERIC_KEY_PARAM_RE.sub(r"\1[REDACTED]", redacted)

    for secret in secrets:
        cleaned = secret.strip()
        if not cleaned or len(cleaned) < 4:
            continue
        redacted = redacted.replace(cleaned, "[REDACTED]")
        for variant in (cleaned, f"{cleaned}:"):
            encoded = base64.b64encode(variant.encode("utf-8")).decode("ascii")
            redacted = redacted.replace(encoded, "[REDACTED]")

    return redacted


def redact_payload(value: object, secrets: Sequence[str] = ()) -> object:
    """Recursively redact sensitive strings inside dicts/lists for safe JSON error responses."""
    if isinstance(value, str):
        return redact_secrets(value, secrets)
    if isinstance(value, list):
        return [redact_payload(item, secrets) for item in value]
    if isinstance(value, tuple):
        return [redact_payload(item, secrets) for item in value]
    if isinstance(value, dict):
        return {
            str(k): redact_payload(v, secrets)
            for k, v in value.items()
        }
    return value


class SecretRedactingFilter(logging.Filter):
    """Logging filter that scrubs configured secrets and Redis credentials from all log records."""

    def __init__(self, secrets: Sequence[str] = ()) -> None:
        super().__init__()
        self._secrets = tuple(s for s in secrets if s)

    def update_secrets(self, secrets: Sequence[str]) -> None:
        self._secrets = tuple(s for s in secrets if s)

    def filter(self, record: logging.LogRecord) -> bool:
        if isinstance(record.msg, str):
            record.msg = redact_secrets(record.msg, self._secrets)
        if record.args:
            if isinstance(record.args, dict):
                record.args = {
                    k: redact_secrets(str(v), self._secrets) if isinstance(v, str) else v
                    for k, v in record.args.items()
                }
            elif isinstance(record.args, tuple):
                record.args = tuple(
                    redact_secrets(arg, self._secrets) if isinstance(arg, str) else arg
                    for arg in record.args
                )
        if record.exc_text:
            record.exc_text = redact_secrets(record.exc_text, self._secrets)
        return True


def _resolve_settings(request: Request) -> Settings:
    app_settings = getattr(request.app.state, "settings", None)
    if isinstance(app_settings, Settings):
        return app_settings
    return get_settings()


async def verify_rapidapi_proxy_secret(
    request: Request,
    provided_secret: str | None = Depends(rapidapi_secret_scheme),
) -> None:
    """Verify the X-RapidAPI-Proxy-Secret header using constant-time comparison.

    Bypassed only on /healthz. When ENV=production (or whenever RAPIDAPI_PROXY_SECRET
    is configured), missing headers yield 401 and invalid values yield 403.
    """
    if request.url.path == "/healthz":
        return

    settings = _resolve_settings(request)
    expected_secret = settings.RAPIDAPI_PROXY_SECRET.strip()

    if not settings.is_production and not expected_secret:
        return

    if not expected_secret:
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail={
                "error": "MISCONFIGURED_SECRET",
                "message": "RAPIDAPI_PROXY_SECRET is not configured.",
            },
        )

    if provided_secret is None or not provided_secret.strip():
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail={
                "error": "MISSING_PROXY_SECRET",
                "message": f"Missing required {RAPIDAPI_PROXY_SECRET_HEADER} header.",
            },
        )

    if not hmac.compare_digest(
        provided_secret.strip().encode("utf-8"),
        expected_secret.encode("utf-8"),
    ):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail={
                "error": "INVALID_PROXY_SECRET",
                "message": f"Invalid {RAPIDAPI_PROXY_SECRET_HEADER} header.",
            },
        )
