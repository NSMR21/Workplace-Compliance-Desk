# Incident log

Every entry below is a real failure that happened while this system was built (October 2026). IDs
follow the order the entries were logged; *When* gives the time each failure occurred (IST).

| ID | When | Severity | Component | Summary |
|---|---|---|---|---|
| INC-001 | 22 Oct 18:30 | Low | dev environment | git and bind mounts failed on long Windows paths |
| INC-002 | 22 Oct 18:48 | High (stack would not start) | ingest / retriever | ImportError from a transitive OpenTelemetry upgrade |
| INC-003 | 22 Oct 18:51 | High (stack would not start) | ingest / retriever | `transformers` silently disabled PyTorch |
| INC-004 | 22 Oct 19:00 | Medium (wrong behaviour, safe) | verifier | verify.v1 rejected every draft from a small model; the s.53 case always escalated |
| INC-005 | 22 Oct 19:00 | Low | research tools | model sent lists as tool arguments; tool error loop |
| INC-006 | 22 Oct 19:10 | Medium (wrong behaviour, safe) | research ↔ verifier | revise loop oscillated between two correct citations |
| INC-007 | 22 Oct 18:41 | Medium (caught in test) | guardrails | escalation rule missed a complaint, and a draft fix over-triggered |
| INC-008 | 22 Oct 19:19 | Medium (lost 30 min of eval) | eval runner / quality | eval crashed at scenario 29 of 30 and wrote no results |
| INC-009 | 22 Oct 20:15 | Low (lost 30 min) | load test | Windows path rewriting + Locust shape class made every run empty |
| INC-010 | 28 Oct 12:07 | Medium (answered where it should escalate) | guardrails / intake | "Should I fire him?" got an answer instead of an escalation |
| INC-011 | 28 Oct 13:31 | Medium (answered where it should escalate) | intake / boundary | an off-topic statement naming a person got an answer |

---

### INC-001: Repository on a deep Windows path broke git and bind mounts
* **Symptom.** `git add` failed with `Filename too long` under `observability/grafana/provisioning/...`.
  The working folder also turned out to be virtualised for the desktop app, so a Docker bind mount
  of `./observability/prometheus.yml` would have pointed at a path the Docker engine cannot see.
* **Cause.** Windows `MAX_PATH` (260 characters) combined with a deeply nested working directory.
* **Fix.** `git config core.longpaths true`. Prometheus, Grafana and Locust configuration are now
  **baked into small images** (`observability/Dockerfile.*`, `loadtest/Dockerfile`) instead of
  bind-mounted. This makes a clean clone independent of the host path.
* **Follow-up.** The README recommends cloning to a short path on Windows.

### INC-002: `docker compose up` failed at ingest: `ImportError: cannot import name 'ReadableLogRecord'`
* **Symptom.** `service "ingest" didn't complete successfully: exit 1`. The retriever never started.
* **Confirmation.** `docker compose logs ingest`: `chromadb` → `opentelemetry.exporter.otlp.proto.grpc`
  → `ImportError ... opentelemetry.sdk._logs`.
* **Cause.** `chromadb` pulled the newest `opentelemetry-exporter-otlp-proto-grpc`, which needs a
  newer OpenTelemetry SDK than the 1.33.1 we pin for our own tracing. The shared library was
  installed afterwards and downgraded the SDK underneath it.
* **Fix.** Pin `opentelemetry-exporter-otlp-proto-grpc==1.33.1` and `opentelemetry-sdk==1.33.1` in
  `services/retriever/requirements.txt` so the resolver chooses a compatible set.
* **Lesson.** Unpinned transitive dependencies of a vector store can break observability imports.
  The runbook now has a section for "stack stops at ingest".

### INC-003: Embedding model failed to load: `NameError: name 'nn' is not defined`
* **Symptom.** Same as INC-002, immediately after its fix.
* **Confirmation.** The log line `[transformers] Disabling PyTorch because PyTorch >= 2.6 is required
  but found 2.5.1+cpu`.
* **Cause.** We pinned CPU torch 2.5.1, and `sentence-transformers` resolved a `transformers` release
  that requires torch ≥ 2.6. `transformers` disables torch with a warning instead of failing, and
  the model class then fails later.
* **Fix.** CPU torch 2.8.0 in `services/retriever/Dockerfile`.

