# Corpus confirmation and project plan (Evaluation 1)

## Corpus confirmation

| Document | Status in the system | Source used | Text layer | Indexed units |
|---|---|---|---|---|
| The Code on Social Security, 2020 (No. 36 of 2020) | **in force from 21 Nov 2025** | PRS Legislative Research copy of the Gazette text | yes | 839 chunks, ss. 1–164 |
| The Sexual Harassment of Women at Workplace (Prevention, Prohibition and Redressal) Act, 2013 (No. 14 of 2013) | **in force** (from 9 Dec 2013) | Department of Expenditure copy of the consolidated text (incl. the 2016 "Internal Committee" amendment) | yes | 90 chunks, ss. 1–30 |
| The Payment of Gratuity Act, 1972 (No. 39 of 1972) | **repealed 21 Nov 2025** by CoSS s.164(1); included deliberately | Haryana Labour Department copy | yes (contains case-law annotations) | 86 chunks |
| PIB explainer on the Code on Social Security (22 Nov 2025) | provenance for the commencement date only, not indexed | static.pib.gov.in | yes | - |

* The India Code portal returned HTTP 504 to automated downloads from our network during
  collection. We used official or archival mirrors, and their sha256 hashes are pinned in
  `corpus/manifest.yaml`. Before the final submission the hashes can be swapped for the India Code
  PDFs: update the manifest and rerun `ingest`, which re-embeds only the chunks that changed.
* The maternity benefit questions are answered from Chapter VI of the Code (ss. 59–83). The
  repealed Maternity Benefit Act, 1961 is listed as repealed in the manifest notes but is not
  indexed. The repealed Gratuity Act alone is enough to exercise the repeal-detection path.
* No document needs OCR. The chunker (`services/retriever/retriever/chunking.py`) handles the
  Gazette layout: running heads, marginal notes and hyphenation.

## Prioritisation

The demonstration gate ("if it does not start and serve a valid request, zero marks") decides the
order. We build a thin end-to-end path first and then deepen it. We do not build any component to
completion before the rest exists.

| Phase | Weeks | Scope | Requirements |
|---|---|---|---|
| 0. Thin slice | 1–2 | compose up: api → queue → worker (a single research step) → retriever (dense) → gateway (stub); web client; health checks | F1, A4 (basic), D3, D4, A8 |
| 1. The difficult case | 3 | structure-aware chunking, hybrid retrieval, `get_related_provisions`, verifier service, revise loop, escalation routes | F3–F7, A1–A3, L1 |
| 2. Boundary and safety | 4 | contract + quarantine, PII/injection/toxicity screens, output filter, rate limiting | F2, D1, L4, D7 (rate limit) |
| 3. Measurement | 5 | evaluation set (30) + runner + metrics, prompt variants, the one deliberate change | L2, L3 |
| 4. Operations | 6 | OTel/Jaeger, Prometheus/Grafana, per-step cost, SLO declared, Locust with stub, `--scale`, breaker demo | D5, D6, A5–A7, L5 |
| 5. Hardening | 7 | caching with measured effect, feedback + live scoring, runbook, incident log, report | D7, L6, D8 |

**Deliberately de-scoped (with reasons):**
* TruLens itself. We implemented the four feedback functions directly (`cdesk/quality.py`), so each
  number is auditable. TruLens's dependency footprint conflicted with our pinned OpenTelemetry
  versions (see INC-002 for a similar conflict).
* Model-based toxicity classifiers. A transparent lexicon/pattern scorer runs on every request
  without a model call. Its limits are listed in the report.
* Cloud deployment, which is out of scope per the brief.

## Risks

| Risk | Mitigation |
|---|---|
| Free-tier rate limits during the demo | stub default; local Ollama as a fallback provider; circuit breaker + degrade path |
| Small models fail at multi-step tool use | JSON action protocol (no native tool-calling needed); lenient tool args; verifier gate |
| The repealed Act is retrieved for current questions | status metadata + default in-force filter + verifier rejects repealed citations + successor map |
| Proviso not retrieved (the s.53 case) | proviso-level chunks with the qualified rule in the header; `get_related_provisions`; verifier completeness check |
