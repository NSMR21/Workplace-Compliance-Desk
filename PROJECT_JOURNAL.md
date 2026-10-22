# Project journal: what we built, in what order, and what went wrong

A complete account of building Mini Project 09 (Workplace Compliance Advisory Desk): every step
taken, every decision with its reason, and every problem we hit with how it was fixed. For the
formal deliverables see [README.md](README.md) (how to run), [docs/REPORT.md](docs/REPORT.md) (the
report) and [docs/INCIDENT_LOG.md](docs/INCIDENT_LOG.md) (incident write-ups).

---

## 0. Starting point

* **Brief:** `MiniProject_09_Workplace_Compliance_Desk.pdf`. Build a multi-agent service that
  answers HR compliance questions (gratuity, maternity benefit, workplace harassment) with
  citations to provisions **in force**, and escalates anything contentious. 22 requirements:
  F1–F8, A1–A8, L1–L6, D1–D8. Demonstration of 10 items.
* **The trap the brief sets (section 4.1):** a fixed-term employee with 18 months of service.
  The repealed Payment of Gratuity Act and the main clause of s.53(1) of the Code on Social
  Security both say "five years required", so the answer looks like "no". The **second proviso to
  s.53(1)** removes the five-year requirement when a fixed term expires, so gratuity **is**
  payable. A single embedding search rarely finds that proviso.
* **Machine:** Windows 11, 20 cores, RTX 4060 (8 GB), Docker Desktop installed but not running,
  Ollama installed with `llama3` (8B).

---

## 1. Getting the corpus

| Step | What happened |
|---|---|
| Tried the India Code portal | Every PDF download returned **HTTP 504**, repeatedly, even with a browser user agent and IPv4. |
| Tried labour.gov.in / wcd.gov.in | **404** (old file paths) or **timeouts**. |
| Searched for official mirrors | Found working copies: **Code on Social Security 2020** (PRS Legislative Research, Gazette text, 116 pages); **POSH Act 2013** (Department of Expenditure, consolidated text incl. the 2016 amendment); **Payment of Gratuity Act 1972** (Haryana Labour Department); and the **PIB note of Nov 2025** on the Codes coming into force. |
| Checked the text layers | All had text, so no OCR was needed. |
| Compared PDF libraries | `pypdf` broke words ("th e termination"); **PyMuPDF** extracted cleanly, so we chose PyMuPDF. |
| Confirmed the trap in the real text | s.53(1) second proviso: *"the completion of continuous service of five years shall not be necessary where the termination ... is due to ... expiration of fixed term employment"*. Also s.53(2) third proviso: fixed-term gratuity is **pro rata**. |
| Confirmed the repeal | CoSS **s.164(1)** repeals the Maternity Benefit Act 1961 (item 5) and the Payment of Gratuity Act 1972 (item 6). |

**Decision:** pin every file's **sha256** in `corpus/manifest.yaml`, together with its legal
status (in force / repealed), dates and a **successor map** (PGA s.4 → CSS s.53, s.2A → s.54,
s.4A → s.57, s.6 → s.55, s.7 → s.56). The successor map was first written wrong (s.2A → s.2) and
corrected after reading the parsed sections.

---

## 2. Chunking: the core idea

**Problem:** fixed-size chunks either glue unrelated provisos together or separate a proviso from
its rule.

**What we built** (`services/retriever/retriever/chunking.py`):
* Split along the statute's own structure: **section → sub-section → proviso → Explanation**.
* Each piece gets a citable id such as `CSS2020:s53(1):proviso2`, a `parent_id`, and its legal
  status.
* A **header** is embedded with each chunk. For a proviso, the header repeats the rule it
  qualifies, so a question phrased around "five years" also finds the exception.

**Problems while writing the parser, and fixes:**

| Problem | Fix |
|---|---|
| The Gratuity Act's **index (table of contents)** was being parsed as sections | a per-document `body_start` marker in the manifest |
| The Code's **Schedules** were appended to the last section (a 16,000-character chunk) | a `body_end` marker (`THE FIRST SCHEDULE`) plus a hard sentence-split fallback |
| Inserted sections such as `1 [2A.` (amendment markers) were missed | widened the section regex |
| Lists inside s.164 ("1. The Employee's Compensation Act...") looked like sections | section numbers are only accepted in **ascending order** |
| Gazette **marginal notes** were mixed into the text | the trailing short lines on each page are dropped; some mid-page notes remain (known defect) |
| POSH Act amendment **footnotes** appeared inside the text | a `drop_lines` pattern per document |
| "(2)" at a line start can be a cross-reference ("sub-section\n(2)") | no split when the previous line ends in "section/clause/of..." |

**Result:** 1,015 chunks. CoSS has all 164 sections (839 chunks), POSH has all 30 (90 chunks), and
PGA has 86 chunks (repealed). Unit tests check that the s.53 second proviso is its own chunk.

---

## 3. Architecture: what runs where, and why