### INC-004: verify.v1 sent every draft back; the s.53 case always escalated (94 s, 17 model calls)
* **Symptom.** The difficult case (section 4.1) returned `legal-counsel-review` with "Self-verification
  failed after the maximum number of revisions".
* **Confirmation.** Run trace (`/v1/advisories/{id}/trace`): the verifier's `overlooked_modifiers`
  listed **all nine** provisos and Explanations of s.53 on every attempt, including ones that
  cannot apply (working journalists, piece-rated employees).
* **Cause.** verify.v1 asked an open question ("list any modifier that changes the conclusion").
  The small development model (8B, local) answered "all of them". The system behaved safely: no
  unverified answer was returned. But it was useless for the case that matters most.
* **Fix.** verify.v2. The verifier service now pre-selects *candidate* exceptions: uncited
  provisos/Explanations of the cited sections whose wording matches the request's facts (for
  example "expiration of fixed term employment" ↔ `separation_reason=expiry_of_fixed_term`). The
  model answers two yes/no questions per candidate. The same fact matching also ranks provisos
  in the research agent's `get_related_provisions` tool.
* **Result.** The s.53 case answered correctly in 15.7 s after one revision (see REPORT.md).

### INC-005: Tool-argument errors burned the step budget
* **Symptom.** `tool_error` steps: `invalid ref "['CSS2020:s53(2)', 'CSS2020:s53(1)', ...]"` and
  `get_clause` called with `{"ref": ...}` instead of `{"clause_id": ...}`.
* **Cause.** The small model passed lists, or used the wrong key.
* **Fix.** Tools accept the common aliases and fan out a list of up to 4 refs. The research prompt
  now says "one string per argument". Validation of the *values* is unchanged (strict clause-id
  pattern), so this does not weaken the injection defences.

### INC-006: Revision loop oscillated between two correct provisions
* **Symptom.** Draft 2 cited the second proviso (eligibility). The verifier then raised the third
  proviso (pro-rata amount) as "applies, not reflected". Draft 3 *replaced* the second proviso with
  the third, and the verifier raised the second again. The run escalated after 3 attempts.
* **Cause.** The revise instruction said "revise the conclusion and cite it", which the model read
  as "replace". One judgement was also self-contradictory: "applies: true", effect "would not
  apply".
