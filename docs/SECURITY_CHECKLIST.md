# Security Checklist (Pre-Launch)

Use this checklist before exposing **Regional Business Registry & Compliance Lookup API** behind RapidAPI Hub.

## 1. Origin Lockdown & Authentication
- [ ] **RapidAPI Proxy Secret configured**: Set `RAPIDAPI_PROXY_SECRET` to a cryptographically random value (at least 32 characters) in both RapidAPI Hub (Security -> Firewall Settings -> Proxy Secret) and the deployment secret manager.
- [ ] **Production fail-fast verified**: Confirm `ENV=production` is set so startup fails immediately if `RAPIDAPI_PROXY_SECRET` is empty, and run `python scripts/verify_env.py`.
- [ ] **Constant-time verification**: `app/core/security.py` verifies `X-RapidAPI-Proxy-Secret` with `hmac.compare_digest` on all `/v1/*` routes, bypassing auth **only** on `/healthz`. Missing headers return `401`, invalid headers return `403`.
- [ ] **Swagger UI disabled in production**: Confirm `/docs` and `/redoc` return `404` when `ENV=production` (only `/openapi.json` remains available for schema import, or import `openapi.json` statically into RapidAPI).
- [ ] **CORS disabled**: No `CORSMiddleware` is enabled; direct browser cross-origin calls are blocked by design.
- [ ] **Network/WAF layer (defense in depth)**: Place the container behind a TLS-terminating reverse proxy / WAF (Cloudflare, AWS ALB, Fly, Render, or Railway) and restrict direct public traffic where feasible.

## 2. Transport Security (TLS) & Proxy Headers
- [ ] **HTTPS-only ingress**: Enforce TLS 1.2+ at the edge / load balancer and redirect or drop plaintext HTTP.
- [ ] **Proxy header hygiene**: Uvicorn runs with `--proxy-headers`. In production, restrict `--forwarded-allow-ips` to your trusted reverse-proxy CIDR/IPs rather than `*` where your hosting platform exposes static proxy IPs.
- [ ] **Outbound TLS & SSRF prevention**:
  - User-supplied URLs are never accepted (`LookupRequest` uses `extra="forbid"` and only accepts allowlisted 2-letter region codes from `ALLOWED_REGIONS`).
  - `httpx.AsyncClient` disables redirects (`follow_redirects=False`).
  - Every outbound request validates `https://` scheme and hardcoded official registry hostnames (`api.company-information.service.gov.uk`, `data.sec.gov`, `www.sec.gov`, `api.gleif.org`, `ec.europa.eu`, `search.cac.gov.ng`, `icrp.cac.gov.ng`, `data.gov.sg`).

## 3. Container & Runtime Hardening
- [ ] **Non-root container**: [Dockerfile](../Dockerfile) creates and switches to unprivileged `appuser`.
- [ ] **Healthcheck active**: Container `HEALTHCHECK` probes `GET /healthz` over localhost without requiring credentials.
- [ ] **Playwright concurrency bounded**: `MAX_CONCURRENT_SCRAPES` limits Chromium contexts via `asyncio.Semaphore` and every call is wrapped in `asyncio.wait_for(..., timeout=REQUEST_TIMEOUT_SECONDS)`.
- [ ] **Resource limits**: Configure container CPU/memory limits (recommended minimum: 512 MB RAM without Playwright, 1–2 GB RAM with Playwright enabled) and Redis `--maxmemory` with `allkeys-lru`.

## 4. Secrets Hygiene, Redaction & Key Rotation
- [ ] **No secrets in git or images**: `.env` is excluded via `.dockerignore`; only `.env.example` is committed.
- [ ] **Log & error redaction active**: `SecretRedactingFilter` and `redact_secrets` / `redact_payload` scrub `RAPIDAPI_PROXY_SECRET`, `COMPANIES_HOUSE_API_KEY`, `DATA_GOV_SG_API_KEY`, Basic/Bearer auth tokens, and `redis://` / `rediss://` passwords from all log lines and JSON error responses.
- [ ] **Redis authentication & TLS**: Use password/ACL authentication and `rediss://` (TLS) for managed production Redis.
- [ ] **Key rotation schedule (every 90 days or immediately on suspected exposure)**:
  1. Generate a new `RAPIDAPI_PROXY_SECRET` (`openssl rand -hex 32`) or UK `COMPANIES_HOUSE_API_KEY` in the provider console.
  2. Update the secret in your hosting secret manager and perform a rolling deploy.
  3. Update RapidAPI Hub's Proxy Secret immediately in lockstep (or use a brief maintenance window) and verify via `scripts/smoke_live.sh`.
  4. Revoke the superseded credential.

## 5. Pre-Launch Verification Commands
```bash
# 1. Validate production environment variables
python scripts/verify_env.py --strict-prod

# 2. Run full offline unit/security/multi-region test suite
MOCK_MODE=true pytest -v

# 3. Run live smoke verification against staging/production URL
BASE_URL="https://api.yourdomain.com" RAPIDAPI_PROXY_SECRET="..." ./scripts/smoke_live.sh
```
