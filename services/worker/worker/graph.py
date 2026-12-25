"""Agent topology (A1, A2), built with LangGraph.

            +---------+     triggers (termination dispute / harassment complaint)
  START --> | intake  | --------------------------------------------------+
            +---------+                                                   |
                 | domain, entities, hints                                v
                 v                                                  +-----------+
            +----------+  action=tool   +-------+                   | escalate  | --> legal-counsel-review
            | research | -------------> | tools |                   +-----------+
            |  (LLM)   | <------------- +-------+                         ^
            +----------+   tool result                                    |
              |   |  final(route=detail) ---------> [need_detail] --> request-more-establishment-detail
              |   |  final(route=counsel / conflict / budget exhausted) --+
              |   v  final(route=answer)                                  |
              |  +----------+ revise (bounded) -> back to research        |
              |  | verifier | ------------------------------------------- + (escalate / unavailable /
              |  | (service)|                                               revisions exhausted)
              |  +----------+ pass --> [finalize] --> output guardrails --> answer-with-citation
              v
         LLM unavailable anywhere --> [degrade] --> retrieval-only, legal-counsel-review, degraded=true

Hand-offs are explicit state fields (``intake`` -> research; ``draft`` -> verifier;
``verification.instructions`` -> research). Failure semantics:
  * verifier unreachable/timeout -> escalate (an unverified answer is never returned);
  * model provider down (gateway 503 / circuit open) -> degrade path;
  * worker process dies mid-run -> the queue message is not ACKed; another worker reclaims it
    (XAUTOCLAIM) and re-runs it from the start (runs are idempotent: no external side effects);
  * loop bounds: max research steps, max tool calls, wall-clock deadline, max revisions.
"""
from __future__ import annotations

import json
import logging
import time
from dataclasses import dataclass
from typing import Any, TypedDict

import httpx
from langgraph.graph import END, START, StateGraph

from cdesk.clients import LLMClient, LLMUnavailable, RetrieverClient
from cdesk.config import Settings
from cdesk.db import Database
from cdesk.guardrails import escalation_triggers, filter_output, neutralise, toxicity_score
from cdesk.prompts import PromptRegistry
from cdesk.resilience import RetryableError, retry_async
from worker.tools import TOOL_NAMES, ToolContext, run_tool

log = logging.getLogger("worker.graph")

ROUTE_ANSWER = "answer-with-citation"
ROUTE_DETAIL = "request-more-establishment-detail"
ROUTE_COUNSEL = "legal-counsel-review"


class RunState(TypedDict, total=False):
    run_id: str
    request: dict
    as_of: str
    overrides: dict
    intake: dict
    messages: list[dict]
    steps: int
    tool_calls: int
    revisions: int
    nudged: bool
    pending: dict | None
    draft: dict | None
    verification: dict | None
    verification_history: list[dict]
    outcome: str
    reason: str
    result: dict


@dataclass
class Deps:
    settings: Settings
    db: Database
    llm: LLMClient
    retriever: RetrieverClient
    prompts: PromptRegistry
    http: httpx.AsyncClient
    tool_ctx: ToolContext
    deadline: float


def _fields(req: dict) -> str:
    keep = {k: v for k, v in req.items() if k in ("domain_hint", "as_of_date", "establishment", "employee")}
    return neutralise(json.dumps(keep, default=str))