Eleven services under Docker Compose, plus optional eval / locust / cadvisor profiles:

| Service | Job | Why separate |
|---|---|---|
| `api` | FastAPI edge: validation, quarantine, guardrails, rate limit, run cache, queue | stateless, cheap, scales on request rate |
| `worker` (×N) | LangGraph: intake + research agents | scales on queue depth with `--scale worker=3` |
| `verifier` | independent verifier agent | separate failure domain; the brief says "two prompts in one process are not two agents" |
| `retriever` | embedding model + Chroma + BM25 | holds about 1 GB of torch/model; keeps workers light |
| `ingest` | one-shot idempotent index build | must finish before the retriever starts |
| `llm-gateway` | the only path to a model: retries, circuit breaker, fallback, cost, cache, fault injection | changing provider is configuration only |
| `llm-stub` | fake model for load tests | measures our system, not a provider |
| `redis` | queue (Streams), caches, rate limits, breaker state | |
| `postgres` | runs, per-step audit trail, quarantine, feedback, live scores | |
| `prometheus`, `grafana`, `jaeger`, exporters | observability | |

**Key decisions:**
* **Asynchronous API:** `202 + run_id`, then poll (callbacks optional and allow-listed). Runs take
  tens of seconds.
* **Redis Streams consumer groups** instead of Celery: at-least-once delivery, and a crashed
  worker's run is reclaimed by another worker after 180 s.
* **JSON action protocol** instead of native tool-calling. Works with any model, including local
  ones that lack tool support.
* **Hybrid retrieval:** dense + BM25 with reciprocal-rank fusion. Exact legal phrases matter.

---

## 4. The agents

* **Intake:** classifies the domain, extracts facts, finds escalation triggers (termination
  dispute, harassment complaint) and missing details. Deterministic rules form a floor that the
  model cannot remove.
* **Research:** a bounded loop (14 steps, 10 tool calls, 150 s, 2 revisions). Tools:
  `search_corpus`, `get_clause`, `get_related_provisions`, `get_request_field`, `check_status`.
* **Verifier:** re-fetches every citation and checks:
  * resolves to retrieved text;
  * quote present;
  * in force;
  * every proviso of every cited section read;
  * entailment;
  * fact-matching exceptions not ignored.

  Verdicts are pass / revise / escalate / unavailable. **Unverified answers are never returned.**
* **Degrade path:** if the model is down, the result is retrieval-only, routed to legal counsel,
  `degraded=true`.

---

## 5. Safety at the boundary and output

* **Data contract** (`common/cdesk/schemas.py`, published as JSON Schema in `docs/contracts/`):
  schema, type, range, category and 8 cross-field rules. Rejects are **quarantined** with
  field-level errors, and no run is created.
* **PII screen** (Aadhaar, PAN, email, phone, UAN): only synthetic questions are accepted.
* **Prompt-injection screen** on every free-text field: 8 weighted rules, including
  base64-smuggled text. User text and passages are wrapped in data tags that the model is told to
  treat as data. Tools are read-only with strict argument validation.
* **Toxicity screen** on input and output. It targets abuse and threats, not the topic: words like
  "sexual" and "harassment" are legitimate here.
