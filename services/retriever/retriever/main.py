"""Retriever service: corpus search, clause lookup, related-provision lookup, legal status.

Deployment boundary rationale: this is the only service that loads the embedding model and the
vector index (~0.5-1 GB resident, CPU-bound). Isolating it lets agent workers stay small and
scale horizontally, and an index rebuild/re-embed can be released without touching the agents.
"""
from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import time
from contextlib import asynccontextmanager
from pathlib import Path

import redis.asyncio as aioredis
import yaml
from fastapi import FastAPI, Header, HTTPException, Request
from fastapi.responses import PlainTextResponse
from prometheus_client import CONTENT_TYPE_LATEST, Counter, Gauge, Histogram, generate_latest
from pydantic import BaseModel, Field

from cdesk.logging import correlation_id_var, run_id_var, setup_logging
from cdesk.tracing import instrument_fastapi, setup_tracing, tracer
from retriever.ingest import open_store
from retriever.settings import get_settings
from retriever.store import HybridStatuteRetriever, StatuteIndex, load_chunks

log = logging.getLogger("retriever")
S = get_settings()

SEARCH_LAT = Histogram("retriever_search_seconds", "Search latency", ["mode", "cache"],
                       buckets=(.01, .025, .05, .1, .25, .5, 1, 2.5, 5))
CACHE = Counter("retriever_cache_total", "Cache lookups", ["cache", "result"])
REQS = Counter("retriever_requests_total", "Requests", ["endpoint", "outcome"])
IDX_CHUNKS = Gauge("index_chunks_total", "Chunks in the index", ["status"])
IDX_BUILT = Gauge("index_built_timestamp_seconds", "When the index was last built (unix time)")
IDX_AGE = Gauge("index_age_seconds", "Seconds since the index was built")
IDX_TPUT = Gauge("ingest_throughput_chunks_per_second", "Embedding throughput of the last build")
IDX_DOC = Gauge("index_document_info", "Indexed document versions", ["doc_id", "sha256", "status", "chunks"])


class State:
    store = None
    emb = None
    index: StatuteIndex | None = None
    meta: dict = {}
    manifest: dict = {}
    redis = None


st = State()


def _load() -> None:
    st.manifest = yaml.safe_load((Path(S.corpus_dir) / "manifest.yaml").read_text(encoding="utf-8"))
    meta_p = Path(S.index_dir) / "index_meta.json"
    st.meta = json.loads(meta_p.read_text()) if meta_p.exists() else {}
    st.store, st.emb = open_store(S)
    st.index = StatuteIndex(load_chunks(S.index_dir))
    IDX_CHUNKS.clear()
    counts: dict[str, int] = {}
    for c in st.index.by_id.values():
        counts[c["status"]] = counts.get(c["status"], 0) + 1
    for k, v in counts.items():
        IDX_CHUNKS.labels(k).set(v)
    if st.meta:
        IDX_BUILT.set(st.meta["built_at_epoch"])
        IDX_TPUT.set(st.meta.get("throughput_chunks_per_s") or 0)
        IDX_DOC.clear()
        for d in st.meta["documents"]:
            IDX_DOC.labels(d["doc_id"], d["sha256"][:12], d["status"], str(d["chunks"])).set(1)
    log.info("index loaded", extra={"chunks": len(st.index.by_id), "index_version": st.meta.get("index_version")})


@asynccontextmanager
async def lifespan(app: FastAPI):
    setup_logging("retriever", S.log_level)
    setup_tracing("retriever", S.otel_exporter_otlp_endpoint)
    if S.redis_url:
        st.redis = aioredis.from_url(S.redis_url, decode_responses=True)
    await asyncio.to_thread(_load)
    st.emb.embed_query("warm up")  # load model weights before taking traffic
    yield
    if st.redis:
        await st.redis.aclose()


app = FastAPI(title="Compliance Desk Retriever", version="1.0.0", lifespan=lifespan)
instrument_fastapi(app)


@app.middleware("http")
async def ctx(request: Request, call_next):
    correlation_id_var.set(request.headers.get("x-correlation-id", "-"))
    run_id_var.set(request.headers.get("x-run-id", "-"))
    return await call_next(request)


def _key(*parts) -> str:
    return hashlib.sha256("\x1f".join(map(str, parts)).encode()).hexdigest()[:32]


async def embed_cached(text: str) -> list[float]:
    """Query-embedding cache: identical queries (common - agents re-ask) skip the model."""
    k = "emb:" + _key(S.embedding_model, text)
    if st.redis and S.cache_enabled:
        hit = await st.redis.get(k)
        if hit:
            CACHE.labels("embedding", "hit").inc()
            return json.loads(hit)
        CACHE.labels("embedding", "miss").inc()
    vec = await asyncio.to_thread(st.emb.embed_query, text)
    if st.redis and S.cache_enabled:
        await st.redis.set(k, json.dumps(vec), ex=S.cache_ttl_s * 24)
    return vec


class SearchRequest(BaseModel):
    query: str = Field(..., min_length=2, max_length=1000)
    k: int = Field(6, ge=1, le=20)
    include_repealed: bool = False
    doc_ids: list[str] | None = None
    mode: str | None = Field(None, pattern="^(hybrid|dense|bm25)$")


def _passage(d) -> dict:
    m = d.metadata
    return {k: m.get(k) for k in ("clause_id", "doc_id", "statute", "status", "label", "section", "subsection",
                                  "unit_type", "parent_id", "chapter", "chapter_title", "section_title",
                                  "in_force_from", "repealed_on", "rrf_score", "dense_rank", "bm25_rank")} | {
        "text": d.page_content}


