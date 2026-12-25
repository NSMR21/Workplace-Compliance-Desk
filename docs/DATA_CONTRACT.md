# Data contracts (D1, F1)

Contract version: **1.2.0** (`cdesk.schemas.CONTRACT_VERSION`). Machine-readable JSON Schemas
generated from the enforcing models are in [contracts/](contracts/). Regenerate them with
`python scripts/export_contracts.py`. The live service also serves them at `GET /v1/contract`.
Interactive OpenAPI docs are at `http://localhost:8080/docs`.

## External interfaces

| Interface | Direction | Contract |
|---|---|---|
| `POST /v1/advisories` | client → desk | `advisory_request.schema.json` + headers below |
| `GET /v1/advisories/{run_id}` | desk → client | `run_status.schema.json` |
| `GET /v1/advisories/{run_id}/trace` | desk → operator | run reconstruction (see README) |
| `POST /v1/advisories/{run_id}/feedback` | client → desk | `feedback.schema.json` |
| Callback (optional) | desk → client | `POST {callback_url}` with `{run_id, status, result}`; result as in `run_status` |
| Corpus | publisher → ingest | `corpus/manifest.yaml`: doc_id, file, sha256, status, dates, successor map |
| Model provider | gateway → provider | OpenAI-compatible `/chat/completions` |

### Headers

| Header | Required | Rule |
|---|---|---|
| `X-Client-Id` | yes | `^[A-Za-z0-9_.-]{3,40}$`. Key for rate limiting and budget. Missing or invalid: rejected and quarantined (`reason: schema`, `loc: header.X-Client-Id`). |
| `X-Correlation-ID` | no | propagated end to end; generated if absent |
| `X-Admin-Token` + `X-Prompt-Overrides` / `X-Retrieval-Mode` / `X-Cache-Bypass` | no | evaluation only; 403 without a valid admin token |

## Request fields and validation rules

| Field | Type | Range / category | Notes |
|---|---|---|---|
| `question` | string | 15–2000 chars | free text. Screened for PII, injection and toxicity. |
| `domain_hint` | enum | gratuity, maternity_benefit, workplace_harassment, other, unknown | default `unknown` |
| `as_of_date` | date | 1972-09-16 ≤ d ≤ today+1y | default today |
| `establishment.type` | enum | factory, mine, plantation, shop_or_establishment, office, other | |
| `establishment.employee_count` | int | 0–5,000,000 | |
| `establishment.state` | string | 2–40, letters/space/.&- | free text, screened |
| `employee.employment_type` | enum | permanent, fixed_term, contract_labour, apprentice, gig_or_platform, other | |
| `employee.engagement_date`, `separation_date` | date | 1950-01-01 .. today+10y | |
| `employee.separation_reason` | enum | superannuation, retirement, resignation, death, disablement, expiry_of_fixed_term, termination_by_employer, not_separated, other | |
| `employee.gender` | enum | female, male, other, undisclosed | |
| `employee.months_of_service` | int | 0–720 | |
| `employee.monthly_wages_inr` | number | 0–10,000,000 | |
| `employee.contract_term_months` | int | 1–120 | |
| `client_ref` | string | ≤64, `^[A-Za-z0-9_.:-]+$` | free text, screened |
| `callback_url` | URL | http(s); host must be in `CALLBACK_ALLOWED_HOSTS` at delivery time | |

Unknown fields are rejected at every level (`extra="forbid"`).

**Cross-field rules** (`cross_field_errors`):

1. `separation_date ≥ engagement_date`
2. `engagement_date ≤ as_of_date`
3. `separation_reason = expiry_of_fixed_term` requires `employment_type = fixed_term`
4. `contract_term_months` only applies to `fixed_term`
5. `separation_reason = not_separated` forbids a `separation_date`
6. `months_of_service` must agree with the dates within ±1 month
7. `domain_hint = maternity_benefit` with `gender = male` is rejected
8. `domain_hint = workplace_harassment` with `employee_count = 0` is rejected

**Boundary guardrails** (also quarantine): PII patterns (Aadhaar, PAN, e-mail, Indian mobile, UAN, person names)
in free text, because only synthetic queries are accepted. Then prompt-injection and toxicity
scores at or above threshold on any free-text field.

## Rejection response (422)

```json
{"error": "request rejected at the ingestion boundary", "reason": "cross_field", "run_started": false,
 "quarantine_id": "q_6909e830796241b1", "contract_version": "1.2.0",
 "errors": [{"loc": "employee.separation_date", "msg": "separation_date is before engagement_date", "type": "cross_field"}]}
```

`reason` is one of: `malformed_json`, `schema`, `cross_field`, `pii`, `prompt_injection`,
`toxicity`. Quarantined records are kept in the `quarantine` table with field-level errors (a PII
payload is redacted). Admins can list them with `GET /v1/quarantine` and the `X-Admin-Token`
header.

## Result (`run_status.result`)

| Field | Meaning |
|---|---|
| `route` | `answer-with-citation`, `request-more-establishment-detail` or `legal-counsel-review` |
| `basis` | why this route, naming the deciding provision or the reason for escalation |
| `assertions[].citations[]` | `clause_id`, `statute`, `label` (e.g. "Section 53(1), second proviso"), `status`, verbatim `quote` |
| `escalation` | `{required, to: legal-counsel or none, reason}` |
| `verification` | verifier verdict, checks, attempts |
| `degraded` / `completed` | true/false. A degraded or incomplete run is never `answer-with-citation`. |
| `prompt_versions` | the prompt version used for every agent |
