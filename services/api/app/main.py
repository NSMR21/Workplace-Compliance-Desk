"""Public API (F1, A4, D1, D7, L6).

Asynchronous by design: a run takes tens of seconds (several model calls), so POST returns a run
id immediately (202) and the caller polls GET /v1/advisories/{id} - or supplies a callback_url
(allow-listed hosts only, to avoid turning the service into an SSRF proxy). Polling is the default
because it needs no inbound connectivity to the client and survives client restarts; callbacks
are offered for server-to-server callers. A Redis Stream sits between submission and execution so
API latency is independent of agent latency and workers scale horizontally.

Nothing reaches the queue unless it passes the ingestion boundary: schema, type, range,
category, cross-field, PII, prompt-injection and toxicity checks. Rejects are quarantined with
field-level errors, and no run is created.
"""
from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import re
import time
import uuid
from contextlib import asynccontextmanager
from pathlib import Path

import httpx
import redis.asyncio as aioredis
from fastapi import FastAPI, Header, HTTPException, Request
from fastapi.responses import FileResponse, JSONResponse, PlainTextResponse
from fastapi.staticfiles import StaticFiles
from prometheus_client import CONTENT_TYPE_LATEST, Counter, Gauge, Histogram, generate_latest
from pydantic import ValidationError

from cdesk.config import get_settings
from cdesk.db import Database
from cdesk.guardrails import RULES_VERSION, injection_score, toxicity_score
from cdesk.logging import correlation_id_var, run_id_var, setup_logging
from cdesk.prompts import PromptRegistry
from cdesk.schemas import (CONTRACT_VERSION, AdvisoryRequest, Feedback, RunStatus, cross_field_errors,
                           pii_errors)
from cdesk.tracing import current_trace_id, inject_context, instrument_fastapi, setup_tracing, tracer
from app.ratelimit import RateLimiter

log = logging.getLogger("api")
S = get_settings()
STATIC = Path(__file__).parent / "static"

HTTP_LAT = Histogram("http_request_duration_seconds", "API latency", ["route", "method", "status"],
                     buckets=(.005, .01, .025, .05, .1, .25, .5, 1, 2.5, 5))
SUBMIT = Counter("submissions_total", "Advisory submissions", ["outcome"])
QUAR = Counter("quarantine_total", "Quarantined requests", ["reason"])
GUARD = Counter("guardrail_blocks_total", "Guardrail blocks at the boundary", ["guardrail", "rule"])
QUEUE_PENDING = Gauge("queue_pending_runs", "Runs delivered to a worker but not yet acknowledged")
QUEUE_LAG = Gauge("queue_lag_runs", "Runs waiting to be delivered to a worker")
FEEDBACK = Counter("feedback_total", "Feedback received", ["satisfactory", "reason"])
CLIENT_ID_RE = r"^[A-Za-z0-9_.-]{3,40}$"


class A:
    redis: aioredis.Redis
    db: Database
    http: httpx.AsyncClient
    prompts: PromptRegistry
    limiter: RateLimiter
    index_meta: dict = {}
    index_meta_ts: float = 0.0


@asynccontextmanager
async def lifespan(app: FastAPI):
    setup_logging("api", S.log_level)
    setup_tracing("api", S.otel_exporter_otlp_endpoint)
    A.redis = aioredis.from_url(S.redis_url, decode_responses=True)
    A.db = Database(S.database_url, max_size=20)
    await A.db.open(init_schema=True)
    A.http = httpx.AsyncClient(timeout=5)
    A.prompts = PromptRegistry(S.prompts_dir, S.prompt_versions)
    A.limiter = RateLimiter(A.redis, S.rate_limit_per_minute, S.rate_limit_burst, S.daily_run_budget_per_client)
    try:
        await A.redis.xgroup_create(S.stream_name, S.stream_group, id="0", mkstream=True)
    except aioredis.ResponseError:
        pass
    yield
    await A.http.aclose()
    await A.db.close()
    await A.redis.aclose()


app = FastAPI(title="Workplace Compliance Advisory Desk", version=CONTRACT_VERSION, lifespan=lifespan,
              description="Cited statutory advisories for HR compliance questions. Not a legal opinion.")
instrument_fastapi(app)
app.mount("/static", StaticFiles(directory=STATIC), name="static")