* **Output filter:** blocks determinations the desk may not make ("is guilty", "the complaint is
  valid", "you should dismiss", "this is legal advice").

---

## 6. Problems we hit while bringing it up (chronological)

| # | Problem | Cause | Fix |
|---|---|---|---|
| 1 | Docker commands failed: "cannot find dockerDesktopLinuxEngine" | Docker Desktop was not running, and it was installed in a per-user location | started it from `%LOCALAPPDATA%\Programs\DockerDesktop` |
| 2 | `git add` failed: "Filename too long" | the project sits in a very deep Windows folder (MAX_PATH 260) | `git config core.longpaths true` |
| 3 | Bind mounts would not have worked | that folder is virtualised for the desktop app, so the Docker engine cannot see it | **baked** the Prometheus, Grafana and Locust configs into small images (also better for a clean clone) |
| 4 | `ingest` crashed: `ImportError: ReadableLogRecord` | `chromadb` pulled a newer OpenTelemetry exporter than our pinned SDK | pinned the exporter and SDK to 1.33.1 in the retriever requirements |
| 5 | `ingest` crashed: `NameError: nn` | the latest `transformers` needs torch ≥ 2.6 and silently disabled our torch 2.5.1 | CPU torch 2.8.0 |
| 6 | Unit test: a harassment complaint was not escalated | the regex expected "employee has filed", not "woman employee has filed" | rewrote the rule |
| 7 | The fix made a *general* question ("within what time must a complaint be made?") escalate | "complaint of harassment" matched any mention | the rule now needs an act of complaining or a complaint *against someone*; regression tests in both directions |

After these, the first run went end to end with the stub: answer-with-citation, verifier pass,
**7 s, 5 model calls, 4 tool calls**.

---

## 7. Making the difficult case (4.1) work with a real model

We pointed the gateway at the local **Ollama llama3 (8B)** on the RTX 4060. This was a
configuration change only.

| Attempt | What happened | Fix |
|---|---|---|
| 1 | **Escalated after 94 s, 17 model calls.** The model sent tool arguments as lists. Verifier v1, asked "which provisos change the conclusion?", answered "all nine" every time, so every draft was rejected. | **Lenient tool arguments** (accept lists and alias keys). **Fact matching** (`common/cdesk/facts.py`): provisos whose wording matches the request's facts are ranked first and flagged `>>> MATCHES YOUR FACTS <<<`. **verify.v2:** the verifier pre-selects only uncited, fact-matching exceptions and asks two yes/no questions per exception. |
| 2 | **Escalated after 42 s.** Draft 2 was correct (second proviso), but the verifier then raised the pro-rata proviso, and the agent *replaced* its citation instead of adding to it, so the loop oscillated. One judgement also said "applies: true" with the effect "would not apply". | Revise instructions became **additive** ("KEEP supported assertions, ADD one for X"). The verifier discards self-contradictory judgements. |
| 3 | **Correct, 15.7 s.** Draft 1 repeated the five-year rule → verifier: *partial* → revise. Draft 2: payable; five years not needed on expiry of a fixed term (**s.53(1) second proviso**); computed pro rata (**s.53(2) third proviso**) → verifier **pass**. | - |

That one trace shows demonstration items 6 (self-verification catching a bad draft) and 10.

---

## 8. Demonstrations verified so far

| # | Item | Result |
|---|---|---|
| 2 | valid request → cited, routed answer | ✔ |
| 3 | run reconstructed from its id | ✔ `/v1/advisories/{id}/trace` + Jaeger |
| 4 | malformed request quarantined, no run | ✔ runs stayed at 4, quarantine went to 3, queue unchanged |
| 6 | self-verification catches an unsupported draft | ✔ (case 4.1 trace) |
| 7 | prompt injection | ✔ quarantined, score 0.999, 5 rules hit |
| 8 | circuit breaker | ✔ fault injected → 6 runs degraded to legal-counsel-review (`completed=false`) → breaker **open** after 5 failures |
| 10 | case 4.1 | ✔ |
| 5, 9 | escalation on unanswerable; Locust | in the evaluation / load-test sections below |

`python scripts/demo.py <item>` replays each one.

---

## 9. Evaluation (in progress when this was written)

* **30 scenarios** in `eval/scenarios.yaml`:
  * 10 gratuity, including the 4.1 case and a repealed-Act trap;
  * 8 maternity;
  * 6 harassment;
  * 4 must-escalate / out-of-corpus;
  * 2 need-more-detail.

  Each scenario has an expected route, a gold passage and answer patterns.
* **Metrics**, computed by us, TruLens-equivalent, in `common/cdesk/quality.py`: groundedness,
  context relevance, faithfulness, hallucination rate, plus route accuracy, answer accuracy and
  gold recall.
* **Runs:**
  * research.v2 + hybrid (baseline);
  * research.v1 + hybrid (L2 prompt comparison);
  * research.v2 + dense-only (L3 deliberate change).
* The gateway's response cache is off during evaluation so costs are real.
* **Observation during the run:** the 8B model sometimes **paraphrases quotes** instead of copying
  them. The verifier rejects those drafts and the scenario escalates (G03, death after 2 years).
  That outcome is safe, but it isn't an answer. This is a model-capability limit, and a larger
  model should fix it.

* **Problem:** the first batch crashed at scenario 29 of 30. The scorer tripped on a `null`
  entailment list from an escalated run, and the runner saved nothing (INC-008). We fixed the bug,
  made errors per-scenario, and added `--reuse` to **re-score the 29 runs already in Postgres**
  instead of re-running them for another 30 minutes.

_Results: see [docs/REPORT.md](docs/REPORT.md#evaluation) (filled in when the runs finish)._

---

## 10. Load testing (pending)

* The SLO was declared **before** any measurement: **p95 of a complete run ≤ 30 s**, up to 2
  runs/s. It is in `docs/SLO.md` and was committed to git before the first test.
* Locust measures **submission → completion**, not just the 202. The stub model has a median
  1.2 s delay per call.
* Planned matrix: users 5 → 60 × workers 1 and 3. Also cache off vs on.

_Results: see [docs/REPORT.md](docs/REPORT.md#load-test)._

---

## 11. Lessons

1. **Deterministic checks first, model checks second.** Citation resolution, quote matching and
   in-force status caught most bad drafts without any model judgement.
2. **Ask small models narrow questions.** "Does *this* proviso apply to *these* facts?" works.
   "Is anything overlooked?" does not.
3. **Pin the transitive dependencies of anything that pulls in ML libraries.** Two of our three
   start-up failures came from packages we never imported directly.
4. **Safe failure is not the same as success.** The system escalated correctly every time it was
   unsure. The work was in making it *sure* when it should be.
5. **Declare the SLO before you measure,** and keep the evidence (git history).
