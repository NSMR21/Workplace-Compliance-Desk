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

<!-- RESULTS -->