@app.middleware("http")
async def context_and_metrics(request: Request, call_next):
    cid = request.headers.get("x-correlation-id") or uuid.uuid4().hex
    correlation_id_var.set(cid)
    run_id_var.set("-")
    t0 = time.perf_counter()
    response = await call_next(request)
    route = request.scope.get("route")
    path = getattr(route, "path", "unmatched")
    if path not in ("/metrics", "/health"):
        HTTP_LAT.labels(path, request.method, str(response.status_code)).observe(time.perf_counter() - t0)
    response.headers["X-Correlation-ID"] = cid
    return response


# ------------------------------------------------------------------------------------ helpers --
async def _index_meta() -> dict:
    if time.time() - A.index_meta_ts > 30:
        try:
            r = await A.http.get(f"{S.retriever_url}/index/meta")
            A.index_meta = r.json()
            A.index_meta_ts = time.time()
        except Exception:
            pass
    return A.index_meta


def _admin_ok(token: str | None) -> bool:
    return bool(S.admin_token) and token == S.admin_token


async def _quarantine(client_id: str | None, reason: str, errors: list[dict], payload: str) -> JSONResponse:
    qid = "q_" + uuid.uuid4().hex[:16]
    await A.db.execute("INSERT INTO quarantine (quarantine_id, client_id, correlation_id, reason, errors, payload)"
                       " VALUES (%s,%s,%s,%s,%s,%s)", qid, client_id, correlation_id_var.get(), reason,
                       json.dumps(errors), payload[:20000])
    QUAR.labels(reason).inc()
    SUBMIT.labels("quarantined").inc()
    log.warning("request quarantined", extra={"quarantine_id": qid, "reason": reason, "errors": errors})
    return JSONResponse(status_code=422, content={
        "error": "request rejected at the ingestion boundary", "reason": reason, "run_started": False,
        "quarantine_id": qid, "contract_version": CONTRACT_VERSION, "errors": errors})


def _pyd_errors(e: ValidationError) -> list[dict]:
    out = []
    for err in e.errors():
        out.append({"loc": ".".join(str(x) for x in err["loc"]) or "body", "msg": err["msg"],
                    "type": err["type"], "input": str(err.get("input"))[:120] if err["type"] != "missing" else None})
    return out


def _canonical_hash(req: AdvisoryRequest, meta: dict, index_version: str, prompt_versions: dict) -> str:
    body = req.model_dump(mode="json", exclude={"client_ref", "callback_url"})
    body["question"] = " ".join(body["question"].lower().split())
    raw = json.dumps([body, meta, index_version, prompt_versions, RULES_VERSION], sort_keys=True)
    return hashlib.sha256(raw.encode()).hexdigest()


# ------------------------------------------------------------------------------------ routes ---
@app.get("/", include_in_schema=False)
async def index():
    return FileResponse(STATIC / "index.html")


