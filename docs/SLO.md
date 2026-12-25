# Service level objective (D6)

**Declared on 2026-10-22, before any load test was run.** The git history shows this file
committed before `loadtest/results/` contains anything. The target was not changed after the
results were seen. The results and the analysis are in [REPORT.md](REPORT.md#6-load-test).

## Objective

| Item | Target |
|---|---|
| Measured quantity | Latency of a **complete run**: from the `POST /v1/advisories` request to the moment polling first sees `status=completed`. Not the 202 submission call alone. |
| Objective | **p95 ≤ 30 s** |
| Supporting objectives | Error rate (HTTP 5xx + runs that end `failed`) < 1 %. Submission call p95 ≤ 300 ms. |
| Load at which it must hold | Up to **2 new runs per second** sustained (a busy national HR shared-service centre, see below). |
| Model during the test | `llm-stub`: a fixed response per prompt after a log-normal delay, median 1.2 s, σ 0.35. This matches provider latencies seen in development. |

## Justification against section 1 of the brief

* The desk answers statutory questions that HR teams otherwise send to a specialist or to legal
  counsel. That turnaround is hours to days. An HR officer will wait for an advisory to load the
  way they wait for a report, so tens of seconds is acceptable and minutes is not. 30 s is the
  limit we chose for "wait on the page" rather than "come back later".
* A correct, verified answer matters more than a fast one: a wrong answer creates legal exposure.
  The latency budget therefore leaves room for the full agent loop. That loop is intake (1 call),
  research (3 to 5 calls and 2 to 4 tool calls), and the verifier (re-fetch plus 1 call), with up to
  two revisions. A typical run is 5 to 6 model calls at about 1.2 s each, plus retrieval, so
  roughly 8 to 12 s of work. The rest of the 30 s budget absorbs queueing under load and the
  revision path.
* Load: about 2 runs/s, or 7,200 per hour, is far above what one organisation's HR team generates.
  It represents a shared desk serving many establishments. We test to the point of failure anyway
  (see the report) to find where the target breaks and which component is responsible.

## How it is measured

`loadtest/locustfile.py` submits a run, polls every 0.5 s, and records a custom Locust request
type `RUN complete_run` timed from submission to completion. Locust computes p50/p95 and RPS for
it. The Grafana panel *End-to-end run latency* shows the same quantity from the worker's
`run_e2e_latency_seconds` histogram, so the two can be cross-checked.