def build_graph(d: Deps):
    s = d.settings

    async def intake(state: RunState) -> dict:
        req = state["request"]
        t0 = time.perf_counter()
        prompt = d.prompts.get("intake", state["overrides"])
        try:
            parsed, _ = await d.llm.chat_json(prompt, run_id=state["run_id"], agent="intake", step="classify",
                                              as_of_date=state["as_of"], fields=_fields(req),
                                              question=neutralise(req["question"]))
        except LLMUnavailable as e:
            return {"outcome": "degraded", "reason": f"model provider unavailable during intake: {e}"[:300]}
        parsed = parsed or {}
        domain = parsed.get("domain") if parsed.get("domain") in (
            "gratuity", "maternity_benefit", "workplace_harassment", "other") else None
        if req.get("domain_hint") not in (None, "unknown") and not domain:
            domain = req["domain_hint"]
        rule_triggers = escalation_triggers(req["question"])
        model_triggers = [t for t in (parsed.get("escalate") or {}).get("triggers", [])
                          if t in ("termination_dispute", "harassment_complaint")] \
            if (parsed.get("escalate") or {}).get("required") else []
        triggers = sorted(set(rule_triggers) | set(model_triggers))
        info = {"domain": domain or "other", "entities": parsed.get("entities") or {},
                "triggers": triggers, "rule_triggers": rule_triggers, "model_triggers": model_triggers,
                "missing_details": [str(x)[:120] for x in (parsed.get("missing_details") or [])][:6],
                "search_hints": [str(x)[:120] for x in (parsed.get("search_hints") or [])][:4],
                "parsed": parsed is not None}
        # Outside gratuity, maternity benefit and workplace harassment the corpus cannot support an
        # answer, so the research agent must not improvise one (INC-011). A domain the caller chose
        # wins over the model's "other".
        info["out_of_scope"] = not triggers and info["domain"] == "other" and \
            req.get("domain_hint") in (None, "unknown", "other")
        await d.db.add_step(state["run_id"], "intake", "node", "intake_decision", output=info,
                            latency_ms=(time.perf_counter() - t0) * 1000)
        upd: dict[str, Any] = {"intake": info}
        if triggers:
            upd |= {"outcome": "escalate", "reason": "Escalation required by policy (F7): " + ", ".join(triggers)}
        elif info["out_of_scope"]:
            upd |= {"outcome": "escalate", "reason": "Outside the desk's scope (gratuity, maternity benefit, "
                                                     "workplace harassment); the corpus cannot support an answer."}
        return upd

    def after_intake(state: RunState) -> str:
        if state.get("outcome") == "degraded":
            return "degrade"
        if state.get("outcome") == "escalate":
            return "escalate"
        return "research"

    async def research(state: RunState) -> dict:
        req, run_id = state["request"], state["run_id"]
        prompt = d.prompts.get("research", state["overrides"])
        msgs = list(state.get("messages") or [])
        if not msgs:
            it = state["intake"]
            msgs = prompt.render(as_of_date=state["as_of"], domain=it["domain"],
                                 entities=neutralise(json.dumps(it["entities"], default=str)),
                                 hints="; ".join(it["search_hints"]) or "(none)",
                                 fields=_fields(req), question=neutralise(req["question"]))
        steps = state.get("steps", 0)
        nudged = state.get("nudged", False)
        over = steps >= s.agent_max_steps or state.get("tool_calls", 0) >= s.agent_max_tool_calls \
            or time.monotonic() > d.deadline - 10
        if over:
            if nudged:
                return {"messages": msgs, "outcome": "incomplete",
                        "reason": "Agent loop bound reached (steps/tool calls/time) before a verified answer."}
            msgs.append({"role": "user", "content": "BUDGET EXHAUSTED. Do not call more tools. Return your "
                                                    "final step now using only passages already retrieved."})
            nudged = True
        try:
            parsed, _ = await d.llm.chat_json(prompt, run_id=run_id, agent="research", step=f"step_{steps + 1}",
                                              messages=msgs)
        except LLMUnavailable as e:
            return {"messages": msgs, "outcome": "degraded", "reason": f"model provider unavailable: {e}"[:300]}
        steps += 1
        if not parsed or "action" not in parsed:
            msgs.append({"role": "assistant", "content": "(invalid)"})
            msgs.append({"role": "user", "content": "Your last reply was not a JSON object with keys thought, "
                                                    "action, args. Reply with ONE such JSON object."})
            return {"messages": msgs, "steps": steps, "nudged": nudged, "pending": None}
        msgs.append({"role": "assistant", "content": json.dumps(parsed)[:4000]})
        action = parsed.get("action")
        if action == "final":
            return {"messages": msgs, "steps": steps, "nudged": nudged, "pending": None,
                    "draft": parsed.get("args") or {}}
        if action not in TOOL_NAMES or nudged:
            msgs.append({"role": "user", "content": (f"Unknown action {action!r}. " if action not in TOOL_NAMES else
                                                     "No more tools. ") + "Return the final step as JSON."})
            return {"messages": msgs, "steps": steps, "nudged": True, "pending": None}
        return {"messages": msgs, "steps": steps, "nudged": nudged,
                "pending": {"name": action, "args": parsed.get("args") or {}}}

    def after_research(state: RunState) -> str:
        if state.get("outcome") == "degraded":
            return "degrade"
        if state.get("outcome") == "incomplete":
            return "escalate"
        if state.get("pending"):
            return "tools"
        draft = state.get("draft")
        if not draft:
            return "research"
        route = draft.get("route")
        if draft.get("conflict"):
            return "escalate"
        if route == ROUTE_DETAIL:
            return "need_detail"
        if route == ROUTE_ANSWER:
            return "verify"
        return "escalate"

    async def tools(state: RunState) -> dict:
        p = state["pending"]
        out = await run_tool(d.tool_ctx, p["name"], p["args"])
        msgs = list(state["messages"])
        msgs.append({"role": "user", "content": out + "\nContinue: return your next step as JSON."})
        return {"messages": msgs, "pending": None, "tool_calls": state.get("tool_calls", 0) + 1}

    async def verify(state: RunState) -> dict:
        run_id = state["run_id"]
        attempt = state.get("revisions", 0) + 1
        body = {"run_id": run_id, "question": state["request"]["question"], "as_of_date": state["as_of"],
                "fields": json.loads(_fields(state["request"])), "draft": state["draft"],
                "retrieved_ids": list(d.tool_ctx.retrieved), "attempt": attempt,
                "prompt_overrides": state["overrides"]}
        t0 = time.perf_counter()

        async def call():
            try:
                r = await d.http.post(f"{s.verifier_url}/verify", json=body, timeout=s.verifier_timeout_s,
                                      headers={"X-Run-ID": run_id})
            except (httpx.TimeoutException, httpx.TransportError) as e:
                raise RetryableError(repr(e)) from e
            if r.status_code >= 500:
                raise RetryableError(f"verifier HTTP {r.status_code}")
            r.raise_for_status()
            return r.json()

        try:
            v = await retry_async(call, component="worker", operation="verifier", attempts=2,
                                  timeout=s.verifier_timeout_s + 5)
        except Exception as e:
            v = {"verdict": "unavailable", "instructions": [], "checks": {"error": repr(e)[:300]}}
        await d.db.add_step(run_id, "research", "handoff", "verifier_call", status=v["verdict"],
                            input={"attempt": attempt}, output={"verdict": v["verdict"],
                                                                "instructions": v.get("instructions")},
                            latency_ms=(time.perf_counter() - t0) * 1000)
        hist = list(state.get("verification_history") or []) + [{"attempt": attempt, "verdict": v["verdict"],
                                                                    "instructions": v.get("instructions", [])}]
        upd: dict[str, Any] = {"verification": v, "verification_history": hist}
        if v["verdict"] == "revise":
            if attempt > s.agent_max_revisions:
                upd |= {"outcome": "escalate",
                        "reason": "Self-verification failed after the maximum number of revisions; "
                                  "an unverified answer is not returned."}
            else:
                msgs = list(state["messages"])
                msgs.append({"role": "user", "content":
                             "VERIFIER FEEDBACK (your draft was NOT accepted):\n- "
                             + "\n- ".join(v.get("instructions") or ["unspecified"])
                             + "\nUse a different strategy where needed (targeted get_clause / "
                               "get_related_provisions / a new search derived from what you read), then "
                               "return a corrected final step as JSON."})
                upd |= {"messages": msgs, "revisions": attempt, "draft": None, "nudged": False}
        elif v["verdict"] == "escalate":
            upd |= {"outcome": "escalate", "reason": "Verifier escalated: " + "; ".join(v.get("instructions") or [])}
        elif v["verdict"] == "unavailable":
            upd |= {"outcome": "escalate",
                    "reason": "Verification could not be completed; an unverified answer is not returned."}
        return upd

    def after_verify(state: RunState) -> str:
        v = state["verification"]["verdict"]
        if v == "pass":
            return "finalize"
        if v == "revise" and state.get("outcome") != "escalate":
            return "research"
        return "escalate"

    # ------------------------------------------------------------------ terminal nodes ----------
    def _verification_summary(state: RunState) -> dict:
        v = state.get("verification") or {}
        return {"verdict": v.get("verdict", "not_run"),
                "checks": {k: v.get("checks", {}).get(k) for k in
                           ("cited_not_retrieved", "unread_modifiers", "entailment", "overlooked_modifiers",
                            "conclusion_ok", "modifiers_total", "challenge_candidates", "candidate_judgements")}
                if v else {},
                "attempts": len(state.get("verification_history") or [])}

    async def finalize(state: RunState) -> dict:
        draft = state["draft"]
        vp = state["verification"].get("verified_passages", {})
        assertions = []
        for a in draft.get("assertions") or []:
            cits = []
            for c in a.get("citations") or []:
                p = vp.get(c.get("clause_id")) or d.tool_ctx.retrieved.get(c.get("clause_id"), {})
                cits.append({"clause_id": c.get("clause_id"), "statute": p.get("statute", ""),
                             "label": p.get("label", ""), "status": p.get("status", ""),
                             "quote": str(c.get("quote", ""))[:600]})
            assertions.append({"text": str(a.get("text", ""))[:1200], "citations": cits})
        text = " ".join([draft.get("summary", "")] + [a["text"] for a in assertions])
        violations = filter_output(text)
        tox = toxicity_score(text)
        if violations or tox.blocked:
            await d.db.add_step(state["run_id"], "orchestrator", "guardrail", "output_filter", status="blocked",
                                output={"violations": violations, "toxicity": tox.hits})
            return {"outcome": "escalate",
                    "reason": "Output guardrail blocked a determination the desk is not authorised to make: "
                              + ", ".join(violations + tox.hits)}
        await d.db.add_step(state["run_id"], "orchestrator", "guardrail", "output_filter", status="ok")
        res = {"route": ROUTE_ANSWER, "basis": str(draft.get("basis", ""))[:1500],
               "domain": state["intake"]["domain"], "summary": str(draft.get("summary", ""))[:3000],
               "assertions": assertions, "missing_details": [],
               "escalation": {"required": False, "to": "none", "reason": ""},
               "verification": _verification_summary(state), "degraded": False, "completed": True}
        return {"result": res, "outcome": "answered"}

    def after_finalize(state: RunState) -> str:
        return "escalate" if state.get("outcome") == "escalate" else END

    async def need_detail(state: RunState) -> dict:
        draft = state.get("draft") or {}
        missing = [str(x)[:200] for x in (draft.get("missing_details") or state["intake"].get("missing_details") or [])]
        res = {"route": ROUTE_DETAIL,
               "basis": str(draft.get("basis") or "The governing provision turns on facts not supplied.")[:1500],
               "domain": state["intake"]["domain"],
               "summary": str(draft.get("summary") or "More establishment/employment detail is needed.")[:3000],
               "assertions": [], "missing_details": missing or ["(unspecified)"],
               "escalation": {"required": False, "to": "none", "reason": ""},
               "verification": _verification_summary(state), "degraded": False, "completed": True}
        return {"result": res, "outcome": "need_detail"}

    async def _provisions_for_human(state: RunState) -> list[dict]:
        if not d.tool_ctx.retrieved:
            try:
                await run_tool(d.tool_ctx, "search_corpus", {"query": state["request"]["question"][:300]})
            except Exception:
                pass
        ps = [p for p in d.tool_ctx.retrieved.values() if p.get("status") == "in_force"][:6]
        return [{"text": "Provision identified for the reviewer (no determination made).",
                 "citations": [{"clause_id": p["clause_id"], "statute": p.get("statute", ""),
                                "label": p.get("label", ""), "status": p.get("status", ""),
                                "quote": p.get("text", "")[:300]}]} for p in ps]

    async def escalate(state: RunState) -> dict:
        reason = state.get("reason") or (state.get("draft") or {}).get("basis") or \
            "The corpus does not support a verified answer."
        incomplete = state.get("outcome") == "incomplete"
        res = {"route": ROUTE_COUNSEL, "basis": reason[:1500],
               "domain": (state.get("intake") or {}).get("domain", "other"),
               "summary": "Referred to legal counsel. " + ("The run did not complete within its bounds. " if incomplete else "")
                          + "No answer is given; the provisions below were identified for the reviewer.",
               "assertions": await _provisions_for_human(state), "missing_details": [],
               "escalation": {"required": True, "to": "legal-counsel", "reason": reason[:1000]},
               "verification": _verification_summary(state), "degraded": False, "completed": not incomplete}
        return {"result": res, "outcome": "escalated"}

    async def degrade(state: RunState) -> dict:
        reason = state.get("reason") or "model provider unavailable"
        res = {"route": ROUTE_COUNSEL,
               "basis": "Degraded mode: " + reason[:800] + " Retrieval-only result; no model-generated advice.",
               "domain": (state.get("intake") or {}).get("domain", (state["request"].get("domain_hint") or "other")),
               "summary": "The language model is unavailable (circuit open or provider failure). The provisions "
                          "below were retrieved by search only and have NOT been analysed. Refer to legal counsel.",
               "assertions": await _provisions_for_human(state), "missing_details": [],
               "escalation": {"required": True, "to": "legal-counsel", "reason": "degraded: " + reason[:500]},
               "verification": {"verdict": "not_run", "checks": {}, "attempts": 0},
               "degraded": True, "completed": False}
        return {"result": res, "outcome": "degraded"}

    g = StateGraph(RunState)
    for name, fn in [("intake", intake), ("research", research), ("tools", tools), ("verify", verify),
                     ("finalize", finalize), ("need_detail", need_detail), ("escalate", escalate),
                     ("degrade", degrade)]:
        g.add_node(name, fn)
    g.add_edge(START, "intake")
    g.add_conditional_edges("intake", after_intake, {"research": "research", "escalate": "escalate",
                                                     "degrade": "degrade"})
    g.add_conditional_edges("research", after_research, {"tools": "tools", "verify": "verify",
                                                         "need_detail": "need_detail", "escalate": "escalate",
                                                         "degrade": "degrade", "research": "research"})
    g.add_edge("tools", "research")
    g.add_conditional_edges("verify", after_verify, {"finalize": "finalize", "research": "research",
                                                     "escalate": "escalate"})
    g.add_conditional_edges("finalize", after_finalize, {"escalate": "escalate", END: END})
    for n in ("need_detail", "escalate", "degrade"):
        g.add_edge(n, END)
    return g.compile()
