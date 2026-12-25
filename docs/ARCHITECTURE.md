# Architecture

## System diagram (deployment boundaries marked)

Each box with a double border is a separately deployed container (Docker Compose service).

```mermaid
flowchart LR
  subgraph client[Client]
    W[Web client / REST caller]
  end

  subgraph edge[api container: stateless edge]
    A[FastAPI<br/>contract validation, quarantine<br/>PII + injection + toxicity screen<br/>rate limit, run cache]
  end

  subgraph data[State]
    R[(Redis<br/>Streams queue, caches,<br/>rate-limit buckets, breaker state)]
    P[(Postgres<br/>runs, run_steps audit trail,<br/>quarantine, feedback, live_scores)]
  end

  subgraph agents[worker container x N: --scale worker=3]
    O[LangGraph orchestrator]
    I[Intake agent]
    RS[Research agent<br/>tool loop]
    O --> I --> RS
  end

  subgraph verif[verifier container]
    V[Verifier agent<br/>own tools + own prompt]
  end

  subgraph ret[retriever container]
    RT[Hybrid retriever<br/>LangChain + Chroma + BM25<br/>embedding model]
  end

  subgraph ing[ingest: one-shot]
    IG[read, parse, chunk,<br/>embed, index]
  end

  subgraph gw[llm-gateway container]
    G[Provider abstraction<br/>timeout, retry, breaker,<br/>fallback, cost, cache]
  end

  M[(Model provider<br/>hosted free tier / Ollama)]
  S[llm-stub<br/>load tests]

  subgraph obs[Observability]
    PR[Prometheus] --> GF[Grafana]
    J[Jaeger]
  end

  W -- POST /v1/advisories --> A
  W -- GET /v1/advisories/id (poll) --> A
  A -- XADD run --> R
  A <--> P
  R -- XREADGROUP --> O
  RS -- search / clause / related / status --> RT
  O -- draft hand-off --> V
  V -- re-fetch citations, modifiers --> RT
  I & RS & V -- /v1/chat --> G
  G --> M
  G -. load test .-> S
  O & V --> P
  IG --> RT
  A & O & V & RT & G -. OTLP traces .-> J
  PR -. scrape /metrics .-> A & O & V & RT & G
```

## Request lifecycle

1. **Ingestion boundary (api).** The raw body is parsed and validated against the published
   contract ([DATA_CONTRACT.md](DATA_CONTRACT.md)) for schema, type, range, category and
   cross-field rules. It is then screened for PII, prompt injection and toxicity. A failure writes a
   `quarantine` row with field-level errors and returns 422 with `run_started: false`. Nothing is
   enqueued, so no agent run exists. Per-client rate limits and a daily budget apply before any of
   this.
2. **Run cache.** A canonical hash of the request facts, the index version and the active prompt
   versions is looked up. A hit returns a completed run immediately. Only verified answers are
   cached.
3. **Queue.** A run row (status `queued`) is written and the run id is added to a Redis Stream,
   together with the W3C trace context and correlation id. The caller gets `202 {run_id}`.
4. **Worker (LangGraph).**
   * *Intake agent:* domain classification (gratuity, maternity benefit, workplace harassment,
     other), entity extraction, missing details and search hints. Escalation triggers are the
     union of deterministic rules and the model's view. The model can add triggers but cannot
     remove a rule's.
   * *Research agent:* a bounded tool loop. The agent chooses each tool: `search_corpus`,
     `get_clause`, `get_related_provisions`, `get_request_field` and `check_status`. Bounds are
     14 steps, 10 tool calls, a 150 s wall clock and 2 revisions.
   * *Hand-off to the verifier* with the draft and the ids of every passage the agent retrieved.
5. **Verifier (separate service).** It re-fetches every citation from the index and runs
   deterministic checks: does the citation resolve to retrieved text, is the quote present, is the
   provision in force, does every assertion have a citation. It then checks completeness: were the
   provisos and Explanations of every cited section read? It challenges the draft with the uncited
   exceptions whose wording matches the facts, and asks a model for per-assertion entailment.
   Verdicts are `pass`, `revise` (with instructions, back to research), `escalate` and
   `unavailable`.
6. **Finalise.** An output filter blocks determinations the desk may not make, and a toxicity check
   runs. Routes are: **answer-with-citation**, **request-more-establishment-detail** or
   **legal-counsel-review**, each with a stated basis. The result, totals and cost are written to
   Postgres, and the trace is exported to Jaeger.

