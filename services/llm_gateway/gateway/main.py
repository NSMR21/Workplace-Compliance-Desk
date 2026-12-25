"""LLM gateway: the one interface the agents use to reach a model (section 12: "place the model
behind an interface you control so the provider can be changed by configuration").

Responsibilities
  * provider abstraction - any OpenAI-compatible chat-completions endpoint (hosted free tier,
    local Ollama, or the load-test stub), primary + optional fallback, chosen by environment;
  * per-call timeout, bounded retry with exponential backoff + full jitter (A5);
  * a circuit breaker per provider, state shared in Redis across gateway replicas (A5);
  * fallback path: primary -> fallback provider -> HTTP 503 {"degraded": true}; the worker turns
    that 503 into a retrieval-only, escalated result - never a confident answer;
  * token + cost accounting at call time, per prompt (L5) - returned to the caller so it is
    attributed to the run step, and exported as Prometheus counters;
  * response cache for deterministic (temperature 0) calls (D7);
  * fault injection for demonstrations (POST /admin/fault).
"""
from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import time
from contextlib import asynccontextmanager
from dataclasses import dataclass

import httpx
import redis.asyncio as aioredis
from fastapi import FastAPI, Header, HTTPException, Request
from fastapi.responses import JSONResponse, PlainTextResponse
from prometheus_client import CONTENT_TYPE_LATEST, Counter, Gauge, Histogram, generate_latest
from pydantic import BaseModel, Field
from pydantic_settings import BaseSettings, SettingsConfigDict

from cdesk.logging import correlation_id_var, run_id_var, setup_logging
from cdesk.resilience import CircuitBreaker, CircuitOpenError, RetryableError, retry_async
from cdesk.tracing import instrument_fastapi, setup_tracing, tracer

log = logging.getLogger("llm_gateway")


class GatewaySettings(BaseSettings):
    model_config = SettingsConfigDict(extra="ignore")
    redis_url: str
    llm_base_url: str            # OpenAI-compatible base, e.g. <provider>/v1
    llm_api_key: str = ""
    llm_model: str
    llm_price_input_per_m: float = 0.0   # USD per 1M prompt tokens (list price, for cost reporting)
    llm_price_output_per_m: float = 0.0
    llm_json_mode: bool = True
    llm_fallback_base_url: str = ""
    llm_fallback_api_key: str = ""
    llm_fallback_model: str = ""
    llm_fallback_price_input_per_m: float = 0.0
    llm_fallback_price_output_per_m: float = 0.0
    llm_call_timeout_s: float = 45.0
    llm_max_concurrency: int = 8
    retry_max_attempts: int = 3
    retry_base_delay_s: float = 0.5
    breaker_failure_threshold: int = 5
    breaker_window_s: int = 30
    breaker_cooldown_s: int = 30
    llm_cache_enabled: bool = True
    llm_cache_ttl_s: int = 86_400
    admin_token: str = ""
    otel_exporter_otlp_endpoint: str = ""
    log_level: str = "INFO"


S = GatewaySettings()

REQS = Counter("llm_requests_total", "LLM requests", ["provider", "prompt", "outcome"])
LAT = Histogram("llm_latency_seconds", "LLM call latency (provider round trip incl. retries)",
                ["provider", "prompt"], buckets=(.1, .25, .5, 1, 2, 4, 8, 15, 30, 60))
TOKENS = Counter("llm_tokens_total", "Tokens", ["provider", "prompt", "kind"])
COST = Counter("llm_cost_usd_total", "Cost in USD at list price at time of call", ["provider", "prompt"])
CACHE = Counter("llm_cache_total", "LLM response cache", ["result"])
INFLIGHT = Gauge("llm_inflight", "In-flight provider calls")
FALLBACKS = Counter("llm_fallback_total", "Requests served by the fallback path", ["path"])


@dataclass
class Provider:
    name: str
    base_url: str
    api_key: str
    model: str
    price_in: float
    price_out: float
    breaker: CircuitBreaker | None = None


class G:
    redis: aioredis.Redis
    http: httpx.AsyncClient
    providers: list[Provider] = []
    sem: asyncio.Semaphore