* **Fix.** Revise instructions are now additive ("KEEP the assertions that were supported and ADD
  a separate assertion..."). The verifier discards candidate judgements whose own explanation says
  the provision does not apply.

### INC-007: Escalation trigger false negative, then false positive (caught by unit tests)
* **Symptom.** `test_escalation_triggers` failed: "A woman employee has filed a complaint alleging
  harassment by her manager" did not trigger `harassment_complaint`. The first fix
  (`complaint of ... harassment`) then made the general question "Within what time must a
  complaint of sexual harassment be made?" (eval scenario P02) escalate as if a complaint existed.
* **Fix.** Rules now require an act of complaining (filed/made/lodged... a complaint/allegation)
  or a complaint *against a person*. There are regression tests for both directions. Because the
  rule set is a deterministic floor, the intake model can still add a trigger the rules miss.

### INC-008: Evaluation batch crashed at scenario 29 of 30 and wrote nothing
* **Symptom.** `TypeError: 'NoneType' object is not iterable` in `cdesk/quality.py::score_run`.
  `eval/results/v2_hybrid.json` was empty after about 30 minutes of model time.
* **Cause.** For a run that never reached the verifier (an escalation), the result's
  `verification.checks.entailment` is `null`. The scorer used `.get("entailment", [])`, which does
  not help when the key exists with value `None`. The runner gathered all scenarios with
  `asyncio.gather`, so one exception lost every result.
* **Fix.** `... .get("entailment") or []`. Each scenario's errors are now caught and recorded
  inside the batch. A new `--reuse {scenario: run_id}` option **re-scores existing runs** from
  their traces. The 29 completed runs were recovered from Postgres
  (`runs WHERE client_id='eval-v2_hybrid'`) and not re-executed.
* **Lesson.** Batch jobs that cost real time must persist or tolerate per-item failure. The audit
  trail in Postgres made recovery possible.

### INC-009: First load-test matrix produced no data (30 minutes lost)
* **Symptom.** All 10 Locust runs ended at once. The logs showed
  `PermissionError: [Errno 13] Permission denied: 'C:'`. The first fix then produced runs with
  0 requests.
* **Cause 1.** Git Bash on Windows rewrites arguments that look like POSIX paths. `--csv /tmp/w1_u5`
  reached the container as `C:/Users/.../tmp/w1_u5`. (The same mechanism broke `--reuse /app/...`
  in the evaluation runner.)
* **Cause 2.** Locust uses *any* `LoadTestShape` class defined in the locustfile, ignoring `-u/-r`.
  Our opt-in step shape returned `None` when not enabled, which ends the test immediately.
* **Fix.** `export MSYS_NO_PATHCONV=1` in `scripts/loadtest.sh`; the printed summary is the record
  (no CSV path); the step shape class is only defined when `LOCUST_STEP=1`. A 40 s smoke run was
  added before the full matrix.
* **Lesson.** Smoke-test a long batch with one short iteration first.

### INC-010: "Should I fire him?" got an answer instead of an escalation
* **Symptom.** A manual test through the web client asked "An employee has been not attending the
  office meetings. Should i fire him?". It returned `answer-with-citation`, citing the POSH Act's
  definition of "employee" (run `run_544e87e181804e1e9586`, stub model).
* **Confirmation.** The trace showed no escalation trigger at intake. The deterministic rules
  covered termination *disputes* ("wrongfully terminated", "challenge the dismissal") but not a
  request to *decide* a dismissal. The stub's intake never adds triggers, and its verifier passes any
  citation that resolves.
* **Cause.** For termination decisions the F7 floor depended on the model. A real model would
  probably route this question to counsel (the corpus has no rules on dismissal for misconduct), but
  nothing guaranteed it.
* **Fix.** A new deterministic trigger, `termination_decision`, in `common/cdesk/guardrails.py`. It
  fires on a first-person decision ("should I/we fire …", "we are considering dismissing …") or a
  specific person ("fire him"). General statutory questions ("can an employer dismiss a woman during
  maternity leave?") stay answerable. Unit tests added. Across the 30 evaluation questions it fires
  only on E01, which must escalate anyway.
* **Follow-up.** After the fix the same question was still answered, now from the whole-run cache.
  Its key covers the question, facts, index version and prompt versions, but not the escalation
  rules. The cached runs were deleted
  (`redis-cli --scan --pattern 'runcache:*' | xargs redis-cli del`) and the question then
  escalated with basis "Escalation required by policy (F7): termination_decision". After any rule
  change, clear the run cache.
* **Lesson.** Escalation for decisions the desk may not make should not depend on the model.

### INC-011: An off-topic statement naming a person got an answer
* **Symptom.** In the web client, "Nivas is not been attending to official meeting." returned
  `answer-with-citation`, citing CoSS s.8(2) (removal of members of Social Security boards), which
  shares only the word "meeting" with the input (run `run_1722fdfd196e4f63866e`, stub model).
* **Confirmation.** The trace showed domain `other`, no escalation trigger, and a stub draft that the
  stub verifier passed. The PII screen did not flag the name: it covered only Aadhaar, PAN, e-mail,
  mobile and UAN.
* **Cause.** Two gaps. Nothing deterministic stopped a question outside the desk's three domains
  from reaching the research agent, and the boundary had no check for person names (section 13 of
  the brief: synthetic data only).
* **Fix.**
  1. Intake escalates a question classified `other` when the caller did not choose an in-scope
     domain, with the basis "Outside the desk's scope …" (`worker/graph.py`; the research agent's
     success metric skips these runs). Of the 30 evaluation questions only E04 (minimum wage) is
     affected, and it must escalate anyway.
  2. The PII screen flags a name after an honorific (Mr, Ms, Dr, Shri, Smt …) or after "named" /
     "name is". On 16 Nov a bare name ("Sreeram resigns after 2 years …") still got an answer, so a
     vocabulary check was added: a capitalised word outside `common/cdesk/wordlist.txt` (22k words,
     built by `scripts/build_wordlist.py`) is treated as a name and the request is quarantined. A
     unit test checks that no evaluation or example question is mistaken for a name. 131 common first
     names (`first_names.txt`) are matched in any case. Names that are everyday words, and unlisted
     names written in lower case, can still pass.
  3. The whole-run cache key now includes a rules version (`cdesk.guardrails.RULES_VERSION`), so a
     rule change can no longer leave an old answer in the cache (see INC-010).
* **Lesson.** Scope is a policy decision: enforce it before the model, not after.