@app.post("/search")
async def search(req: SearchRequest):
    mode = req.mode or S.retrieval_mode
    ck = "ret:" + _key(st.meta.get("index_version"), mode, req.query.lower().strip(), req.k,
                       req.include_repealed, sorted(req.doc_ids or []))
    t0 = time.perf_counter()
    if st.redis and S.cache_enabled:
        hit = await st.redis.get(ck)
        if hit:
            CACHE.labels("retrieval", "hit").inc()
            SEARCH_LAT.labels(mode, "hit").observe(time.perf_counter() - t0)
            REQS.labels("search", "ok").inc()
            return json.loads(hit) | {"cache_hit": True}
        CACHE.labels("retrieval", "miss").inc()
    with tracer.start_as_current_span("hybrid_search") as span:
        span.set_attribute("query", req.query[:200])
        span.set_attribute("mode", mode)
        vec = await embed_cached(req.query) if mode != "bm25" else None
        r = HybridStatuteRetriever(vectorstore=st.store, index=st.index, embed_query=lambda _q: vec,
                                   mode=mode, k=req.k, pool=S.candidate_pool, rrf_k=S.rrf_k,
                                   include_repealed=req.include_repealed, doc_ids=req.doc_ids)
        docs = await asyncio.to_thread(r.invoke, req.query)
    out = {"query": req.query, "mode": mode, "index_version": st.meta.get("index_version"),
           "passages": [_passage(d) for d in docs]}
    if st.redis and S.cache_enabled:
        await st.redis.set(ck, json.dumps(out), ex=S.cache_ttl_s)
    SEARCH_LAT.labels(mode, "miss").observe(time.perf_counter() - t0)
    REQS.labels("search", "ok").inc()
    return out | {"cache_hit": False}


def _public(c: dict) -> dict:
    keep = ("clause_id", "doc_id", "statute", "status", "label", "section", "subsection", "unit_type",
            "parent_id", "chapter", "chapter_title", "section_title", "in_force_from", "repealed_on", "cross_refs")
    return {k: c.get(k) for k in keep} | {"text": c["body"]}


@app.get("/clause/{clause_id:path}")
async def clause(clause_id: str):
    c = st.index.by_id.get(clause_id)
    if not c:
        REQS.labels("clause", "not_found").inc()
        # help the caller: list the units of that section if the section exists
        key = st.index.parse_ref(clause_id)
        units = [u["clause_id"] for u in st.index.section_units(*key)] if key else []
        raise HTTPException(404, detail={"error": "clause not found", "clause_id": clause_id,
                                         "units_in_section": units})
    REQS.labels("clause", "ok").inc()
    return _public(c)


class ClauseBatch(BaseModel):
    clause_ids: list[str] = Field(..., max_length=50)


@app.post("/clauses")
async def clauses(req: ClauseBatch):
    found = {cid: _public(st.index.by_id[cid]) for cid in req.clause_ids if cid in st.index.by_id}
    return {"found": found, "missing": [c for c in req.clause_ids if c not in found]}


@app.get("/related/{ref:path}")
async def related(ref: str):
    out = st.index.related(ref)
    if "error" in out:
        raise HTTPException(400, detail=out)
    out["modifying_units"] = [_public(c) for c in out["modifying_units"]]
    out["referring_provisions"] = [_public(c) for c in out["referring_provisions"]]
    REQS.labels("related", "ok").inc()
    return out


@app.get("/status/{ref:path}")
async def status(ref: str):
    doc_id = ref.split(":")[0]
    doc = next((d for d in st.manifest["documents"] if d["doc_id"] == doc_id), None)
    if not doc:
        raise HTTPException(404, detail={"error": "unknown statute", "known": [d["doc_id"] for d in st.manifest["documents"]]})
    sec = None
    key = st.index.parse_ref(ref)
    if key:
        sec = key[1]
    out = {"doc_id": doc_id, "statute": doc["title"], "status": doc["status"],
           "in_force_from": doc.get("in_force_from"), "repealed_on": doc.get("repealed_on"),
           "repealed_by": doc.get("repealed_by"),
           "labour_codes_in_force_from": st.manifest["commencement"]["labour_codes_in_force_from"]}
    if doc["status"] == "repealed" and sec:
        out["successor"] = (doc.get("successor") or {}).get(sec)
    return out


@app.get("/statutes")
async def statutes():
    return {"commencement": st.manifest["commencement"],
            "documents": [{k: d.get(k) for k in ("doc_id", "title", "status", "in_force_from", "repealed_on",
                                                  "repealed_by", "domains")} for d in st.manifest["documents"]]}


@app.get("/index/meta")
async def index_meta():
    return st.meta


@app.post("/admin/reload")
async def reload(x_admin_token: str = Header("")):
    if not S.admin_token or x_admin_token != S.admin_token:
        raise HTTPException(403, "admin token required")
    await asyncio.to_thread(_load)
    return {"reloaded": True, "index_version": st.meta.get("index_version")}


@app.get("/health")
async def health():
    ok = st.index is not None and len(st.index.by_id) > 0
    return {"status": "ok" if ok else "degraded", "chunks": len(st.index.by_id) if st.index else 0,
            "index_version": st.meta.get("index_version")}


@app.get("/metrics")
async def metrics():
    if st.meta:
        IDX_AGE.set(time.time() - st.meta["built_at_epoch"])
    return PlainTextResponse(generate_latest(), media_type=CONTENT_TYPE_LATEST)
