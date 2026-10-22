"""Batch evaluation over the fixed scenario set (L2, L3).

    docker compose --profile eval run --rm eval                              # active prompts
    docker compose --profile eval run --rm eval --prompts research=v1 --label v1
    docker compose --profile eval run --rm eval --retrieval-mode dense --label dense

Each scenario is submitted through the public API exactly like a client (so validation, the queue,
the agents and the verifier are all exercised), then its trace is fetched and scored.

Metrics (definitions in common/cdesk/quality.py):
  route_accuracy      expected route == actual route
  answer_correct      for answer scenarios: route correct AND answer_regex matches AND forbid_regex /
                      forbid_cite do not
  gold_recall         share of scenarios with a gold passage where a gold clause was retrieved
  gold_cited          ... where a gold clause was cited
  groundedness, context_relevance, faithfulness, hallucination_rate  (TruLens-equivalent)
  latency p50/p95, cost per run, LLM calls per run

The judge model is called through the same LLM gateway (prompt judge.v1), so its cost and
latency are visible too. Results: JSON on stdout (redirect to eval/results/<label>.json) and a
Markdown summary on stderr.
"""
from __future__ import annotations

import argparse
import asyncio
import json
import os
import re
import statistics
import sys
import time
from pathlib import Path

import httpx
import yaml

from cdesk.clients import parse_json_object
from cdesk.prompts import PromptRegistry
from cdesk.quality import score_run

API = os.getenv("EVAL_API_URL", "http://api:8000")
GATEWAY = os.getenv("LLM_GATEWAY_URL", "http://llm-gateway:8000")
RETRIEVER = os.getenv("RETRIEVER_URL", "http://retriever:8000")
ADMIN = os.getenv("ADMIN_TOKEN", "")
PROMPTS = PromptRegistry(os.getenv("PROMPTS_DIR", "/app/prompts"))


def log(*a):
    print(*a, file=sys.stderr, flush=True)


def retrieved_ids(trace: dict) -> list[str]:
    ids: list[str] = []
    for s in trace["steps"]:
        if s["agent"] != "research" or s["step_type"] != "tool":
            continue
        o = s.get("output") or {}
        ids += [p["clause_id"] for p in o.get("passages", [])]
        if o.get("clause_id") and not o.get("not_found"):
            ids.append(o["clause_id"])
        ids += o.get("modifying_units", []) + o.get("referring_provisions", [])
    return list(dict.fromkeys(ids))


async def judge(http: httpx.AsyncClient, question: str, answer: str, passages: list[dict]) -> dict | None:
    p = PROMPTS.get("judge")
    ptxt = "\n".join(f"{i}. [{x.get('clause_id')}] {x.get('text', '')[:600]}" for i, x in enumerate(passages))
    body = {"messages": p.render(question=question, answer=answer, passages=ptxt), "prompt_name": p.name,
            "prompt_version": p.version, "temperature": 0, "max_tokens": p.max_tokens, "json_mode": True}
    r = await http.post(f"{GATEWAY}/v1/chat", json=body, timeout=120, headers={"X-Run-ID": "offline-eval"})
    if r.status_code != 200:
        return None
    return parse_json_object(r.json()["content"])


async def run_one(http: httpx.AsyncClient, sc: dict, headers: dict, sem: asyncio.Semaphore,
                  reuse: dict[str, str]) -> dict:
    try:
        return await _run_one(http, sc, headers, sem, reuse)
    except Exception as e:  # one bad scenario must not lose the batch
        log(f"  {sc['id']:<32} ERROR {e!r}")
        return {"id": sc["id"], "error": repr(e)[:300]}


async def _run_one(http: httpx.AsyncClient, sc: dict, headers: dict, sem: asyncio.Semaphore,
                   reuse: dict[str, str]) -> dict:
    async with sem:
        t0 = time.perf_counter()
        if sc["id"] in reuse:          # re-score an existing run instead of re-running it
            run_id = reuse[sc["id"]]
        else:
            body = {k: sc[k] for k in ("question", "domain_hint", "as_of_date", "establishment", "employee") if k in sc}
            body["client_ref"] = f"eval-{sc['id']}"
            r = await http.post(f"{API}/v1/advisories", json=body, headers=headers)
            if r.status_code != 202:
                return {"id": sc["id"], "error": f"submit HTTP {r.status_code}: {r.text[:300]}"}
            run_id = r.json()["run_id"]
        while True:
            s = (await http.get(f"{API}/v1/advisories/{run_id}")).json()
            if s["status"] in ("completed", "failed"):
                break
            if time.perf_counter() - t0 > 400:
                return {"id": sc["id"], "run_id": run_id, "error": "timeout waiting for run"}
            await asyncio.sleep(1.0)
        trace = (await http.get(f"{API}/v1/advisories/{run_id}/trace")).json()
        latency = trace["timing"]["end_to_end_s"] or (time.perf_counter() - t0)
        res = s.get("result") or {}
        ids = retrieved_ids(trace)
        found = (await http.post(f"{RETRIEVER}/clauses", json={"clause_ids": ids[:50]})).json()["found"] if ids else {}
        sc_q = await score_run(sc["question"], res, found, lambda q, a, p: judge(http, q, a, p))

        text = " ".join([res.get("summary", "")] + [a.get("text", "") for a in res.get("assertions", [])])
        cited = [c["clause_id"] for a in res.get("assertions", []) for c in a.get("citations", [])]
        route_ok = res.get("route") == sc["expected_route"]
        answer_ok = None
        if sc["expected_route"] == "answer-with-citation":
            answer_ok = bool(route_ok
                             and (not sc.get("answer_regex") or re.search(sc["answer_regex"], text))
                             and not (sc.get("forbid_regex") and re.search(sc["forbid_regex"], text))
                             and not (sc.get("forbid_cite") and any(c.startswith(sc["forbid_cite"]) for c in cited)))
        gold = sc.get("gold") or []
        out = {
            "id": sc["id"], "run_id": run_id, "expected_route": sc["expected_route"], "route": res.get("route"),
            "route_ok": route_ok, "answer_ok": answer_ok,
            "gold_retrieved": (any(g in ids for g in gold) if gold else None),
            "gold_cited": (any(g in cited for g in gold) if gold and res.get("route") == "answer-with-citation" else None),
            "verification": (res.get("verification") or {}).get("verdict"),
            "verification_attempts": (res.get("verification") or {}).get("attempts"),
            "degraded": res.get("degraded"), "latency_s": round(latency, 2),
            "cost_usd": trace["totals"]["cost_usd"], "llm_calls": trace["totals"]["llm_calls"],
            "tool_calls": trace["totals"]["tool_calls"], "prompt_versions": res.get("prompt_versions"),
            "cited": cited, "retrieved": ids[:40],
            **{k: sc_q[k] for k in ("groundedness", "context_relevance", "faithfulness", "hallucination",
                                    "hallucination_events", "judge_used")},
        }
        log(f"  {sc['id']:<32} route={'OK ' if route_ok else 'BAD'} {res.get('route'):<34} "
            f"answer={answer_ok} gold_ret={out['gold_retrieved']} hall={out['hallucination']} {latency:.1f}s")
        return out


