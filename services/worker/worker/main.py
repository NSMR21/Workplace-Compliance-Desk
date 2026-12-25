"""Agent worker: consumes runs from the Redis stream, executes the LangGraph, persists the result.

Queue semantics (A4, A2 failure handling): Redis Streams consumer group. A message is ACKed only
after the result is persisted. If a worker dies mid-run its message stays pending; every worker
periodically XAUTOCLAIMs messages idle longer than STREAM_CLAIM_IDLE_MS and re-runs them (a run
has no external side effects except the optional callback, so a re-run is safe). After three
delivery attempts the run is closed as an escalation, never as an answer.

Scaling: ``docker compose up --scale worker=3``; each replica runs WORKER_CONCURRENCY runs at once.
"""
from __future__ import annotations

import asyncio
import datetime as dt
import json
import logging
import os
import random
import signal
import socket
import time
from urllib.parse import urlparse

import httpx
import redis.asyncio as aioredis
from opentelemetry import context as otel_context
from prometheus_client import Counter, Gauge, Histogram, start_http_server

from cdesk.clients import LLMClient, RetrieverClient
from cdesk.config import get_settings
from cdesk.db import Database
from cdesk.logging import correlation_id_var, run_id_var, setup_logging
from cdesk.prompts import PromptRegistry
from cdesk.quality import score_run
from cdesk.schemas import AdvisoryResult
from cdesk.tracing import extract_context, setup_tracing, tracer
from worker.graph import Deps, build_graph
from worker.tools import ToolContext

log = logging.getLogger("worker")
S = get_settings()
WORKER_ID = f"{socket.gethostname()}-{os.getpid()}"

# ---- A6 metrics (per agent) ---------------------------------------------------------------------
AGENT_TASKS = Counter("agent_tasks_total", "Agent task outcomes", ["agent", "outcome"])
RUNS = Counter("runs_total", "Completed runs", ["route", "outcome"])
STEPS = Histogram("agent_steps_per_run", "LLM steps per run", ["agent"], buckets=(0, 1, 2, 3, 4, 6, 8, 10, 14, 20))
TOOLS = Histogram("agent_tool_calls_per_run", "Tool calls per run", ["agent"], buckets=(0, 1, 2, 3, 4, 6, 8, 10, 15))
E2E = Histogram("run_e2e_latency_seconds", "Submission to final result", ["route"],
                buckets=(1, 2, 4, 6, 8, 10, 15, 20, 30, 45, 60, 90, 120, 180))
EXEC = Histogram("run_exec_latency_seconds", "Worker execution time of a run", ["route"],
                 buckets=(1, 2, 4, 6, 8, 10, 15, 20, 30, 45, 60, 90, 120))
QUEUE_WAIT = Histogram("run_queue_wait_seconds", "Time between submission and pickup",
                       buckets=(.05, .1, .25, .5, 1, 2, 4, 8, 15, 30, 60))
STEP_LAT = Histogram("agent_step_latency_seconds", "Per-step latency", ["agent", "step_type"],
                     buckets=(.01, .05, .1, .25, .5, 1, 2, 4, 8, 15, 30, 60))
RUN_RETRIES = Counter("run_llm_retries_total", "Provider retries attributed to runs")
RUN_COST = Counter("run_cost_usd_total", "Cost of runs (USD at list price)")
INFLIGHT = Gauge("worker_inflight_runs", "Runs executing in this worker")
REDELIVERED = Counter("runs_redelivered_total", "Runs reclaimed from a dead/stuck worker")
LIVE = Histogram("live_quality_score", "Live-sampled quality metrics", ["metric"],
                 buckets=(0, .2, .4, .5, .6, .7, .8, .9, .95, 1.0))
LIVE_HALLU = Counter("live_hallucination_runs_total", "Live-sampled runs with a hallucination event")
LIVE_N = Counter("live_scored_runs_total", "Live-sampled runs scored")