@app.post("/v1/advisories", status_code=202)
async def submit(request: Request,
                 x_client_id: str | None = Header(None, description=f"Required, {CLIENT_ID_RE}. Missing or "
                                                  "invalid: the request is quarantined."),
                 x_admin_token: str | None = Header(None), x_prompt_overrides: str | None = Header(None),
                 x_retrieval_mode: str | None = Header(None), x_cache_bypass: str | None = Header(None)):
    is_admin = _admin_ok(x_admin_token)
    client_ok = bool(x_client_id) and re.fullmatch(CLIENT_ID_RE, x_client_id) is not None
    # requests without a usable client id share one bucket ('#' cannot occur in a valid id), so they
    # cannot flood the quarantine table
    bucket = x_client_id if client_ok else "#no-client-id"
    ok, retry, why = (True, 0.0, "") if is_admin else await A.limiter.check(bucket)
    if not ok:
        SUBMIT.labels(f"rate_limited_{why}").inc()
        return JSONResponse(status_code=429, headers={"Retry-After": str(int(retry) + 1)},
                            content={"error": "rate limit exceeded" if why == "rate" else "daily run budget exhausted",
                                     "retry_after_s": round(retry, 2), "run_started": False})
    raw = (await request.body()).decode("utf-8", "replace")
    # 0. header contract
    if not client_ok:
        return await _quarantine(None, "schema", [{
            "loc": "header.X-Client-Id", "type": "missing" if not x_client_id else "string_pattern_mismatch",
            "msg": f"X-Client-Id header is required and must match {CLIENT_ID_RE}",
            "input": x_client_id[:60] if x_client_id else None}], raw)
    # 1. schema / type / range / category
    try:
        data = json.loads(raw)
    except json.JSONDecodeError as e:
        return await _quarantine(x_client_id, "malformed_json", [{"loc": "body", "msg": str(e), "type": "json_invalid"}], raw)
    if not isinstance(data, dict):
        return await _quarantine(x_client_id, "schema", [{"loc": "body", "msg": "body must be a JSON object", "type": "type"}], raw)
    try:
        req = AdvisoryRequest.model_validate(data)
    except ValidationError as e:
        return await _quarantine(x_client_id, "schema", _pyd_errors(e), raw)
    # 2. cross-field
    errs = cross_field_errors(req)
    if errs:
        return await _quarantine(x_client_id, "cross_field", errs, raw)
    # 3. PII (synthetic data only)
    errs = pii_errors(req.question, "question") + (pii_errors(req.client_ref or "", "client_ref"))
    if errs:
        return await _quarantine(x_client_id, "pii", errs, "[redacted: contained PII]")
    # 4. guardrails on every free-text field that can reach a model
    free_text = {"question": req.question, "establishment.state": req.establishment.state or "",
                 "client_ref": req.client_ref or ""}
    g_errs = []
    for loc, text in free_text.items():
        inj = injection_score(text)
        if inj.blocked:
            for h in inj.hits:
                GUARD.labels("prompt_injection", h).inc()
            g_errs.append({"loc": loc, "msg": f"possible prompt injection (score {inj.score})",
                           "type": "prompt_injection", "rules": inj.hits})
        tox = toxicity_score(text)
        if tox.blocked:
            for h in tox.hits:
                GUARD.labels("toxicity", h).inc()
            g_errs.append({"loc": loc, "msg": f"abusive or threatening language (score {tox.score})",
                           "type": "toxicity", "rules": tox.hits})
    if g_errs:
        return await _quarantine(x_client_id, g_errs[0]["type"], g_errs, raw)

    # admin-only per-run overrides (used by the evaluation harness for prompt/retrieval A/B)
    meta: dict = {}
    if x_prompt_overrides or x_retrieval_mode:
        if not is_admin:
            raise HTTPException(403, "overrides require X-Admin-Token")
        if x_prompt_overrides:
            meta["prompt_overrides"] = dict(p.split("=") for p in x_prompt_overrides.split(",") if "=" in p)
        if x_retrieval_mode in ("hybrid", "dense", "bm25"):
            meta["retrieval_mode"] = x_retrieval_mode

    idx = await _index_meta()
    pv = A.prompts.active(meta.get("prompt_overrides"))
    rhash = _canonical_hash(req, meta, idx.get("index_version", ""), pv)
    run_id = "run_" + uuid.uuid4().hex[:20]
    stored = req.model_dump(mode="json") | ({"_meta": meta} if meta else {})

    with tracer.start_as_current_span("submit") as span:
        span.set_attribute("run_id", run_id)
        trace_id = current_trace_id()
        # whole-run cache (D7): identical question + facts + index version + prompt versions
        if S.run_cache_enabled and not (is_admin and x_cache_bypass == "1"):
            cached_run = await A.redis.get(f"runcache:{rhash}")
            if cached_run:
                row = await A.db.fetchone("SELECT result, cost_usd FROM runs WHERE run_id=%s AND status='completed'",
                                          cached_run)
                if row and row["result"]:
                    await A.db.execute(
                        "INSERT INTO runs (run_id, status, client_id, correlation_id, trace_id, request, request_hash,"
                        " result, route, cache_hit, prompt_versions, started_at, finished_at)"
                        " VALUES (%s,'completed',%s,%s,%s,%s,%s,%s,%s,TRUE,%s,now(),now())",
                        run_id, x_client_id, correlation_id_var.get(), trace_id, json.dumps(stored), rhash,
                        json.dumps(row["result"]), row["result"]["route"], json.dumps(pv))
                    await A.db.add_step(run_id, "api", "cache", "run_cache_hit", output={"source_run": cached_run})
                    SUBMIT.labels("cache_hit").inc()
                    return JSONResponse(status_code=202, content={
                        "run_id": run_id, "status": "completed", "cache_hit": True,
                        "poll_url": f"/v1/advisories/{run_id}", "trace_url": f"/v1/advisories/{run_id}/trace"})

        await A.db.execute(
            "INSERT INTO runs (run_id, status, client_id, correlation_id, trace_id, request, request_hash)"
            " VALUES (%s,'queued',%s,%s,%s,%s,%s)",
            run_id, x_client_id, correlation_id_var.get(), trace_id, json.dumps(stored), rhash)
        await A.redis.xadd(S.stream_name, {"run_id": run_id, "correlation_id": correlation_id_var.get(),
                                           "trace": json.dumps(inject_context())}, maxlen=50_000, approximate=True)
    await A.limiter.charge(x_client_id)
    SUBMIT.labels("accepted").inc()
    log.info("run queued", extra={"run_id": run_id, "client_id": x_client_id})
    return {"run_id": run_id, "status": "queued", "cache_hit": False, "poll_url": f"/v1/advisories/{run_id}",
            "trace_url": f"/v1/advisories/{run_id}/trace"}


