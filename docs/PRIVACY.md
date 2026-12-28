# Privacy, Data Minimization & Retention Notice

This document describes how the **Regional Business Registry & Compliance Lookup API** handles query inputs, public registry records, and temporary caches in alignment with **EU GDPR**, **UK GDPR**, and the **Nigeria Data Protection Act (NDPA)**.

## 1. Data Minimization & Purpose Limitation
- **Public corporate records only**: The service queries official public corporate registries, federal securities filings, VAT validation portals, and open data directories (`GB`, `US`, `EU`, `NG`, `SG`).
- **Optional officer/PSC retrieval**: Personal data that may appear in public corporate registers (such as UK director names or Persons with Significant Control) is **not fetched by default** (`include_officers=false`). Callers must explicitly opt in when they have a lawful basis to process officer/beneficial-owner data.
- **No persistent database of personal records**: The microservice does **not** maintain a long-term relational or document database of companies, officers, or API consumers.

## 2. Ephemeral Caching & Retention Caps
- **Short default cache TTL**: Cached responses in Redis expire automatically after **`CACHE_TTL_SECONDS=900` (15 minutes)** by default (hard upper cap in application config: `86400` seconds / 24 hours; `SG` ACRA Open Data uses a 24-hour TTL because ACRA updates its public dataset monthly without exposing officer PII).
- **Hashed cache & rate-limit keys**:
  - Lookup cache keys hash the normalized query (`SHA-256`) alongside `region`, `query_type`, and `adapter_version` (`rbrcl:v1:lookup:<region>:<version>:<type>:<sha256>`), avoiding plaintext search terms in Redis key names.
  - Per-user rate-limit counters hash `X-RapidAPI-User` (or client IP fallback) with `SHA-256` and expire automatically after **60 seconds**.
- **Graceful Redis bypass (`REDIS_OPTIONAL=true`)**: When Redis is disabled or temporarily unavailable, lookups bypass the cache cleanly and retain zero response payload data in memory after the HTTP response completes.

## 3. Logging Hygiene
- Application logs exclude request/response entity payloads and apply `SecretRedactingFilter` to strip API keys, proxy secrets, and Redis credentials.
- Operators deploying the API should configure log retention in their cloud provider to **<= 30 days** and avoid logging full `POST /v1/lookup/company` request bodies.

## 4. Regulatory Alignment (GDPR / UK GDPR / NDPA)
- **Controller vs. Processor / Independent Controller**: API consumers integrating this API into onboarding, vendor due diligence, or invoicing workflows act as Data Controllers for their end-user/counterparty queries and are responsible for establishing a lawful basis (e.g., legitimate interests or contract performance) and providing privacy notices to data subjects.
- **Source of truth for corrections & erasure**: Because cached entries expire automatically within minutes and originate from statutory public registers (Companies House, SEC EDGAR, GLEIF, EU VIES, CAC Nigeria), data subjects seeking rectification or suppression of public register records must contact the relevant official registry authority; once updated upstream, expired cache entries automatically reflect the updated record.
- **International transfers**: Queries are routed exclusively to the official registry endpoints of the region requested by the caller (`GB`, `US`, `EU`, `NG`, or `SG`) plus GLEIF (`api.gleif.org`) where LEI enrichment applies.
