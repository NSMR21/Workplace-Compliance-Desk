"""LLM stub for load testing (D6): an OpenAI-compatible /chat/completions endpoint that returns a
fixed, schema-valid response for each prompt after a realistic delay - so a load test measures
*our* system (queue, workers, retriever, verifier, database), not a provider's rate limits.

The responses are fixed per prompt type. The only "logic" is picking clause ids that appeared in
the conversation, so that citations resolve and the verifier passes - otherwise every stubbed run
would take the revise/escalate path and the load test would not represent the normal path.

Delay model: log-normal per call with median STUB_MEDIAN_S (default 1.2 s) and sigma STUB_SIGMA,
roughly matching hosted free-tier latencies observed during development (see docs/SLO.md).
"""
from __future__ import annotations

import asyncio
import json
import math
import os
import random
import re
import time

from fastapi import FastAPI, Request
from fastapi.responses import PlainTextResponse
from prometheus_client import CONTENT_TYPE_LATEST, Counter, Histogram, generate_latest

MEDIAN = float(os.getenv("STUB_MEDIAN_S", "1.2"))
SIGMA = float(os.getenv("STUB_SIGMA", "0.35"))
FAIL_RATE = float(os.getenv("STUB_FAIL_RATE", "0"))

app = FastAPI(title="LLM stub")
CALLS = Counter("stub_calls_total", "Stub calls", ["prompt"])
DELAY = Histogram("stub_delay_seconds", "Injected delay", buckets=(.25, .5, 1, 1.5, 2, 3, 4, 6))

CLAUSE_RE = re.compile(r"\[([A-Z]{2,8}\d{4}:s[0-9A-Z]+(?:\(\d+[A-Z]?\))?(?::(?:proviso|expl)\d+)?(?::part\d+)?)\][^\n]*\n([^\n]{20,})")


def _question(msgs: list[dict]) -> str:
    for m in msgs:
        q = re.search(r"<user_question>\s*(.*?)\s*</user_question>", m.get("content", ""), re.S)
        if q:
            return q.group(1)
    return "statutory question"


def _passages(msgs: list[dict]) -> list[tuple[str, str]]:
    out = []
    for m in msgs:
        if m["role"] == "user" and "<tool_result" in m.get("content", ""):
            out += [(cid, txt.strip()) for cid, txt in CLAUSE_RE.findall(m["content"])]
    return out


def research(msgs: list[dict]) -> dict:
    turns = sum(1 for m in msgs if m["role"] == "assistant")
    feedback = any("VERIFIER FEEDBACK" in m.get("content", "") for m in msgs)
    ps = _passages(msgs)
    in_force = [p for p in ps if not p[0].startswith("PGA")]
    if turns == 0:
        return {"thought": "search for the governing rule", "action": "search_corpus",
                "args": {"query": _question(msgs)[:200]}}
    if turns == 1 and in_force:
        sec = re.match(r"^([A-Z]+\d{4}:s[0-9A-Z]+)", in_force[0][0]).group(1)
        return {"thought": "read provisos of the governing section", "action": "get_related_provisions",
                "args": {"ref": sec}}
    if feedback and turns < 5:
        last = msgs[-1]["content"]
        m = re.search(r"get_related_provisions on ([A-Z]+\d{4}:s[0-9A-Z]+)", last)
        if m and not any(f'"ref": "{m.group(1)}"' in x.get("content", "") for x in msgs if x["role"] == "assistant"):
            return {"thought": "verifier asked to read modifiers", "action": "get_related_provisions",
                    "args": {"ref": m.group(1)}}
    if not in_force:
        return {"thought": "corpus does not answer", "action": "final",
                "args": {"route": "legal-counsel-review", "basis": "No in-force provision found.",
                         "summary": "Refer to counsel.", "assertions": [], "missing_details": [], "conflict": False}}
    cid, txt = in_force[0]
    return {"thought": "answer", "action": "final", "args": {
        "route": "answer-with-citation", "basis": f"Governed by {cid}.",
        "summary": f"The question is governed by {cid}. (stub response)",
        "assertions": [{"text": f"{cid} provides: {txt[:80]}",
                        "citations": [{"clause_id": cid, "quote": txt[:80]}]}],
        "missing_details": [], "conflict": False}}


def respond(prompt: str, msgs: list[dict]) -> dict:
    if prompt == "intake":
        q = _question(msgs).lower()
        domain = ("gratuity" if "gratuity" in q else "maternity_benefit" if "maternity" in q
                  else "workplace_harassment" if "harass" in q or "committee" in q else "other")
        return {"domain": domain, "entities": {}, "escalate": {"required": False, "triggers": []},
                "missing_details": [], "search_hints": [q[:80]]}
    if prompt == "research":
        return research(msgs)
    if prompt == "verify":
        n = len(re.findall(r"^\d+\. ", msgs[-1]["content"], re.M)) or 1
        return {"assertions": [{"index": i, "verdict": "supported", "reason": "stub"} for i in range(n)],
                "overlooked_modifiers": [], "conclusion_ok": True, "note": "stub"}
    if prompt == "judge":
        n = len(re.findall(r"^\d+\. \[", msgs[-1]["content"], re.M))
        return {"relevance": [{"index": i, "relevant": 1} for i in range(n)],
                "claims": [{"claim": "stub claim", "entailed": 1}]}
    return {}


@app.post("/v1/chat/completions")
async def chat(request: Request):
    body = await request.json()
    prompt = request.headers.get("x-prompt-name", "unknown")
    delay = random.lognormvariate(math.log(MEDIAN), SIGMA)
    DELAY.observe(delay)
    CALLS.labels(prompt).inc()
    await asyncio.sleep(delay)
    if FAIL_RATE and random.random() < FAIL_RATE:
        return PlainTextResponse("stub injected failure", status_code=503)
    msgs = body.get("messages", [])
    content = json.dumps(respond(prompt, msgs))
    pt = sum(len(m.get("content", "")) for m in msgs) // 4
    return {"id": f"stub-{time.time_ns()}", "object": "chat.completion", "model": body.get("model", "stub"),
            "choices": [{"index": 0, "message": {"role": "assistant", "content": content}, "finish_reason": "stop"}],
            "usage": {"prompt_tokens": pt, "completion_tokens": len(content) // 4, "total_tokens": pt + len(content) // 4}}


@app.get("/health")
async def health():
    return {"status": "ok", "median_s": MEDIAN}


@app.get("/metrics")
async def metrics():
    return PlainTextResponse(generate_latest(), media_type=CONTENT_TYPE_LATEST)