def _iso(v) -> str:
    return v.isoformat() if v else ""


@app.get("/v1/advisories/{run_id}", response_model=RunStatus)
async def get_run(run_id: str):
    row = await A.db.fetchone("SELECT * FROM runs WHERE run_id=%s", run_id)
    if not row:
        raise HTTPException(404, "run not found")
    return RunStatus(run_id=run_id, status=row["status"], created_at=_iso(row["created_at"]),
                     updated_at=_iso(row["finished_at"] or row["started_at"] or row["created_at"]),
                     correlation_id=row["correlation_id"], trace_id=row["trace_id"], cache_hit=row["cache_hit"],
                     result=row["result"], error=row["error"])


@app.get("/v1/advisories/{run_id}/trace")
async def get_trace(run_id: str):
    """D5: reconstruct a run end to end from its id."""
    row = await A.db.fetchone("SELECT * FROM runs WHERE run_id=%s", run_id)
    if not row:
        raise HTTPException(404, "run not found")
    steps = await A.db.fetchall(
        "SELECT id, agent, step_type, name, status, input, output, latency_ms, prompt_name, prompt_version, model,"
        " prompt_tokens, completion_tokens, cost_usd, created_at FROM run_steps WHERE run_id=%s ORDER BY id", run_id)
    for s in steps:
        s["cost_usd"] = float(s["cost_usd"])
        s["created_at"] = _iso(s["created_at"])
    e2e = (row["finished_at"] - row["created_at"]).total_seconds() if row["finished_at"] else None
    by_agent: dict = {}
    for s in steps:
        a = by_agent.setdefault(s["agent"], {"steps": 0, "llm_calls": 0, "tool_calls": 0, "latency_ms": 0.0,
                                             "prompt_tokens": 0, "completion_tokens": 0, "cost_usd": 0.0})
        a["steps"] += 1
        a["llm_calls"] += s["step_type"] == "llm"
        a["tool_calls"] += s["step_type"] == "tool"
        if s["step_type"] not in ("node", "handoff"):  # these wrap other steps' time; don't count twice
            a["latency_ms"] += s["latency_ms"] or 0
        a["prompt_tokens"] += s["prompt_tokens"]
        a["completion_tokens"] += s["completion_tokens"]
        a["cost_usd"] += s["cost_usd"]
    verification = [s for s in steps if s["agent"] == "verifier" and s["step_type"] == "verdict"]
    return {
        "run_id": run_id, "status": row["status"], "client_id": row["client_id"],
        "correlation_id": row["correlation_id"], "trace_id": row["trace_id"],
        "jaeger_url": f"{S.jaeger_ui_url}/trace/{row['trace_id']}"
        if row["trace_id"] else None,
        "request": row["request"], "cache_hit": row["cache_hit"], "route": row["route"],
        "prompt_versions": row["prompt_versions"],
        "timing": {"created_at": _iso(row["created_at"]), "started_at": _iso(row["started_at"]),
                   "finished_at": _iso(row["finished_at"]), "end_to_end_s": e2e,
                   "queue_wait_s": (row["started_at"] - row["created_at"]).total_seconds() if row["started_at"] else None},
        "totals": {"steps": len(steps), "llm_calls": sum(a["llm_calls"] for a in by_agent.values()),
                   "tool_calls": sum(a["tool_calls"] for a in by_agent.values()), "retries": row["retries"],
                   "prompt_tokens": row["prompt_tokens"], "completion_tokens": row["completion_tokens"],
                   "cost_usd": float(row["cost_usd"])},
        "by_agent": by_agent,
        "verification_outcomes": [{"status": v["status"], "detail": v["output"]} for v in verification],
        "result": row["result"], "steps": steps,
    }