@asynccontextmanager
async def lifespan(app: FastAPI):
    setup_logging("llm-gateway", S.log_level)
    setup_tracing("llm-gateway", S.otel_exporter_otlp_endpoint)
    G.redis = aioredis.from_url(S.redis_url, decode_responses=True)
    G.http = httpx.AsyncClient(timeout=httpx.Timeout(S.llm_call_timeout_s, connect=5.0))
    G.sem = asyncio.Semaphore(S.llm_max_concurrency)
    G.providers = [Provider("primary", S.llm_base_url, S.llm_api_key, S.llm_model,
                            S.llm_price_input_per_m, S.llm_price_output_per_m)]
    if S.llm_fallback_base_url and S.llm_fallback_model:
        G.providers.append(Provider("fallback", S.llm_fallback_base_url, S.llm_fallback_api_key,
                                    S.llm_fallback_model, S.llm_fallback_price_input_per_m,
                                    S.llm_fallback_price_output_per_m))
    for p in G.providers:
        p.breaker = CircuitBreaker(G.redis, f"llm-{p.name}", S.breaker_failure_threshold,
                                   S.breaker_window_s, S.breaker_cooldown_s)
    yield
    await G.http.aclose()
    await G.redis.aclose()


app = FastAPI(title="Compliance Desk LLM Gateway", version="1.0.0", lifespan=lifespan)
instrument_fastapi(app)


@app.middleware("http")
async def ctx(request: Request, call_next):
    correlation_id_var.set(request.headers.get("x-correlation-id", "-"))
    run_id_var.set(request.headers.get("x-run-id", "-"))
    return await call_next(request)


class ChatRequest(BaseModel):
    messages: list[dict] = Field(..., min_length=1)
    prompt_name: str
    prompt_version: str
    temperature: float = Field(0.0, ge=0, le=2)
    max_tokens: int = Field(1200, ge=16, le=8000)
    json_mode: bool = True


async def _fault(provider: str) -> str:
    return (await G.redis.get(f"fault:{provider}")) or "none"


