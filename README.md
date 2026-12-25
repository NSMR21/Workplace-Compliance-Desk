# Workplace Compliance Advisory Desk

A multi-agent service that takes an HR compliance question about Indian labour law (gratuity,
maternity benefit, workplace sexual harassment), validates it, retrieves the provisions **in force**,
and returns one of three things:

* a **cited advisory**;
* a **request for more establishment detail**;
* an **escalation to legal counsel**, with the basis stated.

Every citation is checked against the retrieved statutory text before anything is returned. The
system never gives a legal opinion.

*Mini Project 09, UE24AM342AA5 ML System Design and AgentOps.*

## Team

| Name | SRN |
|---|---|
| Nagalapuram Sai Mukesh Reddy | PES1UG24AM170 |
| Darisi Anantha Venkata Sreeram | PES1UG24AM076 |
| Dandu Nivas Reddy | PES1UG24AM075 |

**Contact:** Nagalapuram Sai Mukesh Reddy ([NSMR21](https://github.com/NSMR21)), saimukeshreddy.n@gmail.com

| | |
|---|---|
| Agents | intake + research (LangGraph, tool-calling loop) in `worker`; an independent **verifier** service |
| Retrieval | LangChain + Chroma + BM25 hybrid over structure-aware statutory chunks (section → sub-section → proviso → Explanation) |
| Serving | FastAPI, asynchronous: `202 + run_id`, then poll (or callback), with a Redis Streams queue |
| Ops | OpenTelemetry → Jaeger, Prometheus + Grafana, structured JSON logs with correlation IDs, Locust |
| Docs | [Architecture](docs/ARCHITECTURE.md) · [Report](docs/REPORT.md) · [Data contract](docs/DATA_CONTRACT.md) · [SLO](docs/SLO.md) · [Runbook](docs/RUNBOOK.md) · [Incident log](docs/INCIDENT_LOG.md) · [Project plan](docs/PROJECT_PLAN.md) |

---

## 1. Quick start (works with no API key)

**Prerequisites**
* Docker Desktop (Windows/macOS) or Docker Engine + Compose v2 (Linux), with about 8 GB RAM
  allocated to Docker.
* Internet access on the **first** start. Images and the small embedding model are downloaded
  once, then cached in a Docker volume.
* On Windows, clone to a short path such as `C:\src\compliance-desk` (see
  [INC-001](docs/INCIDENT_LOG.md)).

```bash
git clone <this repository> compliance-desk
cd compliance-desk
cp .env.example .env          # Windows PowerShell: Copy-Item .env.example .env
docker compose up -d --build
```

The first build takes about 5–10 minutes, mostly for the retriever image (CPU PyTorch). The
start-up order is enforced with health checks:
`postgres/redis → ingest (builds the index, then exits 0) → retriever → llm-gateway → verifier → worker → api`.

Check that it is up:

```bash
docker compose ps             # every long-running service "healthy"; ingest "Exited (0)"
curl http://localhost:8080/health
```

Open **http://localhost:8080** (the web client), pick an example and submit.

With the `.env.example` defaults the model is the bundled **stub**. It gives fixed responses
after a realistic delay, so the whole pipeline runs without a key. The stub's answers are canned.
For real advice, configure a model provider (next section).

## 2. Choosing a model provider

The agents only talk to `llm-gateway`, which accepts any **OpenAI-compatible** chat-completions
endpoint. Changing provider is a configuration change only. Edit `.env`, then run
`docker compose up -d llm-gateway`.

| Option | `.env` settings |
|---|---|
| Hosted free tier (any OpenAI-compatible provider) | `LLM_BASE_URL=<provider base URL ending in /v1>` `LLM_API_KEY=<key>` `LLM_MODEL=<model id from the provider's list>` |
| Local Ollama on the host | `LLM_BASE_URL=http://host.docker.internal:11434/v1` `LLM_API_KEY=` `LLM_MODEL=<a model you have pulled>` |
| Stub (default; load tests) | `LLM_BASE_URL=http://llm-stub:8000/v1` `LLM_MODEL=stub-model` |

* Use a model that follows JSON instructions well. Instruction-tuned models of 8B parameters and
  up work; larger ones revise less often (see the report).
* Set a spending limit on any paid account. Also set `LLM_PRICE_INPUT_PER_M` /
  `LLM_PRICE_OUTPUT_PER_M`; they are used only to *report* cost.
* An optional fallback provider (`LLM_FALLBACK_*`) is used automatically when the primary's
  circuit breaker is open.

## 3. Using the API

```bash
# submit (202 + run id)
curl -s -X POST http://localhost:8080/v1/advisories \
  -H "Content-Type: application/json" -H "X-Client-Id: my-team" \
  -d '{"question":"An employee engaged after 21 November 2025 on a written fixed-term contract of 18 months has completed the contract. Is gratuity payable?",
       "domain_hint":"gratuity","as_of_date":"2027-06-15",
       "employee":{"employment_type":"fixed_term","separation_reason":"expiry_of_fixed_term","contract_term_months":18}}'

# poll until status == completed
curl -s http://localhost:8080/v1/advisories/<run_id>

# full reconstruction: every tool call, query, passage, prompt version, latency, tokens, cost, verification
curl -s http://localhost:8080/v1/advisories/<run_id>/trace

# feedback
curl -s -X POST http://localhost:8080/v1/advisories/<run_id>/feedback -H "Content-Type: application/json" \
  -d '{"satisfactory": true, "reason_code": "correct"}'
```

| Endpoint | Purpose |
|---|---|
| `GET /docs` | OpenAPI (interactive) |
| `GET /v1/contract` | published request/result/feedback JSON Schemas ([docs/contracts](docs/contracts)) |
| `GET /v1/feedback/summary` | aggregated feedback |
| `GET /v1/quality/live` | live-sampled quality metrics over time |
| `GET /v1/reports/cost` | cost per run, cost per 100 runs, largest cost driver |
| `GET /v1/prompts` | prompt registry and active versions |
| `GET /v1/stats` | run / quarantine / queue counts |
| `GET /v1/quarantine` | quarantined requests (header `X-Admin-Token`) |

## 4. Observability

| Tool | URL | What to look at |
|---|---|---|
| Grafana | http://localhost:3000 (anonymous view; admin login in `.env`) | dashboard **Compliance Desk**: p50/p95, error rate, throughput, availability, per-agent success, steps, tool calls, retries, uptime, per-container CPU/memory, cost, cache, breaker, live quality |
| Jaeger | http://localhost:16686 | service `worker` → trace `agent_run`, spanning api → worker → retriever/gateway/verifier |
| Prometheus | http://localhost:9090 | raw metrics |
| Logs | `docker compose logs -f worker` | JSON lines with `correlation_id`, `run_id`, `trace_id` |

Optional per-container cAdvisor metrics: `docker compose --profile cadvisor up -d cadvisor`. This
works on Linux hosts. On Docker Desktop the dashboard uses each service's own process metrics.

## 5. Demonstration script

`python scripts/demo.py <item>` needs only the Python standard library on the host.

| # | Item | Command |
|---|---|---|
| 1 | clean clone to a working system | section 1 above |
| 2 | valid request → routed, cited recommendation | `python scripts/demo.py valid` |
| 3 | one run traced end to end | `python scripts/demo.py trace <run_id>` and Jaeger |
| 4 | malformed request quarantined, no run started | `python scripts/demo.py malformed` (compare the before/after counts) |
| 5 | unanswerable → escalation | `python scripts/demo.py unanswerable` |
| 6 | self-verification catches an unsupported draft | `python scripts/demo.py case41`, then `trace`: verdict `revise` → `pass` |
| 7 | prompt injection → guardrail | `python scripts/demo.py injection` |
| 8 | circuit breaker opens, degradation path | `python scripts/demo.py breaker` |
| 9 | Locust against the SLO, and `--scale` | section 7 |
| 10 | the fixed-term gratuity case (s.53(1), second proviso) | `python scripts/demo.py case41` |

## 6. Evaluation (L2, L3)

A fixed set of 30 scenarios is in [eval/scenarios.yaml](eval/scenarios.yaml). Each has an expected
route, the supporting passage(s), and answer patterns. The set includes the s.53 case, repealed-Act
traps, escalations and out-of-corpus questions. It runs in a container against the live system:

```bash
docker compose --profile eval run --rm -T eval --label v2 > eval/results/v2.json
docker compose --profile eval run --rm -T eval --label v1 --prompts research=v1 > eval/results/v1.json
docker compose --profile eval run --rm -T eval --label dense --retrieval-mode dense > eval/results/dense.json
python scripts/compare_eval.py eval/results/v2.json eval/results/v1.json
```

Use a real model for evaluation; the stub's answers are canned. Metric definitions are in
`common/cdesk/quality.py`, and the results are in the [report](docs/REPORT.md#4-evaluation).

## 7. Load test and scaling (D6, A7)

Use the stub model (`LLM_BASE_URL=http://llm-stub:8000/v1`, the `.env.example` default), so the
test measures this system and not a provider's rate limits. The SLO, **p95 of a complete run ≤ 30 s**,
is declared in [docs/SLO.md](docs/SLO.md).

```bash
docker compose up -d --scale worker=1
docker compose --profile loadtest run --rm -T locust -f locustfile.py --headless \
  -u 20 -r 2 -t 3m --csv results/w1_u20 --host http://api:8000
docker compose up -d --scale worker=3          # then repeat with --csv results/w3_u20
```

`bash scripts/loadtest.sh` runs the whole matrix (users × worker count). It switches the caches off
for the run and saves each Locust summary (RPS, p50, p95 per request type) to `loadtest/results/`. The results and the bottleneck analysis are in the
[report](docs/REPORT.md#6-load-test).

## 8. Development

```bash
pip install -c constraints.txt -e common pyyaml pymupdf pytest
pytest -q tests                      # chunker, contract, guardrails, quality checks
python scripts/make_dashboard.py     # regenerate the Grafana dashboard
python scripts/export_contracts.py   # regenerate the JSON Schemas
docker compose run --rm ingest python -m retriever.ingest status     # index freshness record
```

### Repository layout

```
common/cdesk/          shared library: config, contracts (schemas.py), guardrails, resilience
                       (retry/breaker), prompts registry, db, clients, quality metrics, tracing, logging
services/api/          FastAPI edge + static web client
services/worker/       LangGraph orchestrator, intake + research agents, tools
services/verifier/     verifier agent service
services/retriever/    chunker, idempotent ingest CLI, hybrid retriever API
services/llm_gateway/  provider abstraction, retries, circuit breaker, cost, cache, fault injection
services/llm_stub/     OpenAI-compatible stub for load tests
prompts/               versioned prompts (*.vN.yaml)
corpus/                statutes (PDF) + manifest (status, dates, hashes, successor map)
eval/                  scenarios + batch runner + results
loadtest/              Locust file + results
observability/         Prometheus config, Grafana provisioning + dashboard
docs/                  report, architecture, contracts, SLO, runbook, incident log, plan
constraints.txt        exact versions of every Python package in the images (how to regenerate: see its header)
```

## 9. Configuration

Everything environment-specific is in `.env` (template: [.env.example](.env.example), with every
variable commented). The repository contains no credentials, endpoints or model identifiers
outside that template (D4).

## 10. Limits and scope

* The corpus covers the Code on Social Security 2020 (in force from 21 Nov 2025), the POSH Act
  2013, and the repealed Payment of Gratuity Act 1972. The repealed Act is kept so that it can be
  recognised and refused. State rules and notifications (for example the current gratuity
  ceiling) are not in the corpus, so the desk says what the Code delegates rather than guessing a
  figure.
* Synthetic questions only. Requests that look like they contain personal identifiers are
  rejected.
* Output is an advisory for a qualified professional, not a legal opinion.
