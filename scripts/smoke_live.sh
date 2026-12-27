#!/usr/bin/env bash
# Pre-launch live smoke test against a deployed Regional Business Registry & Compliance Lookup API.
#
# Runs 4 required verification checks (+ /healthz):
#   1. --no-secret -> expects HTTP 401 or 403 (plus invalid secret -> 403)
#   2. Bad region -> expects HTTP 400
#   3. Repeat lookup -> expects HTTP 200 then cached=true
#   4. Rate-limit burst -> expects HTTP 429 with Retry-After header
#
# Usage:
#   BASE_URL="https://api.yourdomain.com" \
#   RAPIDAPI_PROXY_SECRET="your-secret" \
#   ./scripts/smoke_live.sh
#
# Optional overrides:
#   TEST_REGION="GB"              (default: GB)
#   TEST_REG_NUMBER="00048839"    (default: 00048839)
#   BURST_COUNT="65"              (default: 65; should exceed RATE_LIMIT_PER_MIN)

set -euo pipefail

BASE_URL="${BASE_URL:-}"
RAPIDAPI_PROXY_SECRET="${RAPIDAPI_PROXY_SECRET:-}"
TEST_REGION="${TEST_REGION:-GB}"
TEST_REG_NUMBER="${TEST_REG_NUMBER:-00048839}"
BURST_COUNT="${BURST_COUNT:-65}"

if [[ -z "$BASE_URL" ]]; then
  echo "ERROR: Set BASE_URL (e.g., https://api.yourdomain.com)" >&2
  exit 2
fi

if [[ -z "$RAPIDAPI_PROXY_SECRET" ]]; then
  echo "ERROR: Set RAPIDAPI_PROXY_SECRET" >&2
  exit 2
fi

BASE_URL="${BASE_URL%/}"
SMOKE_USER="smoke-live-$(date +%s)"
BURST_USER="smoke-burst-$(date +%s)"
TMP_BODY="$(mktemp)"
TMP_HEADERS="$(mktemp)"
trap 'rm -f "$TMP_BODY" "$TMP_HEADERS"' EXIT

echo "==> Target: ${BASE_URL}"

# 0. Health check (must bypass auth)
echo "[0/4] Checking GET /healthz (no secret)..."
HEALTH_STATUS=$(curl -sS -o "$TMP_BODY" -w "%{http_code}" "${BASE_URL}/healthz")
if [[ "$HEALTH_STATUS" != "200" ]]; then
  echo "FAIL: /healthz returned HTTP ${HEALTH_STATUS}: $(cat "$TMP_BODY")" >&2
  exit 1
fi
echo "PASS: /healthz returned 200"

# 1. Missing and invalid X-RapidAPI-Proxy-Secret
echo "[1/4] Checking --no-secret rejection on POST /v1/lookup/company..."
NO_SECRET_STATUS=$(curl -sS -o "$TMP_BODY" -w "%{http_code}" \
  -X POST "${BASE_URL}/v1/lookup/company" \
  -H "Content-Type: application/json" \
  -d "{\"region\":\"${TEST_REGION}\",\"registration_number\":\"${TEST_REG_NUMBER}\"}")
if [[ "$NO_SECRET_STATUS" != "401" && "$NO_SECRET_STATUS" != "403" ]]; then
  echo "FAIL: Missing secret returned HTTP ${NO_SECRET_STATUS} (expected 401 or 403): $(cat "$TMP_BODY")" >&2
  exit 1
fi

BAD_SECRET_STATUS=$(curl -sS -o "$TMP_BODY" -w "%{http_code}" \
  -X POST "${BASE_URL}/v1/lookup/company" \
  -H "Content-Type: application/json" \
  -H "X-RapidAPI-Proxy-Secret: invalid-smoke-secret-value" \
  -d "{\"region\":\"${TEST_REGION}\",\"registration_number\":\"${TEST_REG_NUMBER}\"}")
if [[ "$BAD_SECRET_STATUS" != "403" ]]; then
  echo "FAIL: Invalid secret returned HTTP ${BAD_SECRET_STATUS} (expected 403): $(cat "$TMP_BODY")" >&2
  exit 1
fi
echo "PASS: Auth guard blocked missing (${NO_SECRET_STATUS}) and invalid (${BAD_SECRET_STATUS}) secrets"