class W:
    redis: aioredis.Redis
    db: Database
    http: httpx.AsyncClient
    llm: LLMClient
    retriever: RetrieverClient
    prompts: PromptRegistry
    stop = asyncio.Event()


async def _step_metrics(run_id: str) -> dict:
    rows = await W.db.fetchall(
        "SELECT agent, step_type, latency_ms FROM run_steps WHERE run_id=%s", run_id)
    agg: dict = {}
    for r in rows:
        if r["latency_ms"] is not None:
            STEP_LAT.labels(r["agent"], r["step_type"]).observe(r["latency_ms"] / 1000)
        a = agg.setdefault(r["agent"], {"llm": 0, "tool": 0})
        if r["step_type"] in ("llm", "tool"):
            a[r["step_type"]] += 1
    for agent, a in agg.items():
        STEPS.labels(agent).observe(a["llm"])
        TOOLS.labels(agent).observe(a["tool"])
    return agg


async def _deliver_callback(url: str, payload: dict) -> None:
    allowed = {h.strip() for h in S.callback_allowed_hosts.split(",") if h.strip()}
    host = urlparse(url).hostname or ""
    if host not in allowed:
        log.warning("callback host not allowed", extra={"host": host})
        return
    for attempt in range(3):
        try:
            r = await W.http.post(url, json=payload, timeout=5)
            if r.status_code < 500:
                return
        except Exception:
            pass
        await asyncio.sleep(0.5 * 2 ** attempt)


async def _judge(question: str, answer: str, passages: list[dict]) -> dict | None:
    prompt = W.prompts.get("judge")
    ptxt = "\n".join(f"{i}. [{p.get('clause_id')}] {p.get('text', '')[:600]}" for i, p in enumerate(passages))
    parsed, _ = await W.llm.chat_json(prompt, run_id="live-eval", agent="live_eval", step="judge",
                                      question=question, answer=answer, passages=ptxt)
    return parsed


async def _live_eval(run_id: str, question: str, result: dict, retrieved: dict) -> None:
    """L6: score a sample of live runs with the same metric definitions as the offline eval."""
    try:
        sc = await score_run(question, result, retrieved, _judge)
        await W.db.execute(
            "INSERT INTO live_scores (run_id, groundedness, context_relevance, faithfulness, hallucination, details)"
            " VALUES (%s,%s,%s,%s,%s,%s)", run_id, sc["groundedness"], sc["context_relevance"], sc["faithfulness"],
            sc["hallucination"], json.dumps({"events": sc["hallucination_events"], "judge_used": sc["judge_used"]}))
        LIVE_N.inc()
        for m in ("groundedness", "context_relevance", "faithfulness"):
            if sc[m] is not None:
                LIVE.labels(m).observe(sc[m])
        if sc["hallucination"]:
            LIVE_HALLU.inc()
    except Exception:
        log.exception("live eval failed")


