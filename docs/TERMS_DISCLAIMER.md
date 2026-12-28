# Terms of Use, Scope Limitations & Non-Reliance Disclaimer

## 1. Informational & Non-Statutory Use Only
The **Regional Business Registry & Compliance Lookup API** aggregates and normalizes publicly available data from third-party government registries, VAT validation services, and open legal-entity directories on an **"AS IS" and "AS AVAILABLE"** basis.

- **Not a KYB / AML / KYC Provider**: This API is **not** a regulated Know-Your-Business (KYB), Know-Your-Customer (KYC), Anti-Money Laundering (AML), sanctions screening, or identity verification service.
- **Not a Credit Bureau or Consumer Reporting Agency**: Responses must not be used as credit reports, creditworthiness determinations, or consumer eligibility decisions (including under FCRA or equivalent regional laws).
- **Not Legal Advice or Statutory Proof**: Normalized fields (`compliance.status`, `tax_clearance_valid`, `annual_returns_up_to_date`, `confidence`) are informational indicators derived from public endpoints and do **not** constitute a statutory certificate of incorporation, certificate of good standing, tax clearance certificate, or legal opinion.

Every `LookupResponse` carries an explicit `disclaimer`, `coverage_level`, `warnings`, and `source_urls` so downstream applications can verify records directly against official authorities.

## 2. Jurisdiction Coverage Disclosures (`coverage_level`)

| Region | `coverage_level` | Official Sources | Scope & Limitations |
| :--- | :--- | :--- | :--- |
| **`GB`** | `full_registry` | UK Companies House REST API | Covers UK-registered companies, LLPs, and filings; excludes sole traders and unincorporated partnerships. Contains public sector information licensed under the Open Government Licence v3.0. |
| **`US`** | `public_filings_only` | SEC EDGAR & GLEIF | Covers federal SEC-reporting public issuers and entities with an ISO 17442 LEI only. **Private state-level LLCs and corporations without SEC filings or an LEI are not covered.** |
| **`EU`** | `vat_and_entity_check` | European Commission VIES & GLEIF | Validates EU cross-border VAT registration numbers via VIES and enriches entity metadata via GLEIF. Certain member states (e.g., `DE`, `ES`) mask company names/addresses in VIES responses due to national privacy rules. |
| **`NG`** | `registry_adapter_beta` | Corporate Affairs Commission (CAC Nigeria) | Public search normalization for Nigerian registered companies and business names; availability and field completeness depend on the public CAC portal. |
| **`SG`** | `open_data_basic` | ACRA Open Data (`data.gov.sg`) | Basic Singapore UEN entity registration metadata from ACRA's public Open Data dataset (updated monthly); excludes officers, shareholders, and paid-up capital. |

## 3. Non-Reliance & Caller Responsibilities
By calling this API, you agree that:
1. You will independently verify critical legal, tax, financial, or regulatory compliance decisions against official primary registry filings (`source_urls`) before relying on them.
2. You will not use this API to violate upstream registry fair-access policies, scrape bulk personal data, or circumvent per-user rate limits.
3. Upstream availability, schema changes, or maintenance windows (e.g., EU VIES member-state outages or SEC maintenance) may result in `502` or `504` responses, which are outside the API operator's control.