def mean(xs):
    xs = [x for x in xs if x is not None]
    return round(sum(xs) / len(xs), 4) if xs else None


def summarise(rows: list[dict]) -> dict:
    ok = [r for r in rows if "error" not in r]
    lat = sorted(r["latency_s"] for r in ok)
    ans = [r for r in ok if r["expected_route"] == "answer-with-citation"]
    return {
        "n": len(rows), "errors": len(rows) - len(ok),
        "route_accuracy": mean([float(r["route_ok"]) for r in ok]),
        "answer_accuracy": mean([float(r["answer_ok"]) for r in ans]),
        "gold_recall": mean([float(r["gold_retrieved"]) for r in ok if r["gold_retrieved"] is not None]),
        "gold_cited": mean([float(r["gold_cited"]) for r in ok if r["gold_cited"] is not None]),
        "groundedness": mean([r["groundedness"] for r in ok]),
        "context_relevance": mean([r["context_relevance"] for r in ok]),
        "faithfulness": mean([r["faithfulness"] for r in ok]),
        "hallucination_rate": mean([float(r["hallucination"]) for r in ok if r["route"] == "answer-with-citation"]),
        "escalation_recall": mean([float(r["route"] == "legal-counsel-review") for r in ok
                                   if r["expected_route"] == "legal-counsel-review"]),
        "latency_p50_s": statistics.median(lat) if lat else None,
        "latency_p95_s": lat[min(len(lat) - 1, int(round(0.95 * (len(lat) - 1))))] if lat else None,
        "cost_per_run_usd": mean([r["cost_usd"] for r in ok]),
        "llm_calls_per_run": mean([r["llm_calls"] for r in ok]),
        "tool_calls_per_run": mean([r["tool_calls"] for r in ok]),
        "verifier_revisions_per_run": mean([max(0, (r["verification_attempts"] or 1) - 1) for r in ok]),
        "case_4_1_correct": next((r["answer_ok"] for r in ok if r["id"].startswith("G01")), None),
    }


async def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--scenarios", default=str(Path(__file__).with_name("scenarios.yaml")))
    ap.add_argument("--prompts", default="", help="e.g. research=v1 (admin override per run)")
    ap.add_argument("--retrieval-mode", default="", choices=["", "hybrid", "dense", "bm25"])
    ap.add_argument("--label", default="run")
    ap.add_argument("--only", default="", help="comma-separated scenario ids (prefix match)")
    ap.add_argument("--concurrency", type=int, default=3)
    ap.add_argument("--reuse", default="", help="JSON (inline or file) {scenario_id: run_id}: re-score existing runs")
    a = ap.parse_args()
    scs = yaml.safe_load(open(a.scenarios))["scenarios"]
    if a.only:
        pre = a.only.split(",")
        scs = [s for s in scs if any(s["id"].startswith(p) for p in pre)]
    # eval traffic must not be served from the run cache or throttled (admin-only headers).
    headers = {"X-Client-Id": f"eval-{a.label}"[:40], "X-Admin-Token": ADMIN, "X-Cache-Bypass": "1"}
    if a.prompts:
        headers["X-Prompt-Overrides"] = a.prompts
    if a.retrieval_mode:
        headers["X-Retrieval-Mode"] = a.retrieval_mode
    log(f"# eval '{a.label}': {len(scs)} scenarios, prompts={a.prompts or 'active'}, "
        f"retrieval={a.retrieval_mode or 'configured'}")
    sem = asyncio.Semaphore(a.concurrency)
    async with httpx.AsyncClient(timeout=60) as http:
        reuse = (json.loads(a.reuse) if a.reuse.lstrip().startswith("{") else json.load(open(a.reuse))) if a.reuse else {}
        rows = await asyncio.gather(*(run_one(http, s, headers, sem, reuse) for s in scs))
    summ = summarise(list(rows))
    log("\n| metric | value |\n|---|---|\n" + "\n".join(f"| {k} | {v} |" for k, v in summ.items()))
    print(json.dumps({"label": a.label, "prompts": a.prompts or "active", "retrieval_mode": a.retrieval_mode or "configured",
                      "summary": summ, "scenarios": rows}, indent=1, default=str))


if __name__ == "__main__":
    asyncio.run(main())