# 2. Bad region -> 400
echo "[2/4] Checking unsupported region rejection (region=ZZ)..."
BAD_REGION_STATUS=$(curl -sS -o "$TMP_BODY" -w "%{http_code}" \
  -X POST "${BASE_URL}/v1/lookup/company" \
  -H "Content-Type: application/json" \
  -H "X-RapidAPI-Proxy-Secret: ${RAPIDAPI_PROXY_SECRET}" \
  -H "X-RapidAPI-User: ${SMOKE_USER}" \
  -d '{"region":"ZZ","company_name":"Invalid Region Test"}')
if [[ "$BAD_REGION_STATUS" != "400" ]]; then
  echo "FAIL: Bad region returned HTTP ${BAD_REGION_STATUS} (expected 400): $(cat "$TMP_BODY")" >&2
  exit 1
fi
echo "PASS: Unsupported region returned 400"

# 3. Repeat lookup -> second request returns cached: true
echo "[3/4] Checking repeat lookup cache behavior (${TEST_REGION} / ${TEST_REG_NUMBER})..."
FIRST_STATUS=$(curl -sS -o "$TMP_BODY" -w "%{http_code}" \
  -X POST "${BASE_URL}/v1/lookup/company" \
  -H "Content-Type: application/json" \
  -H "X-RapidAPI-Proxy-Secret: ${RAPIDAPI_PROXY_SECRET}" \
  -H "X-RapidAPI-User: ${SMOKE_USER}" \
  -d "{\"region\":\"${TEST_REGION}\",\"registration_number\":\"${TEST_REG_NUMBER}\"}")
if [[ "$FIRST_STATUS" != "200" ]]; then
  echo "FAIL: First lookup returned HTTP ${FIRST_STATUS}: $(cat "$TMP_BODY")" >&2
  exit 1
fi

SECOND_STATUS=$(curl -sS -o "$TMP_BODY" -w "%{http_code}" \
  -X POST "${BASE_URL}/v1/lookup/company" \
  -H "Content-Type: application/json" \
  -H "X-RapidAPI-Proxy-Secret: ${RAPIDAPI_PROXY_SECRET}" \
  -H "X-RapidAPI-User: ${SMOKE_USER}" \
  -d "{\"region\":\"${TEST_REGION}\",\"registration_number\":\"${TEST_REG_NUMBER}\"}")
if [[ "$SECOND_STATUS" != "200" ]]; then
  echo "FAIL: Second lookup returned HTTP ${SECOND_STATUS}: $(cat "$TMP_BODY")" >&2
  exit 1
fi

if ! grep -Eq '"cached"[[:space:]]*:[[:space:]]*true' "$TMP_BODY"; then
  echo "FAIL: Second lookup did not return cached=true: $(cat "$TMP_BODY")" >&2
  exit 1
fi
echo "PASS: Repeat lookup returned cached=true"

# 4. Rate-limit burst -> 429 with Retry-After
echo "[4/4] Checking rate-limit burst (up to ${BURST_COUNT} requests as ${BURST_USER})..."
HIT_429="false"
for ((i = 1; i <= BURST_COUNT; i++)); do
  BURST_STATUS=$(curl -sS -D "$TMP_HEADERS" -o "$TMP_BODY" -w "%{http_code}" \
    -X GET "${BASE_URL}/v1/regions" \
    -H "X-RapidAPI-Proxy-Secret: ${RAPIDAPI_PROXY_SECRET}" \
    -H "X-RapidAPI-User: ${BURST_USER}")
  if [[ "$BURST_STATUS" == "429" ]]; then
    if ! grep -iq '^retry-after:' "$TMP_HEADERS"; then
      echo "FAIL: Got 429 on request #${i} but missing Retry-After header" >&2
      exit 1
    fi
    HIT_429="true"
    echo "PASS: Triggered 429 with Retry-After on burst request #${i}"
    break
  fi
done

if [[ "$HIT_429" != "true" ]]; then
  echo "FAIL: Did not trigger 429 within ${BURST_COUNT} requests (increase BURST_COUNT above RATE_LIMIT_PER_MIN)" >&2
  exit 1
fi

echo "ALL LIVE SMOKE CHECKS PASSED."