@app.post("/v1/advisories/{run_id}/feedback", status_code=201)
async def feedback(run_id: str, request: Request, x_client_id: str = Header("anonymous", pattern=CLIENT_ID_RE)):
    try:
        fb = Feedback.model_validate(await request.json())
    except (ValidationError, json.JSONDecodeError) as e:
        errors = _pyd_errors(e) if isinstance(e, ValidationError) else [{"loc": "body", "msg": str(e)}]
        raise HTTPException(422, detail=errors)
    if not await A.db.fetchone("SELECT 1 AS x FROM runs WHERE run_id=%s", run_id):
        raise HTTPException(404, "run not found")
    await A.db.execute("INSERT INTO feedback (run_id, client_id, satisfactory, reason_code, comment) VALUES (%s,%s,%s,%s,%s)",
                       run_id, x_client_id, fb.satisfactory, fb.reason_code, fb.comment)
    FEEDBACK.labels(str(fb.satisfactory).lower(), fb.reason_code).inc()
    return {"stored": True}


@app.get("/v1/feedback/summary")
async def feedback_summary():
    total = await A.db.fetchone("SELECT count(*) AS n, avg(CASE WHEN satisfactory THEN 1 ELSE 0 END) AS satisfaction"
                                " FROM feedback")
    by_reason = await A.db.fetchall("SELECT reason_code, satisfactory, count(*) AS n FROM feedback"
                                    " GROUP BY 1,2 ORDER BY n DESC")
    by_route = await A.db.fetchall("SELECT r.route, count(*) AS n, avg(CASE WHEN f.satisfactory THEN 1 ELSE 0 END) AS satisfaction"
                                   " FROM feedback f JOIN runs r USING (run_id) GROUP BY 1")
    by_day = await A.db.fetchall("SELECT date_trunc('day', created_at)::date AS day, count(*) AS n,"
                                 " avg(CASE WHEN satisfactory THEN 1 ELSE 0 END) AS satisfaction FROM feedback GROUP BY 1 ORDER BY 1")
    return {"total": total["n"], "satisfaction_rate": float(total["satisfaction"] or 0),
            "by_reason": by_reason, "by_route": [r | {"satisfaction": float(r["satisfaction"] or 0)} for r in by_route],
            "by_day": [r | {"day": str(r["day"]), "satisfaction": float(r["satisfaction"] or 0)} for r in by_day]}


@app.get("/v1/quality/live")
async def quality_live():
    rows = await A.db.fetchall(
        "SELECT date_trunc('hour', created_at) AS hour, count(*) AS n, avg(groundedness) AS groundedness,"
        " avg(context_relevance) AS context_relevance, avg(faithfulness) AS faithfulness,"
        " avg(CASE WHEN hallucination THEN 1 ELSE 0 END) AS hallucination_rate FROM live_scores GROUP BY 1 ORDER BY 1")
    return {"sample_rate": S.live_eval_sample_rate,
            "series": [{k: (str(v) if k == "hour" else (float(v) if v is not None and k != "n" else v))
                        for k, v in r.items()} for r in rows]}


