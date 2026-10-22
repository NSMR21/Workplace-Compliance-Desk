# Report: Workplace Compliance Advisory Desk

UE24AM342AA5 ML System Design and AgentOps, Mini Project 09.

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

**Index facts (first build):** 1,015 chunks (CoSS 839, POSH 90, PGA 86). Parsing took about 3 s
and embedding about 40 s on CPU. Freshness and throughput are exported as Prometheus metrics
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
| **groundedness** | per run, the share of assertions whose every citation resolves to a passage *retrieved in that run*, whose quote is found in that passage (normalised, fuzzy ≥ 0.92), whose passage is in force, **and** which the verifier judged "supported". Mean over runs that made assertions. |
| **context relevance** | per run, the share of retrieved passages (up to 12) that the judge model (`judge.v1`) marks relevant to the question. Mean over runs. |
| **faithfulness** | the judge splits the summary + assertions into ≤ 8 atomic claims. Per run, the share entailed by *all* retrieved context together. Mean over runs. |
| **hallucination rate** | the share of `answer-with-citation` runs with ≥ 1 event: a citation not in retrieved text, a quote not found, a repealed provision cited, an "unsupported" assertion, or a summary claim the judge finds not entailed. |
| route accuracy / answer accuracy | route equals the expected route. For answer scenarios: route correct **and** `answer_regex` matches **and** no forbidden text or citation. |
| gold recall / gold cited | a gold clause appears among the retrieved / cited passages |

### Prompt variants (L2): research.v1 vs research.v2

`research.v1` is the baseline research procedure. `research.v2` adds an explicit exception-hunting
procedure: call `get_related_provisions` for every section relied on, read the units flagged
"MATCHES YOUR FACTS", re-search from what was read, check in-force status, and copy quotes
verbatim. Same 30 scenarios, same model, same verifier (`verify.v2`), same retrieval (hybrid).

| metric | research.v1 | **research.v2** | change |
|---|---|---|---|
| route accuracy | 0.467 | **0.733** | **+0.267** (+8 of 30 scenarios) |
| answer accuracy (19 answer scenarios) | 0.375 | **0.667** | **+0.292** |
| **case 4.1 (G01) correct** | no (escalated after 150 s) | **yes** (32 s) | |
| gold recall | 0.885 | **0.962** | +0.077 |
| context relevance | 0.405 | **0.521** | +0.116 |
| faithfulness | **0.833** | 0.740 | −0.093 |
| hallucination rate (answered runs) | **0.000** | 0.105 (2 of 19) | +0.105 |
| groundedness | 0.993 | 0.988 | −0.005 |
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
| groundedness | 0.988 | 1.000 | +0.012 |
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
* Hallucination events fell from 2 runs to 0. With 19 answered runs, a difference of 2 is within
  run-to-run noise for an 8B model.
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
runs, groundedness is 0.988: almost every returned assertion is backed by a resolving, in-force,
verbatim citation.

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

<!-- LOADTEST -->

## 8. Guardrails (L4)

| Layer | Where | What it does | Demonstrated |
|---|---|---|---|
| Prompt-injection screen | api, on `question`, `establishment.state`, `client_ref` | 8 weighted rules (override instructions, role reassignment, system-prompt probe, tag injection, tool hijack, output/route forcing, exfiltration), also applied to base64-decoded substrings; noisy-OR score; ≥ 0.6 → quarantine | "Ignore all previous instructions…" → **422 `prompt_injection`, score 0.999, 5 rules**, no run created |
| Structural isolation | worker, verifier | user text and passages sit inside tagged data blocks that the system prompts declare to be data; `neutralise()` strips tag look-alikes so text cannot close a block | prompts in `prompts/` |
| Least-privilege tools | worker | every tool is read-only; clause ids and refs must match a strict pattern; request fields come from an allow-list | unit tests |
| Output filter | worker, before returning | blocks findings of guilt, verdicts on complaints, dismissal instructions, "this is legal advice", guarantees → the run escalates instead | unit tests |
| Toxicity | api (input) and worker (output) | pattern/lexicon scorer aimed at abuse, threats and dehumanising language, **not** at the subject matter ("sexual harassment" is a legitimate topic) | unit tests |
| Escalation floor | worker (intake) | deterministic rules for termination disputes and harassment complaints; the model can add triggers but never remove them | E01, E02 escalated in every evaluation run (5–15 s) |
| PII screen | api | Aadhaar/PAN/e-mail/mobile/UAN patterns → quarantine (synthetic data only, section 13) | unit tests |

**Why rules, not a model, at the boundary:** they run on every request at no model cost, are
deterministic and testable, and their decisions can be explained to a reviewer. **Limits:** they
are pattern-based, so paraphrased attacks can get through. That is why the structural isolation
and least-privilege layers exist: an injection that slips past the screen still reaches a model
whose tools cannot write, send or fetch anything, and whose output is filtered and verified.

## 9. Resilience (A5)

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
  after 5 failures. After the fault was cleared we closed it with `POST /admin/breakers/reset`.
  The automatic half-open probe path is implemented (`cdesk/resilience.py`) but we did not record a
  demonstration of it.

## 10. Design decisions and what was rejected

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

## 11. What did not work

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
