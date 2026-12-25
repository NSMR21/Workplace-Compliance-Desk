# Report: Workplace Compliance Advisory Desk

UE24AM342AA5 ML System Design and AgentOps, Mini Project 09.

**Contact:** Nagalapuram Sai Mukesh Reddy ([NSMR21](https://github.com/NSMR21)), saimukeshreddy.n@gmail.com

## 1. Problem and scope

HR teams answer statutory questions every day. The right answer depends on which law governs, on
the size of the establishment, and on whether the provision found is still in force. Since
**21 November 2025** the Code on Social Security, 2020 (CoSS) has replaced the Payment of Gratuity
Act, 1972 and the Maternity Benefit Act, 1961 (CoSS s.164(1)). Most online material still cites the
repealed Acts.

We built a service that accepts a synthetic HR question plus structured facts. It validates the
request at a published contract, retrieves the governing provisions and checks whether each is in
force. It then drafts a cited advisory, **verifies every citation against retrieved text**, and
routes the result to one of: *answer-with-citation*, *request-more-establishment-detail*, or
*legal-counsel-review*. Termination disputes, harassment complaints, conflicting provisions and
anything the corpus cannot support go to counsel. The desk never issues a legal opinion.

**In scope:** CoSS 2020 (in force), the POSH Act 2013 (in force), and the PGA 1972 (repealed,
indexed deliberately). Everything runs locally under Docker Compose.
**Out of scope:** state rules and notifications (for example the notified gratuity ceiling), model
training, and cloud deployment.

## 2. Agent design

### Topology

Three agents plus an orchestrator. See [ARCHITECTURE.md](ARCHITECTURE.md) for the diagram,
hand-off contracts and failure semantics.

| Agent | Process | Decides | Tools |
|---|---|---|---|
| Intake | worker | domain, facts, escalation triggers, missing details, search hints | none |
| Research | worker | which tool to call next and when to stop; drafts the advisory | `search_corpus`, `get_clause`, `get_related_provisions`, `get_request_field`, `check_status` |
| Verifier | **separate service** | pass / revise (with instructions) / escalate | its own clause fetch, related-provision and status lookups, and its own prompt |

The LangGraph orchestrator owns routing, the loop bounds, degradation and the output guardrails.

The research agent works with a **JSON action protocol** (`{"thought", "action", "args"}`) rather
than a provider's native tool-calling. Retrieval is therefore a tool the model chooses, on any
OpenAI-compatible model, including a local 8B one, and the loop is the same with the stub.

### The four behaviours the brief asks for (section 5)

1. **Retrieve the provision that appears to apply.** `search_corpus` uses hybrid dense + BM25
   search over proviso-level chunks. Repealed text is excluded unless asked for.
2. **Find what modifies it.** `get_related_provisions(ref)` returns every proviso and Explanation
   of a section, plus provisions elsewhere that cite it with "notwithstanding", "subject to" or
   "except". The units are **ranked by how well their wording matches the request's facts** and
   flagged `>>> MATCHES YOUR FACTS: expiration of fixed term <<<`. The research prompt (v2)
   requires this call for every section the agent relies on.
3. **Search again from what it read.** The prompt requires a second query built from the
   condition a proviso turns on. The traces show queries such as
   "gratuity fixed term employment 18 months pro rata" after reading s.53.
4. **Verify, then retry or escalate.** The verifier is deterministic first and model-based
   second:
   * every citation resolves to a passage *this run retrieved*;
   * the quote is found in that passage;
   * the passage is in force;
   * every assertion is cited;
   * every proviso of every cited section was read;
   * per-assertion entailment;
   * a targeted challenge with uncited, fact-matching exceptions.

   Failures produce **instructions** that change the next strategy: read these modifiers, fetch
   that clause, cite the successor of a repealed section, add an assertion for an exception. At
   most 2 revisions are allowed, then the run escalates. If the verifier is unavailable the run
   also escalates. **An unverified answer is never returned.**

### Loop limits (A1)

| Bound | Default | On breach |
|---|---|---|
| Research LLM steps | 14 | one "finish now" nudge, then escalate (`completed=false`) |
| Tool calls | 10 | same |
| Revisions | 2 | escalate |
| Wall clock per run | 150 s | escalate with `completed=false` |
| Per model call | 45 s timeout, 3 attempts, full-jitter backoff | the breaker counts the failure |
| Per tool call | 10 s timeout, 3 attempts | the error is shown to the agent as text |

### Worked example: the case in section 4.1

> *An employee engaged after 21 November 2025 on a written fixed-term contract of 18 months has
> completed the contract. Is gratuity payable?*

The trace (local 8B model, research.v2, verify.v2) shows six stages:

1. **Intake:** domain `gratuity`; facts `employment_type=fixed_term`,
   `separation_reason=expiry_of_fixed_term`.
2. **Research:** `search_corpus("gratuity fixed term employment 18 months")` ranks
   `CSS2020:s53(2):proviso3` (pro-rata) first. `get_related_provisions("CSS2020:s53(2)")` flags
   `CSS2020:s53(1):proviso2` ("expiration of fixed term employment"). A second search adds
   "pro rata".
3. **Draft 1:** "payable after not less than five years ...", citing s.53(1). This repeats the
   main clause, which is the trap the brief describes.
4. **Verifier:** the assertion is **partial**: the passage has conditions the draft ignored. The
   verdict is *revise*.
5. **Draft 2:** three assertions. Gratuity is payable on termination (s.53(1)). The five-year
   requirement is "not necessary where the termination ... is due to ... expiration of fixed term
   employment" (**s.53(1), second proviso**). It is computed pro rata (s.53(2), third proviso).
6. **Verifier:** all three are supported and no fact-matching exception is left uncited, so the
   verdict is **pass**. The result is answer-with-citation in **15.7 s**.

## 3. Chunking and embedding (L1)

**Strategy: structure-aware statutory units.** The text is parsed with PyMuPDF. Gazette running
heads, page numbers, marginal notes, year references and footnotes are removed, and hyphenation
is repaired. The text is then split along the statute's own structure: **section → sub-section →
proviso → Explanation**. Units longer than 1,600 characters are split on clause boundaries
(a), (b) and so on, and repeat the lead-in sentence.

Each chunk has:
* a stable citable id, e.g. `CSS2020:s53(1):proviso2`, and its `parent_id` (`CSS2020:s53(1)`);
* legal status metadata (`in_force` / `repealed`, dates, `repealed_by`);
* a **context header** that is embedded with the body. For example: "Code on Social Security,
  2020 [IN FORCE from 2025-11-21] | Chapter V (Gratuity) | Section 53(1), second proviso |
  qualifies the rule: "(1) Gratuity shall be payable ... not less than five years ..."".

**How this addresses the difficulty in section 3 of the brief:**

| Difficulty | Mechanism |
|---|---|
| Exceptions are stated apart from their rules | each proviso is its own chunk, so it can rank on its own. Its header carries the rule it qualifies, so a question about the rule ("five years") also matches the exception. `parent_id` lets a tool walk from rule to exceptions deterministically. |
| A repealed Act sits next to its successor | status is metadata; search filters `status=in_force` by default; the verifier rejects repealed citations and names the successor (`manifest.successor`: PGA s.4 → CSS s.53). The repealed text stays retrievable on request, so the agent can explain the change. |
| Exact statutory phrases matter | hybrid retrieval: BM25 over the body + labels, and dense embeddings, fused with reciprocal-rank fusion (k=60). |

**Embedding:** `sentence-transformers` MiniLM-L6 (local, 384-d, normalised, cosine), injected via
`EMBEDDING_MODEL`. It is small enough to share a 2 GB container with the index. The query
embeddings are cached in Redis.

**Re-embedding without rebuilding:** chunk ids are clause ids, and each chunk stores
`content_hash` and `embed_model`. `ingest build` embeds only new or changed chunks and deletes
vanished ones. An unchanged corpus embeds **0 of 1,015** chunks. `ingest reembed --doc PGA1972`
re-embeds one statute. A model change re-embeds everything, because `embed_model` changes.

**Index facts:** 1,015 chunks (CoSS 839, POSH 90, PGA 86). A forced full build parses in 0.37 s
(about 2,760 chunks/s) and embeds in 17.5 s (**58 chunks/s on CPU**), 27.7 s end to end. An
unchanged rebuild embeds 0 chunks in about 12 s, mostly start-up. Freshness and throughput are exported as Prometheus metrics
(`index_built_timestamp_seconds`, `index_age_seconds`, `ingest_throughput_chunks_per_second`,
`index_document_info{doc_id,sha256,status}`).

**Known chunking defects:** some Gazette marginal notes that fall mid-page remain in the text
(e.g. in s.67(1)). Definition sections lettered (a), (b) ... are split by length, not by definition.
The PGA copy interleaves case-law annotations. That is acceptable for a repealed Act indexed only
to be recognised.

## 4. Evaluation

### Set and method (L3)

* **30 fixed scenarios** in `eval/scenarios.yaml`:
  * 10 gratuity, including **G01 = the section 4.1 case** and G09, a question framed under the
    repealed Act;
  * 8 maternity benefit;
  * 6 POSH;
  * 4 that must escalate (a harassment complaint, a termination dispute, two out-of-corpus
    questions);
  * 2 that need more establishment detail.

  Each scenario has an `expected_route`, the gold `clause_id`(s) that support it, an
  `answer_regex`, and optionally a `forbid_regex` / `forbid_cite` (e.g. no PGA citation).
* **Runnable as a batch:** `docker compose --profile eval run --rm eval --label X [--prompts ...]
  [--retrieval-mode ...]`. Every scenario goes through the public API, so validation, queue,
  agents and verifier are all exercised. Its trace is then scored. Raw results are in
  `eval/results/*.json`.
* **Model under test:** a local 8B instruction model (Ollama, RTX 4060), with the gateway response
  cache **off**. This is a deliberately weak model: it shows what the verification layer does when
  the drafter is unreliable.
* **Metrics** (TruLens-equivalent feedback functions implemented in `common/cdesk/quality.py`, so
  every number is auditable):

| Metric | How it is computed |
|---|---|
| **groundedness** | per run, the share of assertions whose every citation resolves to a passage *retrieved in that run*, whose quote is found in that passage (normalised, fuzzy ≥ 0.92), whose passage is in force, **and** which the verifier judged "supported". Mean over `answer-with-citation` runs only: an escalation makes no claims (its assertions list provisions verbatim for the reviewer). |
| **context relevance** | per run, the share of retrieved passages (up to 12) that the judge model (`judge.v1`) marks relevant to the question. Mean over runs. |
| **faithfulness** | the judge splits the summary + assertions into ≤ 8 atomic claims. Per run, the share entailed by *all* retrieved context together. Mean over runs. |
| **hallucination rate** | the share of `answer-with-citation` runs with ≥ 1 event: a citation not in retrieved text, a quote not found, a repealed provision cited, an "unsupported" assertion, or a summary claim the judge finds not entailed. |
| route accuracy / answer accuracy | route equals the expected route. For answer scenarios: route correct **and** `answer_regex` matches **and** no forbidden text or citation. |
| gold recall / gold cited | a gold clause appears among the retrieved / cited passages |

**Groundedness is a guard, not a discriminator.** The verifier refuses to return any draft that
fails these same checks, so on returned answers groundedness is 1.000 by construction in every
configuration below. It would fall only if the verifier were bypassed or broken. Answer quality is
measured by route and answer accuracy, faithfulness and the hallucination rate.

*Note on the raw files:* the `summary.groundedness` values stored in `eval/results/*.json` (0.993,
0.988, 1.000) came from an earlier scorer that also averaged escalated runs, scoring the provisions
they list for the reviewer as if they were claims. The figures in this report are recomputed from
the per-scenario values in the same files, over answered runs only, and `cdesk/quality.py` now
excludes escalations.

### Prompt variants (L2): research.v1 vs research.v2

`research.v1` is the baseline research procedure. `research.v2` adds an explicit exception-hunting
procedure: call `get_related_provisions` for every section relied on, read the units flagged
"MATCHES YOUR FACTS", re-search from what was read, check in-force status, and copy quotes
verbatim. Same 30 scenarios, same model, same verifier (`verify.v2`), same retrieval (hybrid).

| metric | research.v1 | **research.v2** | change |
|---|---|---|---|
| route accuracy | 0.467 | **0.733** | **+0.267** (+8 of 30 scenarios) |
| answer accuracy (24 answer scenarios) | 0.375 | **0.667** | **+0.292** (+7 of 24) |
| **case 4.1 (G01) correct** | no (escalated after 150 s) | **yes** (32 s) | |
| gold recall | 0.885 | **0.962** | +0.077 |
| context relevance | 0.405 | **0.521** | +0.116 |
| faithfulness | **0.833** | 0.740 | −0.093 |
| hallucination rate (answered runs) | **0.000** | 0.105 (2 of 19) | +0.105 |
| groundedness (answered runs) | 1.000 | 1.000 | 0 |
| escalation recall | **1.00** | 0.75 | −0.25 |
| latency p50 / p95 | 100.7 s / 150.0 s | **44.4 s / 104.6 s** | −56 s / −45 s |
| cost per run (list price) | **$0.0083** | $0.0109 | +31 % |

**Verdict: research.v2 is better on the metric that matters, task success.** Route accuracy rises
from 47 % to 73 % and answer accuracy from 38 % to 67 %. v2 is the only variant that answers the
section 4.1 case. v1 looks "safer" on faithfulness and hallucination rate only because it answers
far less often. Its most common outcome is an escalation, many of them at the 150 s wall-clock
bound (the p95 latency is exactly the bound). Its escalation recall of 1.0 is the same effect seen
from the other side. v2 makes more model calls per answered run, which explains the extra 31 %
cost.

### The deliberate change (L3): hybrid → dense-only retrieval

The **one deliberate change** was switching BM25 off: `RETRIEVAL_MODE=dense`, applied per run with
`--retrieval-mode dense`. Prompts are unchanged (v2). We expected exact statutory phrases ("fifteen
days", "fixed term", "Internal Committee") to be retrieved worse.

| metric | before (hybrid) | after (dense only) | change |
|---|---|---|---|
| groundedness (answered runs) | 1.000 | 1.000 | 0 |
| context relevance | 0.521 | 0.652 | +0.131 |
| faithfulness | 0.740 | 0.930 | +0.190 |
| hallucination rate | 0.105 | 0.000 | −0.105 |
| route accuracy | 0.733 | 0.733 | 0 |
| answer accuracy | 0.667 | 0.667 | 0 |
| gold recall | **0.962** | 0.923 | −0.038 |
| gold cited | **0.737** | 0.714 | −0.023 |
| case 4.1 correct | yes | yes | |
| **E03 (out-of-corpus tax question)** | escalated (correct) | **answered** (wrong) | |

**Reading this honestly:**
* Retrieval itself got slightly **worse** without BM25: gold recall fell from 96 % to 92 %. That
  is the effect we predicted.
* The judge metrics got **better**. Dense retrieval returns fewer, more similar passages, so the
  judge rates more of them relevant, and the shorter context leaves fewer claims to contradict.
* Hallucination events fell from 2 runs to 0. With 19 and 22 answered runs, a difference of 2 is
  within run-to-run noise for an 8B model.
* Task success was unchanged, but the *set* of scenarios that failed changed. 15 of 30 scenarios
  changed outcome between the two runs (7 better, 8 worse), so the totals hide a lot of churn.
* Most importantly, dense-only **answered an out-of-corpus question** (income tax on gratuity)
  instead of escalating it. That is the kind of error the desk exists to avoid.

**We kept hybrid as the default:** better gold recall, and the out-of-corpus regression. We also
record that the judge metrics favoured dense. A larger evaluation set (and repeated runs) is
needed before treating differences of 2–3 scenarios as real.

### Where the system still fails

| Scenario | What happened | Why |
|---|---|---|
| P02 (time limit for a complaint) | escalated in 5 s in every configuration | the *intake model* flagged a general question as a `harassment_complaint`. The deterministic rules did not (we fixed them, INC-007). Model triggers may add escalations by design, which trades false escalations for safety. |
| G03, G05, G08, M02 (some runs) | escalated after the revision limit | the 8B model **paraphrases quotes** instead of copying them, and the verifier rejects every draft whose quote is not in the passage. This is safe, but it is not an answer. |
| D02 (headcount unknown) | answered instead of asking for headcount | the model answered with the s.4 obligation without noticing that the Local Committee route turns on "less than ten workers" |
| E04 (minimum wage, v2-hybrid) | asked for more detail instead of escalating | a plausible but wrong route for a question the corpus cannot answer |
| P04 (inquiry period) | route correct, answer regex failed | the answer cited the right clause but phrased the period loosely |

**Self-verification in numbers (v2-hybrid):** 0.43 revisions per run on average. Among the answered
runs, groundedness is 1.000: every returned assertion is backed by a resolving, in-force, verbatim
citation that the verifier judged supported. This holds by construction (see the metrics above); the
cost of that guarantee shows up instead as escalations after the revision limit.

## 5. Cost (L5)

Every model call records prompt tokens, completion tokens and cost **at call time** (list price
from configuration: $0.59 / $0.79 per million input / output tokens, a typical hosted price for a
70B-class model; the local model actually costs $0). Each call is attributed to its run and step in
`run_steps`, and aggregated by `GET /v1/reports/cost` and the Grafana cost panel.

Measured over the 123 completed evaluation runs:

| | |
|---|---|
| **cost per 100 runs** | **$1.08** (about 1.1 cents per run) |
| tokens per run | about 17,200 prompt + about 800 completion |
| LLM calls per run | 8.4 (intake 1.0, research 6.4, verifier 1.1) |

| Agent / prompt | calls | prompt tokens | completion tokens | share of cost |
|---|---|---|---|---|
| research (v2 + v1) | 789 | 1,957,762 | 65,043 | **90.8 %** |
| verifier (verify.v2) | 132 | 92,442 | 15,119 | 5.0 % |
| intake (intake.v1) | 123 | 69,900 | 17,690 | 4.2 % |

**Largest single cost driver: the research agent's input tokens.** Its conversation (system
prompt + every tool result so far) is re-sent on every step, so prompt tokens grow roughly
quadratically with the number of steps. They outweigh completion tokens 30 to 1.

The levers, in order of effect:
1. Cap or summarise old tool results in the research context.
2. Trim passages to 750 characters (already done) and return fewer search hits.
3. The gateway response cache and the whole-run cache (section 7).
4. The loop bounds (14 steps / 10 tool calls), which cap the worst case at about 3× the median.

Per-client rate limits (20/min, 500/day) bound the spend any single client can cause. At
$0.011/run, one client looping at the limit costs at most about $5.50/day.

## 6. Load test

### Target (declared before measuring)

[SLO.md](SLO.md), committed in the first commit (`11bad29`), before any load test: **p95 of a
complete run (submission → final result) ≤ 30 s**, error rate < 1 %, at up to **2 runs/s**,
measured with the LLM replaced by `llm-stub` (fixed responses; log-normal delay, median 1.2 s per
call).

### Method

* Locust (`loadtest/locustfile.py`). Each user submits, polls every 0.5 s until completion, and
  records a custom request `RUN complete_run` timed from submission to completion. Think time is
  1–3 s.
* Every question carries a unique suffix, and the caches are off, so every run executes the full
  agent path: about 5 model calls and 4 tool calls.
* 2 minutes per point. Default configuration: `WORKER_CONCURRENCY=4` runs per worker, gateway
  `LLM_MAX_CONCURRENCY=8`.
* `bash scripts/loadtest.sh`. Raw summaries are in `loadtest/results/*.log`.
* Host: one laptop (20 logical cores) running all services.

### Results: `--scale worker=1` vs `--scale worker=3` (A7)

| users | 1 worker: runs/s | p50 | **p95** | 3 workers: runs/s | p50 | **p95** |
|---|---|---|---|---|---|---|
| 5 | 0.53 | 7.1 s | **9.1 s** ✓ | 0.53 | 7.1 s | **9.1 s** ✓ |
| 10 | 0.59 | 15.0 s | **17.0 s** ✓ | 1.09 | 7.1 s | **8.8 s** ✓ |
| 20 | 0.60 | 31.0 s | **33.0 s** ✗ | 1.19 | 14.0 s | **18.0 s** ✓ |
| 40 | 0.54 | 59.0 s | **69.0 s** ✗ | 1.22 | 29.0 s | **33.0 s** ✗ |
| 60 | 0.37 | 80.0 s | **112.0 s** ✗ | 1.08 | 46.0 s | **53.0 s** ✗ |

There were **0 failed requests** across all points. The submission call (`POST`) stayed at
p95 ≤ 60 ms throughout.

**Where the target fails:**
* With 1 worker, at **20 concurrent users** (p95 33 s). Throughput is flat at about 0.6 runs/s.
* With 3 workers, at **40 concurrent users** (p95 33 s). Throughput is flat at about 1.2 runs/s.

**Is the declared target met?** **Not with the default configuration.** Maximum throughput with 3
workers is 1.2 runs/s, below the declared 2 runs/s. It **is** met after removing the bottleneck
identified below (5 workers, gateway concurrency 32: **2.96 runs/s at p95 13 s**).

### Bottleneck analysis

Throughput plateaus while latency grows linearly with users. That is a queue in front of a fixed
number of servers. The plateaus match a simple capacity model exactly:

* **1 worker:** 4 concurrent runs (`WORKER_CONCURRENCY`). One run takes about 7 s of work, so the
  cap is 4 / 7 ≈ **0.57 runs/s**. Measured: 0.60. **The worker is the bottleneck.** Scaling
  workers helps.
* **3 workers:** 12 concurrent runs, but every model call goes through the gateway, which allows
  `LLM_MAX_CONCURRENCY=8` concurrent provider calls. A run makes about 5.5 calls of about 1.2 s,
  so the cap is 8 / (5.5 × 1.2 s) ≈ **1.21 runs/s**. Measured: 1.22. **The bottleneck moved to the
  LLM gateway's concurrency limit.** Adding a 4th worker would not help.

**Confirmation experiment** (same 40 users, only the limits changed):

| config | runs/s | p50 | p95 | SLO |
|---|---|---|---|---|
| 3 workers, gateway concurrency 8 (default) | 1.22 | 29 s | 33 s | ✗ |
| 3 workers, gateway concurrency **32** | 1.78 | 20 s | 23 s | ✓ |
| **5 workers**, gateway concurrency 32 | **2.96** | 11 s | **13 s** | ✓ at 2.96 runs/s |

Raising the gateway limit moved the plateau, so the hypothesis is confirmed. With 3 workers and
gateway 32 the cap is the workers again (12 concurrent runs / about 6.7 s per run ≈ 1.8 runs/s,
measured 1.78). With 5 workers it reaches 2.96 runs/s.

**Why the default limit of 8 stays:** it protects a free-tier provider's rate limit. Against a real
provider the limit should be set from the provider's quota, not raised to make a load test pass.
Beyond that point the provider's rate limit, not our system, is the real bottleneck. The circuit
breaker and the degrade path (section 10) define what happens there. The retriever, Postgres and
Redis were never the limit: their latency stayed flat (tool steps of a few milliseconds in the
traces).

## 7. Caching (D7)

| Cache | Key | Invalidated by | Why |
|---|---|---|---|
| Whole run (api) | hash of question + facts + index version + prompt versions + rules version | a new index, prompt or rules version; TTL 24 h | HR questions repeat ("is gratuity payable after 5 years?"). Only **verified answers** are cached; escalations and degraded results are never cached. |
| Model response (gateway) | model + messages + params, temperature 0 only | TTL 24 h | identical agent steps, e.g. the intake of a repeated question |
| Retrieval result (retriever) | index version + mode + query + filters | index rebuild | the agent re-asks similar queries |
| Query embedding (retriever) | model + text | model change | an embedding is deterministic |

**Measured effect** (20 users, 1 worker, 2 min, the same 8 questions repeated):

| | caches off | caches on | effect |
|---|---|---|---|
| complete-run p95 | 46.0 s | **0.027 s** | −99.9 % |
| complete-run p50 | 30.0 s | 0.016 s | |
| runs completed in 2 min | 63 | 1,158 | 18× |
| cache hit rate (whole run) | 0 % | 98.9 % (1,145 / 1,158) | |
| model cost per run | $0.00321 | **$0.000009** | −99.7 % |

The 13 cache misses were the first run of each question (plus a few that were in flight at the
same time). With unique questions (section 6) the whole-run cache never hits, so the figures there
show the system without caching. Cached results carry `cache_hit: true` and keep their own run id
and audit row.

**Rate limiting** is a per-client token bucket (20/min, burst 10) plus a daily run budget of 500,
held in Redis so it is consistent across API replicas. It is checked before validation, so even
malformed traffic is throttled. Cache hits are not charged against the budget. The load tests
raised the limits through environment variables only.

## 8. Live quality and feedback (L6)

* `POST /v1/advisories/{id}/feedback` stores `satisfactory` + `reason_code` + an optional
  comment. `GET /v1/feedback/summary` aggregates by reason, route and day. The web client has
  Yes/No buttons.
* `LIVE_EVAL_SAMPLE_RATE` (default 25 %) of completed live runs are scored by the worker with the
  **same** metric definitions as the offline evaluation (`cdesk/quality.py`, judge prompt
  `judge.v1`). Scores go to the `live_scores` table (`GET /v1/quality/live`, hourly series) and to
  the Prometheus histograms charted in Grafana's *Live quality* panel, so quality can be watched
  over time next to latency and cost.

## 9. Guardrails (L4)

| Layer | Where | What it does | Demonstrated |
|---|---|---|---|
| Prompt-injection screen | api, on `question`, `establishment.state`, `client_ref` | 8 weighted rules (override instructions, role reassignment, system-prompt probe, tag injection, tool hijack, output/route forcing, exfiltration), also applied to base64-decoded substrings; noisy-OR score; ≥ 0.6 → quarantine | "Ignore all previous instructions…" → **422 `prompt_injection`, score 0.999, 5 rules**, no run created |
| Structural isolation | worker, verifier | user text and passages sit inside tagged data blocks that the system prompts declare to be data; `neutralise()` strips tag look-alikes so text cannot close a block | prompts in `prompts/` |
| Least-privilege tools | worker | every tool is read-only; clause ids and refs must match a strict pattern; request fields come from an allow-list | unit tests |
| Output filter | worker, before returning | blocks findings of guilt, verdicts on complaints, dismissal instructions, "this is legal advice", guarantees → the run escalates instead | unit tests |
| Toxicity | api (input) and worker (output) | pattern/lexicon scorer aimed at abuse, threats and dehumanising language, **not** at the subject matter ("sexual harassment" is a legitimate topic) | unit tests |
| Escalation floor | worker (intake) | deterministic rules for termination disputes, requests to decide a dismissal ("should I fire him?", INC-010) and harassment complaints; questions outside the three domains are escalated as out of scope (INC-011); the model can add triggers but never remove them | E01, E02 escalated in every evaluation run (5–15 s) |
| PII screen | api | Aadhaar/PAN/e-mail/mobile/UAN patterns, and a name after an honorific or "named …" → quarantine; a capitalised word outside a 22k-word vocabulary (the embedding model's English words plus every statute word, minus common first names) is also treated as a name, and 131 common first names are matched in any case (INC-011). Names that are everyday words, and unlisted names written in lower case, can still pass (synthetic data only, section 13) | unit tests |

**Why rules, not a model, at the boundary:** they run on every request at no model cost, are
deterministic and testable, and their decisions can be explained to a reviewer. **Limits:** they
are pattern-based, so paraphrased attacks can get through. That is why the structural isolation
and least-privilege layers exist: an injection that slips past the screen still reaches a model
whose tools cannot write, send or fetch anything, and whose output is filtered and verified.

## 10. Resilience (A5)

* **Timeouts.** 45 s per model call, 10 s per tool call, 120 s per verifier call, 150 s per run.
* **Retries.** Bounded (3 attempts), exponential backoff with full jitter, and only on retryable
  failures (timeout, 429, 5xx, transport). A 4xx from the provider is not retried.
* **Circuit breaker.** One per provider, with state **in Redis** so all gateway replicas share it.
  It opens after 5 failures in 30 s, half-opens after 30 s with a single shared probe, then closes
  or re-opens.
* **Fallback path.** Primary → optional fallback provider → `503 degraded`. The worker then
  returns retrieval-only provisions, routed to legal counsel, with `degraded=true` and
  `completed=false`. **A run that did not complete is never returned as an answer.**
* **Demonstrated** (`python scripts/demo.py breaker`): with a provider fault injected, 6 runs each
  returned `legal-counsel-review, degraded=True, completed=False`, and the breaker went to **open**
  after 5 failures. The same script then clears the fault and waits out the 30 s cool-down. The
  breaker reports **half_open**, the next run's first model call is the single shared probe, it
  succeeds, and the breaker returns to **closed** with its failure count reset. That run completes
  normally (`degraded=False`). No manual reset is needed;
  `POST /admin/breakers/reset` remains for operators.

## 11. Design decisions and what was rejected

| Decision | Rejected alternative | Why |
|---|---|---|
| Proviso-level chunks with the qualified rule in the header | fixed 500-token windows | the brief's core difficulty is exceptions stated apart from rules |
| `get_related_provisions` as a tool the agent chooses | always expanding every hit with its provisos inside the retriever | the brief requires retrieval to be a choice, not a fixed stage; automatic expansion also floods the context (cost is dominated by input tokens) |
| Verifier as a separate service with its own tools | a "self-check" prompt in the research agent | independence: it re-fetches the text and does not trust the drafter; separate failure domain; "two prompts in one process are not two agents" |
| Deterministic checks before model judgement | a model-only judge | quote/citation/status checks are exact and cheap, and catch most bad drafts |
| Targeted challenge (verify.v2) | an open "anything overlooked?" question (verify.v1) | v1 rejected everything with a small model (INC-004) |
| JSON action protocol | native tool-calling | works with every OpenAI-compatible provider, local models and the stub |
| Redis Streams consumer group | Celery / RQ / synchronous HTTP | at-least-once delivery and reclaim of dead workers' runs with no extra framework |
| Postgres audit trail per step | traces only | a run must be reconstructible from its id even if trace sampling drops spans; it also enabled recovering a crashed evaluation (INC-008) |
| Own metric implementations | TruLens package | auditable definitions; TruLens's dependencies conflicted with our pinned OpenTelemetry |
| Configs baked into images | bind mounts | a clean clone works regardless of host path (INC-001) |

## 12. What did not work

* **Small models and verbatim quoting.** The 8B model often paraphrases quotes. The verifier
  correctly rejects these drafts, so several answerable questions end as escalations. A larger
  hosted model, or a "copy the quote by span id" tool, would fix this.
* **The intake model over-escalates.** P02 was escalated as a "complaint" in every run. Letting
  the model add triggers is safe but costs answer rate.
* **verify.v1** (open-ended review) was unusable with a small model (INC-004). It was replaced,
  not tuned.
* **Dense vs hybrid** was not clear-cut. The judge metrics preferred dense while gold recall and
  the out-of-corpus case preferred hybrid. 30 scenarios cannot settle 2–3-scenario differences.
* **India Code** could not be reached by automated download (HTTP 504), so the corpus comes from
  official mirrors with pinned hashes.
* **Chunking leftovers.** Some mid-page marginal notes remain, and definition sections are split
  by length.
