"""Verifier agent (A3): an independent service that checks a draft advisory before it can be returned.

It does not trust the drafting agent's copy of anything. It re-fetches every cited clause from the
retriever (the index is the source of truth), runs deterministic checks, looks up every proviso and
Explanation of every cited section with its own tools, and asks a model - with a different prompt
and no access to the drafter's reasoning - whether each assertion is entailed by its citations and
whether an overlooked modifier changes the conclusion.

Verdicts
  pass      every check passed; the answer may be returned.
  revise    a fixable defect; ``instructions`` tell the research agent what to read/redo
            (a different strategy than its first pass: targeted clause reads, successor
            provisions, modifier review).
  escalate  the draft cannot be made safe (e.g. provisions conflict).
  unavailable the verifier could not complete (model down) - the orchestrator must escalate:
            an unverified answer is never returned.

Separate service because: different failure domain (a verifier crash cannot corrupt a research run
- the orchestrator sees a timeout and escalates), independent release of verification logic, and
it can be scaled separately from research workers.
"""
from __future__ import annotations

import json
import logging
import re
import time
from contextlib import asynccontextmanager

import httpx
from fastapi import FastAPI, Request
from fastapi.responses import PlainTextResponse
from prometheus_client import CONTENT_TYPE_LATEST, Counter, Histogram, generate_latest
from pydantic import BaseModel, Field

from cdesk.clients import LLMClient, LLMUnavailable, RetrieverClient
from cdesk.config import get_settings
from cdesk.db import Database
from cdesk.facts import fact_matches, request_terms
from cdesk.guardrails import neutralise
from cdesk.logging import correlation_id_var, run_id_var, setup_logging
from cdesk.prompts import PromptRegistry
from cdesk.quality import citation_checks
from cdesk.tracing import instrument_fastapi, setup_tracing, tracer

log = logging.getLogger("verifier")
S = get_settings()

VERDICTS = Counter("verifier_verdicts_total", "Verification verdicts", ["verdict"])
FAILED = Counter("verifier_check_failures_total", "Failed verification checks", ["check"])
LAT = Histogram("verifier_latency_seconds", "Verification latency", buckets=(.1, .5, 1, 2, 5, 10, 20, 40, 80))
AGENT_TASKS = Counter("agent_tasks_total", "Agent task outcomes", ["agent", "outcome"])


class V:
    db: Database
    http: httpx.AsyncClient
    llm: LLMClient
    ret: RetrieverClient
    prompts: PromptRegistry


@asynccontextmanager
async def lifespan(app: FastAPI):
    setup_logging("verifier", S.log_level)
    setup_tracing("verifier", S.otel_exporter_otlp_endpoint)
    V.db = Database(S.database_url, max_size=10)
    await V.db.open(init_schema=True)
    V.http = httpx.AsyncClient()
    V.llm = LLMClient(V.http, S.llm_gateway_url, V.db, S.llm_call_timeout_s * 2)
    V.ret = RetrieverClient(V.http, S.retriever_url, S.tool_timeout_s, S.retry_max_attempts, S.retry_base_delay_s)
    V.prompts = PromptRegistry(S.prompts_dir, S.prompt_versions)
    yield
    await V.http.aclose()
    await V.db.close()


app = FastAPI(title="Compliance Desk Verifier", version="1.0.0", lifespan=lifespan)
instrument_fastapi(app)


@app.middleware("http")
async def ctx(request: Request, call_next):
    correlation_id_var.set(request.headers.get("x-correlation-id", "-"))
    run_id_var.set(request.headers.get("x-run-id", "-"))
    return await call_next(request)


class VerifyRequest(BaseModel):
    run_id: str
    question: str
    as_of_date: str
    fields: dict = Field(default_factory=dict)
    draft: dict
    retrieved_ids: list[str] = Field(default_factory=list)
    attempt: int = 1
    prompt_overrides: dict[str, str] = Field(default_factory=dict)


def _true(v) -> bool:
    return v is True or str(v).strip().lower() in ("true", "yes", "1")


def _section_ref(clause_id: str) -> str:
    return clause_id.split("(")[0].split(":proviso")[0].split(":expl")[0].split(":part")[0]


async def _tool(run_id: str, name: str, coro, inp: dict):
    t0 = time.perf_counter()
    try:
        out = await coro
        await V.db.add_step(run_id, "verifier", "tool", name, input=inp,
                            output=_summ(out), latency_ms=(time.perf_counter() - t0) * 1000)
        return out
    except Exception as e:
        await V.db.add_step(run_id, "verifier", "tool", name, status="error", input=inp,
                            output={"error": repr(e)}, latency_ms=(time.perf_counter() - t0) * 1000)
        raise


def _summ(out):
    s = json.dumps(out, default=str)
    return out if len(s) < 20000 else {"truncated": s[:20000]}