## Agent topology and hand-offs (A2)

| Agent | Where | Responsibility | Tools | Prompt |
|---|---|---|---|---|
| Intake | worker | classify the domain, extract facts, find escalation triggers and missing details | none (model only) | `intake.v1` |
| Research | worker | find the governing rule and every exception; draft the cited advisory | search_corpus, get_clause, get_related_provisions, get_request_field, check_status | `research.v2` (default), `research.v1` |
| Verifier | verifier service | independently check the draft; approve, send back with instructions, or escalate | fetch clauses, related provisions, legal status (its own client) | `verify.v2` (default), `verify.v1` |
| Orchestrator | worker (LangGraph) | routing, loop bounds, degradation, output guardrails | - | - |

Hand-offs are explicit state:

* intake → research: `{domain, entities, triggers, missing_details, search_hints}`
* research → verifier: `{draft, retrieved_ids, attempt}`
* verifier → research: `{verdict, instructions[]}`

**Failure mid-run:**

| Failure | Behaviour |
|---|---|
| Verifier unreachable or times out | Retried once, then `unavailable`. The run escalates. An unverified answer is never returned (A3). |
| Model provider down, or circuit open | The gateway returns 503 `degraded`. The worker takes the degrade path: retrieval-only provisions, `legal-counsel-review`, `degraded=true`, `completed=false`. |
| Retriever down | Tools retry with backoff. A tool error is shown to the agent as text so it can change strategy. If nothing verifiable is produced, the run escalates. |
| Worker process dies | The stream message stays un-ACKed. Another worker reclaims it after 180 s (`XAUTOCLAIM`) and re-runs it from the start. That is safe because runs have no side effects except the optional callback. After 3 deliveries the run closes as an escalation. |
| Loop bound reached | The agent is told once to finish. If it doesn't, the run escalates with `completed=false`. |

## Deployment boundaries: why these and not others (D3)

| Boundary | Scaling | Failure isolation | Independent release | Resource profile |
|---|---|---|---|---|
| **api** | scales on request rate; stateless | a crash loses no runs (they are in Redis/Postgres) | contract changes ship here | tiny CPU/RAM |
| **worker** | scales on queue depth (`--scale worker=N`), I/O-bound on model calls | a crashed run is reclaimed by another replica | agent and prompt changes | small RAM, mostly waiting |
| **verifier** | scaled separately from research (one verify per draft) | a different failure domain from the drafter, so a verifier crash cannot produce an answer | verification rules evolve on their own cadence | small |
| **retriever** | single replica; CPU-bound embedding of queries | an index rebuild cannot take down agents (they see tool errors and escalate) | released with the index/embedding model | **~1 GB RAM** (torch + model): the reason it is kept out of the worker image, which stays ~300 MB and fast to scale |
| **llm-gateway** | one replica is enough; breaker state is in Redis so more replicas share it | the only egress to the provider, so its circuit protects every caller | provider/model swaps are configuration only | tiny |
| **ingest** | one-shot | runs before the retriever and must succeed (`service_completed_successfully`) | data release | CPU burst |

**Rejected alternatives:**

* **Retrieval as a library inside the worker.** Every worker replica would load the embedding
  model, tripling RAM at `--scale 3`, and an index rebuild would mean redeploying the agents.
* **Verifier as a second prompt in the worker.** The brief says two prompts in one process are not
  two agents. It also loses failure isolation and independent release.
* **A single synchronous HTTP call per run.** Runs take tens of seconds. A synchronous design
  would hold connections open, time out behind proxies and couple API capacity to model latency.
  We chose a 202 response plus polling (callbacks to allow-listed hosts are optional) with a
  Redis Streams queue.
* **Celery/RQ.** Redis Streams consumer groups already give us at-least-once delivery, pending
  lists and reclaim, without another framework.

## Data and retrieval design (L1)

See [REPORT.md](REPORT.md#3-chunking-and-embedding-l1). In short: chunks follow the statute's own
structure (section, sub-section, proviso, Explanation). Each chunk carries a citable `clause_id`,
its parent, its legal status and a context header that repeats the rule a proviso qualifies.
Retrieval is hybrid: dense embeddings plus BM25, fused with reciprocal-rank fusion. Repealed text
is filtered out unless explicitly requested.