async def execute(run_id: str, fields: dict) -> None:
    row = await W.db.fetchone("SELECT * FROM runs WHERE run_id=%s", run_id)
    if not row or row["status"] in ("completed", "failed"):
        return
    req = row["request"]
    meta = req.pop("_meta", {}) if isinstance(req, dict) else {}
    correlation_id_var.set(row["correlation_id"])
    run_id_var.set(run_id)
    attempts = row["attempts"] + 1
    started = time.time()
    await W.db.execute("UPDATE runs SET status='running', started_at=now(), worker_id=%s, attempts=%s WHERE run_id=%s",
                       WORKER_ID, attempts, run_id)
    QUEUE_WAIT.observe(max(0.0, started - row["created_at"].timestamp()))
    as_of = req.get("as_of_date") or dt.date.today().isoformat()
    overrides = meta.get("prompt_overrides") or {}
    tool_ctx = ToolContext(run_id=run_id, request=req, retriever=W.retriever, db=W.db,
                           retrieval_mode=meta.get("retrieval_mode"))
    deadline = time.monotonic() + S.agent_run_timeout_s
    graph = build_graph(Deps(S, W.db, W.llm, W.retriever, W.prompts, W.http, tool_ctx, deadline))
    state = {"run_id": run_id, "request": req, "as_of": as_of, "overrides": overrides}

    parent = extract_context(json.loads(fields.get("trace", "{}")))
    token = otel_context.attach(parent)
    INFLIGHT.inc()
    try:
        with tracer.start_as_current_span("agent_run") as span:
            span.set_attribute("run_id", run_id)
            span.set_attribute("attempt", attempts)
            if attempts > 3:
                final = {"result": None, "outcome": "failed", "reason": "run failed on 3 delivery attempts"}
            else:
                try:
                    final = await asyncio.wait_for(graph.ainvoke(state, config={"recursion_limit": 120}),
                                                   timeout=S.agent_run_timeout_s)
                except asyncio.TimeoutError:
                    final = {"result": None, "outcome": "timeout",
                             "reason": f"run exceeded wall-clock bound of {S.agent_run_timeout_s}s"}
            result = final.get("result")
            if result is None:  # timeout / repeated crash: never return a confident answer
                result = {"route": "legal-counsel-review", "basis": final.get("reason", "run did not complete"),
                          "domain": (final.get("intake") or {}).get("domain", "other"),
                          "summary": "The run did not complete. No answer is given; refer to legal counsel.",
                          "assertions": [], "missing_details": [],
                          "escalation": {"required": True, "to": "legal-counsel", "reason": final.get("reason", "")},
                          "verification": {"verdict": "not_run", "checks": {}, "attempts": 0},
                          "degraded": True, "completed": False}
            result["prompt_versions"] = W.prompts.active(overrides)
            result = AdvisoryResult(**result).model_dump(mode="json")
            span.set_attribute("route", result["route"])
            trace_id = format(span.get_span_context().trace_id, "032x")
    finally:
        INFLIGHT.dec()
        otel_context.detach(token)

    totals = W.llm.totals.pop(run_id, {"prompt_tokens": 0, "completion_tokens": 0, "cost_usd": 0.0,
                                       "llm_calls": 0, "retries": 0})
    agg = await _step_metrics(run_id)
    n_tools = sum(a["tool"] for a in agg.values())
    n_steps = sum(a["llm"] for a in agg.values())
    await W.db.execute(
        """UPDATE runs SET status='completed', result=%s, route=%s, degraded=%s, prompt_versions=%s,
           steps=%s, tool_calls=%s, retries=%s, prompt_tokens=%s, completion_tokens=%s, cost_usd=%s,
           finished_at=now(), trace_id=COALESCE(trace_id, %s) WHERE run_id=%s""",
        json.dumps(result), result["route"], result["degraded"], json.dumps(result["prompt_versions"]),
        n_steps, n_tools, totals["retries"], totals["prompt_tokens"], totals["completion_tokens"],
        totals["cost_usd"], trace_id, run_id)
    outcome = final.get("outcome", "unknown")
    RUNS.labels(result["route"], outcome).inc()
    E2E.labels(result["route"]).observe(time.time() - row["created_at"].timestamp())
    EXEC.labels(result["route"]).observe(time.time() - started)
    RUN_RETRIES.inc(totals["retries"])
    RUN_COST.inc(totals["cost_usd"])
    intake_ok = bool(final.get("intake", {}).get("parsed"))
    AGENT_TASKS.labels("intake", "success" if intake_ok else "failure").inc()
    if final.get("intake") and not final["intake"].get("triggers") and not final["intake"].get("out_of_scope"):
        research_ok = outcome in ("answered", "need_detail") or (outcome == "escalated" and final.get("draft") is not None)
        AGENT_TASKS.labels("research", "success" if research_ok else "failure").inc()
    AGENT_TASKS.labels("orchestrator", "success" if result["completed"] else "failure").inc()

    # whole-run cache: only verified answers are cached (D7)
    if S.run_cache_enabled and result["route"] == "answer-with-citation" and not result["degraded"]:
        await W.redis.set(f"runcache:{row['request_hash']}", run_id, ex=S.run_cache_ttl_s)
    if req.get("callback_url"):
        asyncio.create_task(_deliver_callback(req["callback_url"], {"run_id": run_id, "status": "completed",
                                                                     "result": result}))
    if run_id and random.random() < S.live_eval_sample_rate and not result["degraded"]:
        asyncio.create_task(_live_eval(run_id, req["question"], result, dict(tool_ctx.retrieved)))
    log.info("run completed", extra={"route": result["route"], "outcome": outcome, "steps": n_steps,
                                     "tool_calls": n_tools, "cost_usd": totals["cost_usd"],
                                     "exec_s": round(time.time() - started, 2)})