@app.post("/verify")
async def verify(req: VerifyRequest):
    t_start = time.perf_counter()
    run_id = req.run_id
    draft = req.draft
    assertions = draft.get("assertions") or []
    instructions: list[str] = []
    checks: dict = {"attempt": req.attempt}

    with tracer.start_as_current_span("verify") as span:
        span.set_attribute("run_id", run_id)
        # ---- 1. structural checks --------------------------------------------------------------
        if not assertions:
            checks["structure"] = "no assertions"
            FAILED.labels("no_assertions").inc()
            instructions.append("An answer-with-citation must contain at least one assertion with citations.")

        cited = sorted({c.get("clause_id", "") for a in assertions for c in (a.get("citations") or [])})
        retrieved_set = set(req.retrieved_ids)
        not_retrieved = [c for c in cited if c not in retrieved_set]
        checks["cited_not_retrieved"] = not_retrieved

        # ---- 2. independent fetch of everything cited (index = source of truth) ---------------
        fetched = await _tool(run_id, "fetch_cited_clauses", V.ret.clauses(run_id, cited), {"clause_ids": cited}) \
            if cited else {"found": {}, "missing": []}
        found: dict = fetched.get("found", {})
        # only passages the research agent actually retrieved count as "retrieved text"
        retrieved_view = {cid: p for cid, p in found.items() if cid in retrieved_set}
        cc = citation_checks(assertions, retrieved_view)
        checks["citations"] = cc
        for c in cc:
            for x in c["citations"]:
                if not x["resolves"]:
                    FAILED.labels("citation_not_retrieved").inc()
                    instructions.append(f"Citation {x['clause_id']} does not resolve to a passage you retrieved. "
                                        f"Retrieve it with get_clause or cite a passage you did retrieve.")
                elif not x["quote_found"]:
                    FAILED.labels("quote_not_found").inc()
                    instructions.append(f"The quote attributed to {x['clause_id']} is not in that passage. "
                                        f"Copy the words exactly.")
                elif not x["in_force"]:
                    FAILED.labels("repealed_cited").inc()
                    st = await _tool(run_id, "check_status", V.ret.status(run_id, _section_ref(x["clause_id"])),
                                     {"ref": x["clause_id"]})
                    succ = st.get("successor")
                    instructions.append(
                        f"{x['clause_id']} is from a REPEALED statute ({st.get('statute')}, repealed "
                        f"{st.get('repealed_on')}). Cite the in-force provision instead"
                        + (f": read {succ} with get_related_provisions." if succ else "."))
            if not c["has_citation"]:
                FAILED.labels("uncited_assertion").inc()
                instructions.append(f"Assertion {c['index']} has no citation.")

        # ---- 3. completeness: every proviso/Explanation of every cited in-force section read? --
        sections = sorted({_section_ref(c) for c in cited if c in found and found[c].get("status") == "in_force"})
        modifiers: dict[str, dict] = {}
        for ref in sections:
            rel = await _tool(run_id, "get_related_provisions", V.ret.related(run_id, ref), {"ref": ref})
            for m in rel.get("modifying_units", []) + rel.get("referring_provisions", []):
                modifiers[m["clause_id"]] = m
        unread = [cid for cid in modifiers if cid not in retrieved_set]
        checks["modifiers_total"] = len(modifiers)
        checks["unread_modifiers"] = unread
        if unread:
            FAILED.labels("unread_modifiers").inc()
            instructions.append("You relied on sections whose provisos/Explanations you did not read: "
                                + ", ".join(unread[:12]) + ". Call get_related_provisions on "
                                + ", ".join(sections) + " and check whether any of them changes the answer.")

        # ---- 4. model entailment + targeted challenge with fact-matching exceptions --------------
        cited_set = set(cited)
        terms = request_terms({"question": req.question, **req.fields})
        candidates = []
        for cid, m in modifiers.items():
            hits = fact_matches(m.get("text", ""), terms)
            if cid not in cited_set and hits:
                candidates.append((len(hits), cid, m, hits))
        candidates = [c[1:] for c in sorted(candidates, key=lambda c: -c[0])[:4]]
        checks["challenge_candidates"] = {cid: hits for cid, _, hits in candidates}
        entail: list[dict] = []
        llm_ok = True
        if assertions and found:
            prompt = V.prompts.get("verify", req.prompt_overrides)
            passages_txt = "\n".join(f"[{cid}] ({p['label']}, {p['status']}) {neutralise(p['text'])[:900]}"
                                     for cid, p in found.items())
            if prompt.version == "v1":   # v1: open-ended review of every modifier
                mods_txt = "\n".join(f"[{cid}] ({m['label']}) {neutralise(m['text'])[:700]}"
                                     for cid, m in list(modifiers.items())[:15]) or "(none)"
            else:                        # v2: only fact-matching, uncited exceptions
                mods_txt = "\n".join(f"[{cid}] ({m['label']}; mentions: {', '.join(h)}) {neutralise(m['text'])[:700]}"
                                     for cid, m, h in candidates) or "(none)"
            ass_txt = "\n".join(
                f"{i}. {neutralise(a.get('text', ''))}  CITES: {', '.join(c.get('clause_id', '') for c in a.get('citations') or [])}"
                for i, a in enumerate(assertions))
            try:
                parsed, _ = await V.llm.chat_json(
                    prompt, run_id=run_id, agent="verifier", step="entailment",
                    as_of_date=req.as_of_date, question=neutralise(req.question),
                    fields=json.dumps(req.fields, default=str), route=draft.get("route", ""),
                    summary=neutralise(draft.get("summary", "")), assertions=ass_txt,
                    passages=passages_txt, modifiers=mods_txt)
            except LLMUnavailable as e:
                llm_ok = False
                parsed = None
                checks["entailment_error"] = str(e)[:300]
            if parsed is None and llm_ok:
                checks["entailment_error"] = "unparseable verifier output"
                llm_ok = False
            if parsed:
                entail = [e for e in parsed.get("assertions", []) if isinstance(e, dict)]
                checks["entailment"] = entail
                checks["note"] = str(parsed.get("note", ""))[:500]
                if prompt.version == "v1":
                    overlooked = [m for m in parsed.get("overlooked_modifiers", []) if m in modifiers]
                    effects = {}
                    if not bool(parsed.get("conclusion_ok", True)) and not overlooked:
                        overlooked = ["(see note)"]
                else:
                    cand_ids = {cid for cid, _, _ in candidates}
                    judged = [c for c in parsed.get("candidates", []) if isinstance(c, dict) and c.get("clause_id") in cand_ids]
                    checks["candidate_judgements"] = judged
                    # a judgement whose own explanation says "does not apply" is self-contradictory noise
                    overlooked = [c["clause_id"] for c in judged
                                  if _true(c.get("applies")) and not _true(c.get("reflected"))
                                  and not re.search(r"(?i)(would|does|will) not apply|not applicable|^none$|no effect",
                                                    str(c.get("effect", "")).strip())]
                    effects = {c["clause_id"]: str(c.get("effect", ""))[:300] for c in judged}
                checks["overlooked_modifiers"] = overlooked
                checks["conclusion_ok"] = not overlooked
                for e in entail:
                    if e.get("verdict") != "supported":
                        FAILED.labels(f"entailment_{e.get('verdict', 'unknown')}").inc()
                        instructions.append(f"Assertion {e.get('index')} is {e.get('verdict')} by its citations: "
                                            f"{str(e.get('reason', ''))[:200]}. Narrow that one claim to what its "
                                            f"passage says (keep the other assertions).")
                missing_idx = {i for i in range(len(assertions))} - {e.get("index") for e in entail}
                if missing_idx:
                    entail += [{"index": i, "verdict": "unsupported", "reason": "not assessed"} for i in missing_idx]
                    instructions.append("Some assertions could not be assessed; make each a single proposition.")
                for cid in overlooked:
                    FAILED.labels("overlooked_modifier").inc()
                    m = modifiers.get(cid)
                    instructions.append(
                        f"{cid} ({m['label'] if m else ''}) applies to these facts but your draft does not reflect it"
                        + (f": {effects.get(cid)}" if effects.get(cid) else "")
                        + (f'. Its text: "{m["text"][:400]}"' if m else "")
                        + ". KEEP the assertions that were supported and ADD a separate assertion that states "
                          "this provision's effect and cites it; adjust the summary to include both.")

    if not llm_ok and not instructions:
        verdict = "unavailable"
    elif draft.get("conflict"):
        verdict = "escalate"
        instructions.append("Draft reports conflicting provisions.")
    elif instructions:
        verdict = "revise"
    elif not llm_ok:
        verdict = "unavailable"
    else:
        verdict = "pass"

    dt = time.perf_counter() - t_start
    LAT.observe(dt)
    VERDICTS.labels(verdict).inc()
    AGENT_TASKS.labels("verifier", "completed" if verdict != "unavailable" else "failed").inc()
    out = {"verdict": verdict, "instructions": list(dict.fromkeys(instructions))[:10], "checks": checks,
           "verified_passages": {cid: {k: p.get(k) for k in ("clause_id", "statute", "label", "status", "text")}
                                 for cid, p in found.items()},
           "latency_ms": round(dt * 1000, 1)}
    await V.db.add_step(run_id, "verifier", "verdict", "verdict", status=verdict,
                        output={"verdict": verdict, "instructions": out["instructions"], "checks": checks},
                        latency_ms=dt * 1000)
    log.info("verified", extra={"verdict": verdict, "attempt": req.attempt, "n_instructions": len(instructions)})
    return out


@app.get("/health")
async def health():
    return {"status": "ok" if await V.db.ping() else "degraded"}


@app.get("/metrics")
async def metrics():
    return PlainTextResponse(generate_latest(), media_type=CONTENT_TYPE_LATEST)