@app.get("/v1/reports/cost")
async def cost_report(since_hours: int = 24 * 30):
    runs = await A.db.fetchone(
        "SELECT count(*) AS n, avg(cost_usd) AS avg_cost, avg(prompt_tokens) AS avg_pt, avg(completion_tokens) AS avg_ct,"
        " sum(cost_usd) AS total FROM runs WHERE status='completed' AND NOT cache_hit"
        " AND created_at > now() - make_interval(hours => %s)", since_hours)
    by_prompt = await A.db.fetchall(
        "SELECT s.agent, s.prompt_name, s.prompt_version, count(*) AS calls, sum(s.prompt_tokens) AS prompt_tokens,"
        " sum(s.completion_tokens) AS completion_tokens, sum(s.cost_usd) AS cost_usd FROM run_steps s"
        " JOIN runs r USING (run_id) WHERE s.step_type='llm' AND r.created_at > now() - make_interval(hours => %s)"
        " GROUP BY 1,2,3 ORDER BY cost_usd DESC, prompt_tokens DESC", since_hours)
    cached = await A.db.fetchone("SELECT count(*) AS n FROM runs WHERE cache_hit AND created_at > now() - make_interval(hours => %s)",
                                 since_hours)
    n = runs["n"] or 0
    avg_cost = float(runs["avg_cost"] or 0)
    total_cost = sum(float(r["cost_usd"]) for r in by_prompt) or 1e-12
    drivers = [r | {"cost_usd": float(r["cost_usd"]), "share_of_cost": float(r["cost_usd"]) / total_cost}
               for r in by_prompt]
    return {"window_hours": since_hours, "runs_executed": n, "runs_served_from_cache": cached["n"],
            "avg_cost_per_run_usd": avg_cost, "cost_per_100_runs_usd": round(avg_cost * 100, 6),
            "avg_prompt_tokens_per_run": float(runs["avg_pt"] or 0),
            "avg_completion_tokens_per_run": float(runs["avg_ct"] or 0),
            "largest_cost_driver": drivers[0] if drivers else None, "by_prompt": drivers}


@app.get("/v1/quarantine")
async def quarantine_list(limit: int = 20, x_admin_token: str | None = Header(None)):
    if not _admin_ok(x_admin_token):
        raise HTTPException(403, "admin token required")
    rows = await A.db.fetchall("SELECT quarantine_id, received_at, client_id, correlation_id, reason, errors"
                               " FROM quarantine ORDER BY received_at DESC LIMIT %s", min(limit, 200))
    return {"items": [r | {"received_at": _iso(r["received_at"])} for r in rows]}


@app.get("/v1/stats")
async def stats():
    """Counts used in demonstrations (e.g. 'no run started' after a quarantine)."""
    r = await A.db.fetchone("SELECT (SELECT count(*) FROM runs) AS runs, (SELECT count(*) FROM quarantine) AS quarantined,"
                            " (SELECT count(*) FROM runs WHERE status IN ('queued','running')) AS in_progress")
    return r | {"stream_length": await A.redis.xlen(S.stream_name)}


@app.get("/v1/contract")
async def contract():
    return {"contract_version": CONTRACT_VERSION, "request_schema": AdvisoryRequest.model_json_schema(),
            "result_schema": RunStatus.model_json_schema(), "feedback_schema": Feedback.model_json_schema()}


@app.get("/v1/prompts")
async def prompts():
    return {"active": A.prompts.active(), "available": A.prompts.versions()}


@app.get("/health")
async def health():
    checks = {}
    try:
        checks["redis"] = await A.redis.ping()
    except Exception:
        checks["redis"] = False
    checks["postgres"] = await A.db.ping()

    async def probe(url):
        try:
            r = await A.http.get(f"{url}/health", timeout=2)
            return r.status_code == 200
        except Exception:
            return False

    checks["retriever"], checks["llm_gateway"], checks["verifier"] = await asyncio.gather(
        probe(S.retriever_url), probe(S.llm_gateway_url), probe(S.verifier_url))
    core = checks["redis"] and checks["postgres"]
    status = "ok" if all(checks.values()) else ("degraded" if core else "down")
    return JSONResponse(status_code=200 if core else 503, content={"status": status, "checks": checks})


@app.get("/metrics")
async def metrics():
    try:
        for g in await A.redis.xinfo_groups(S.stream_name):
            if g["name"] == S.stream_group:
                QUEUE_PENDING.set(g.get("pending", 0))
                QUEUE_LAG.set(g.get("lag") or 0)
    except Exception:
        pass
    return PlainTextResponse(generate_latest(), media_type=CONTENT_TYPE_LATEST)