async def handle(msg_id: str, fields: dict, sem: asyncio.Semaphore) -> None:
    try:
        await execute(fields["run_id"], fields)
    except Exception as e:
        log.exception("run crashed", extra={"run_id": fields.get("run_id")})
        AGENT_TASKS.labels("orchestrator", "crash").inc()
        # leave unacked for redelivery unless it has crashed repeatedly
        row = await W.db.fetchone("SELECT attempts FROM runs WHERE run_id=%s", fields.get("run_id"))
        if row and row["attempts"] < 3:
            sem.release()
            return
        await W.db.execute("UPDATE runs SET status='failed', error=%s, finished_at=now() WHERE run_id=%s",
                           repr(e)[:500], fields.get("run_id"))
    await W.redis.xack(S.stream_name, S.stream_group, msg_id)
    sem.release()


async def consume() -> None:
    sem = asyncio.Semaphore(S.worker_concurrency)
    try:
        await W.redis.xgroup_create(S.stream_name, S.stream_group, id="0", mkstream=True)
    except aioredis.ResponseError as e:
        if "BUSYGROUP" not in str(e):
            raise
    last_claim = 0.0
    while not W.stop.is_set():
        await sem.acquire()
        msgs = []
        if time.time() - last_claim > 15:
            last_claim = time.time()
            _, claimed, _ = await W.redis.xautoclaim(S.stream_name, S.stream_group, WORKER_ID,
                                                     min_idle_time=S.stream_claim_idle_ms, count=1)
            if claimed:
                REDELIVERED.inc(len(claimed))
                msgs = [(S.stream_name, claimed)]
        if not msgs:
            msgs = await W.redis.xreadgroup(S.stream_group, WORKER_ID, {S.stream_name: ">"}, count=1, block=2000)
        if not msgs:
            sem.release()
            continue
        for _, entries in msgs:
            for msg_id, fields in entries:
                asyncio.create_task(handle(msg_id, fields, sem))


async def main() -> None:
    setup_logging("worker", S.log_level)
    setup_tracing("worker", S.otel_exporter_otlp_endpoint)
    start_http_server(9100)
    W.redis = aioredis.from_url(S.redis_url, decode_responses=True)
    W.db = Database(S.database_url, max_size=max(4, S.worker_concurrency * 2))
    await W.db.open(init_schema=True)
    W.http = httpx.AsyncClient(limits=httpx.Limits(max_connections=100))
    W.llm = LLMClient(W.http, S.llm_gateway_url, W.db, S.llm_call_timeout_s * 2)
    W.retriever = RetrieverClient(W.http, S.retriever_url, S.tool_timeout_s, S.retry_max_attempts,
                                  S.retry_base_delay_s)
    W.prompts = PromptRegistry(S.prompts_dir, S.prompt_versions)
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGTERM, signal.SIGINT):
        loop.add_signal_handler(sig, W.stop.set)
    log.info("worker started", extra={"worker_id": WORKER_ID, "concurrency": S.worker_concurrency})
    await consume()


if __name__ == "__main__":
    asyncio.run(main())