async def _call_provider(p: Provider, req: ChatRequest) -> dict:
    fault = await _fault(p.name)
    if fault == "error":
        raise RetryableError("injected fault: provider error")
    if fault == "timeout":
        await asyncio.sleep(S.llm_call_timeout_s + 1)
    if fault == "slow":
        await asyncio.sleep(5)
    body = {"model": p.model, "messages": req.messages, "temperature": req.temperature,
            "max_tokens": req.max_tokens}
    if req.json_mode and S.llm_json_mode:
        body["response_format"] = {"type": "json_object"}
    headers = {"Authorization": f"Bearer {p.api_key}"} if p.api_key else {}
    headers["X-Prompt-Name"] = req.prompt_name  # lets the stub return a prompt-appropriate payload
    try:
        r = await G.http.post(p.base_url.rstrip("/") + "/chat/completions", json=body, headers=headers)
    except (httpx.TimeoutException, httpx.TransportError) as e:
        raise RetryableError(f"transport: {e!r}") from e
    if r.status_code == 429 or r.status_code >= 500:
        raise RetryableError(f"provider HTTP {r.status_code}: {r.text[:200]}")
    if r.status_code >= 400:
        raise HTTPException(502, detail={"error": "provider_rejected", "status": r.status_code,
                                         "body": r.text[:500]})
    data = r.json()
    content = data["choices"][0]["message"].get("content") or ""
    usage = data.get("usage") or {}
    pt = int(usage.get("prompt_tokens") or sum(len(m.get("content", "")) for m in req.messages) // 4)
    ct = int(usage.get("completion_tokens") or len(content) // 4)
    return {"content": content, "prompt_tokens": pt, "completion_tokens": ct}


def _cache_key(p: Provider, req: ChatRequest) -> str:
    raw = json.dumps([p.model, req.messages, req.temperature, req.max_tokens, req.json_mode], sort_keys=True)
    return "llm:" + hashlib.sha256(raw.encode()).hexdigest()[:40]


@app.post("/v1/chat")
async def chat(req: ChatRequest):
    errors = []
    for i, p in enumerate(G.providers):
        with tracer.start_as_current_span(f"llm.{p.name}") as span:
            span.set_attribute("llm.prompt", f"{req.prompt_name}.{req.prompt_version}")
            cacheable = S.llm_cache_enabled and req.temperature == 0
            if cacheable:
                hit = await G.redis.get(_cache_key(p, req))
                if hit:
                    CACHE.labels("hit").inc()
                    out = json.loads(hit)
                    return out | {"cache_hit": True, "cost_usd": 0.0, "latency_ms": 0.0, "attempts": 0}
                CACHE.labels("miss").inc()
            try:
                await p.breaker.before_call()
            except CircuitOpenError:
                REQS.labels(p.name, req.prompt_name, "circuit_open").inc()
                errors.append({"provider": p.name, "error": "circuit_open"})
                continue
            attempts = 0
            t0 = time.perf_counter()

            async def once():
                nonlocal attempts
                attempts += 1
                async with G.sem:
                    INFLIGHT.inc()
                    try:
                        return await _call_provider(p, req)
                    finally:
                        INFLIGHT.dec()

            try:
                res = await retry_async(once, component="llm", operation=p.name,
                                        attempts=S.retry_max_attempts, base_delay=S.retry_base_delay_s,
                                        timeout=S.llm_call_timeout_s)
            except HTTPException:
                await p.breaker.on_failure()
                REQS.labels(p.name, req.prompt_name, "rejected").inc()
                raise
            except Exception as e:
                await p.breaker.on_failure()
                REQS.labels(p.name, req.prompt_name, "failed").inc()
                errors.append({"provider": p.name, "error": repr(e)[:300], "attempts": attempts})
                log.warning("provider failed", extra={"provider": p.name, "error": repr(e)[:300]})
                continue
            await p.breaker.on_success()
            dt = time.perf_counter() - t0
            cost = res["prompt_tokens"] / 1e6 * p.price_in + res["completion_tokens"] / 1e6 * p.price_out
            LAT.labels(p.name, req.prompt_name).observe(dt)
            TOKENS.labels(p.name, req.prompt_name, "prompt").inc(res["prompt_tokens"])
            TOKENS.labels(p.name, req.prompt_name, "completion").inc(res["completion_tokens"])
            COST.labels(p.name, req.prompt_name).inc(cost)
            REQS.labels(p.name, req.prompt_name, "ok").inc()
            if i > 0:
                FALLBACKS.labels("fallback_provider").inc()
            out = {"content": res["content"], "prompt_tokens": res["prompt_tokens"],
                   "completion_tokens": res["completion_tokens"], "model": p.model, "provider": p.name,
                   "price_in_per_m": p.price_in, "price_out_per_m": p.price_out}
            if cacheable:
                await G.redis.set(_cache_key(p, req), json.dumps(out), ex=S.llm_cache_ttl_s)
            return out | {"cache_hit": False, "cost_usd": round(cost, 8), "latency_ms": round(dt * 1000, 1),
                          "attempts": attempts, "fallback_used": i > 0}
    FALLBACKS.labels("degraded").inc()
    return JSONResponse(status_code=503, content={"error": "llm_unavailable", "degraded": True, "providers": errors})


# ------------------------------------------------------------------------- admin ---------------
def _admin(tok: str):
    if not S.admin_token or tok != S.admin_token:
        raise HTTPException(403, "admin token required")


class Fault(BaseModel):
    provider: str = Field("primary", pattern="^(primary|fallback)$")
    mode: str = Field(..., pattern="^(none|error|timeout|slow)$")
    ttl_s: int = Field(600, ge=5, le=3600)


@app.post("/admin/fault")
async def set_fault(f: Fault, x_admin_token: str = Header("")):
    _admin(x_admin_token)
    if f.mode == "none":
        await G.redis.delete(f"fault:{f.provider}")
    else:
        await G.redis.set(f"fault:{f.provider}", f.mode, ex=f.ttl_s)
    log.warning("fault injection set", extra={"provider": f.provider, "mode": f.mode})
    return {"provider": f.provider, "mode": f.mode}


@app.get("/admin/breakers")
async def breakers(x_admin_token: str = Header("")):
    _admin(x_admin_token)
    return {"breakers": [await p.breaker.snapshot() for p in G.providers],
            "faults": {p.name: await _fault(p.name) for p in G.providers}}


@app.post("/admin/breakers/reset")
async def reset_breakers(x_admin_token: str = Header("")):
    _admin(x_admin_token)
    for p in G.providers:
        await p.breaker.reset()
    return {"reset": True}


@app.get("/health")
async def health():
    try:
        await G.redis.ping()
        states = {p.name: await p.breaker.state() for p in G.providers}
        return {"status": "ok", "providers": [p.name for p in G.providers], "breakers": states}
    except Exception as e:
        return JSONResponse(status_code=503, content={"status": "down", "error": repr(e)})


@app.get("/metrics")
async def metrics():
    for p in G.providers:
        await p.breaker.state()  # refresh gauge
    return PlainTextResponse(generate_latest(), media_type=CONTENT_TYPE_LATEST)
