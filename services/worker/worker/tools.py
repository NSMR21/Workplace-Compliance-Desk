"""The research agent's tools. All read-only; every argument is validated before use (L4: an
injected instruction that reaches the model still cannot make a tool do anything harmful)."""
from __future__ import annotations

import json
import re
import time
from dataclasses import dataclass, field

from cdesk.clients import RetrieverClient, ToolError
from cdesk.db import Database
from cdesk.facts import fact_matches, request_terms
from cdesk.guardrails import neutralise

CLAUSE_ID = re.compile(r"^[A-Z]{2,8}\d{4}:s\d{1,3}[A-Z]{0,2}(\(\d{1,3}[A-Z]?\))?(:(proviso|expl)\d{1,2})?(:part\d{1,2})?(#\d)?$")
SECTION_REF = re.compile(r"^[A-Z]{2,8}\d{4}(:s\d{1,3}[A-Z]{0,2}(\(\d{1,3}[A-Z]?\))?)?$")
REQUEST_FIELDS = {
    "question", "domain_hint", "as_of_date",
    "establishment.type", "establishment.employee_count", "establishment.state",
    "employee.employment_type", "employee.engagement_date", "employee.separation_date",
    "employee.separation_reason", "employee.gender", "employee.months_of_service",
    "employee.monthly_wages_inr", "employee.contract_term_months",
}
TOOL_NAMES = ("search_corpus", "get_clause", "get_related_provisions", "get_request_field", "check_status")
PASSAGE_CHARS = 750


@dataclass
class ToolContext:
    run_id: str
    request: dict
    retriever: RetrieverClient
    db: Database
    retrieval_mode: str | None = None
    retrieved: dict[str, dict] = field(default_factory=dict)  # every passage the agent has seen
    queries: list[str] = field(default_factory=list)


def _fmt_passage(p: dict) -> str:
    status = p.get("status", "").upper().replace("_", " ")
    return f"[{p['clause_id']}] {p.get('statute')} | {p.get('label')} | {status}\n{neutralise(p.get('text', ''))[:PASSAGE_CHARS]}"


def _arg(args: dict, *names: str):
    """Small models put the right value under the wrong key, or pass a list where one value is
    expected. Accept the first matching key; a list is handled by the caller."""
    for n in names:
        if args.get(n) not in (None, "", []):
            return args[n]
    return ""


def _remember(ctx: ToolContext, passages: list[dict]) -> None:
    for p in passages:
        if p and p.get("clause_id"):
            ctx.retrieved[p["clause_id"]] = p


async def run_tool(ctx: ToolContext, name: str, args: dict) -> str:
    """Execute a tool; return the text the model sees. Errors are returned as text so the agent
    can recover (choose a different strategy) rather than crash the run."""
    if not isinstance(args, dict):
        args = {}
    key = {"get_clause": ("clause_id", "id", "ref", "clause"), "get_related_provisions": ("ref", "section", "clause_id"),
           "check_status": ("ref", "clause_id", "statute")}.get(name)
    if key:
        v = _arg(args, *key)
        if isinstance(v, list):  # fan out a list (bounded) and concatenate the results
            outs = [await run_tool(ctx, name, {key[0]: str(x)}) for x in v[:4]]
            return "\n".join(outs)
        args = {key[0]: v}
    t0 = time.perf_counter()
    status, out_record = "ok", None
    try:
        if name == "search_corpus":
            q = str(args.get("query", "")).strip()[:300]
            if len(q) < 3:
                raise ToolError("query must be at least 3 characters")
            inc = bool(args.get("include_repealed", False))
            res = await ctx.retriever.search(ctx.run_id, q, k=6, include_repealed=inc, mode=ctx.retrieval_mode)
            ctx.queries.append(q)
            ps = res.get("passages", [])
            _remember(ctx, ps)
            out_record = {"query": q, "include_repealed": inc, "mode": res.get("mode"), "cache_hit": res.get("cache_hit"),
                          "passages": [{"clause_id": p["clause_id"], "status": p["status"], "rrf": p.get("rrf_score"),
                                        "dense_rank": p.get("dense_rank"), "bm25_rank": p.get("bm25_rank")} for p in ps]}
            text = "\n\n".join(_fmt_passage(p) for p in ps) or "(no passages found)"
        elif name == "get_clause":
            cid = str(args.get("clause_id", "")).strip().strip("[]")
            if not CLAUSE_ID.match(cid):
                raise ToolError(f"invalid clause_id {cid!r}; expected e.g. CSS2020:s53(1):proviso2")
            res = await ctx.retriever.clause(ctx.run_id, cid)
            if res.get("not_found"):
                out_record = res
                text = f"clause {cid} not found. Units in that section: {', '.join(res.get('units_in_section', [])[:30]) or 'none'}"
            else:
                _remember(ctx, [res])
                out_record = {"clause_id": cid, "status": res["status"]}
                text = _fmt_passage(res)
        elif name == "get_related_provisions":
            ref = re.sub(r"(:(proviso|expl)\d+)?(:part\d+)?$", "", str(args.get("ref", "")).strip().strip("[]"))
            if not SECTION_REF.match(ref) or ":s" not in ref:
                raise ToolError(f"invalid ref {ref!r}; expected e.g. CSS2020:s53")
            res = await ctx.retriever.related(ctx.run_id, ref)
            mods = res.get("modifying_units", [])
            refs = res.get("referring_provisions", [])
            _remember(ctx, mods + refs)
            # rank modifiers by how closely their conditions match this request's facts
            terms = request_terms(ctx.request)
            matches = {m["clause_id"]: fact_matches(m.get("text", ""), terms) for m in mods + refs}
            mods.sort(key=lambda m: -len(matches[m["clause_id"]]))
            out_record = {"ref": ref, "modifying_units": [m["clause_id"] for m in mods],
                          "referring_provisions": [m["clause_id"] for m in refs],
                          "fact_matches": {k: v for k, v in matches.items() if v}}
            struct = ", ".join(u["clause_id"] for u in res.get("section_structure", [])[:40])

            def fmt(m: dict) -> str:
                hit = matches[m["clause_id"]]
                return _fmt_passage(m) + (f"\n>>> MATCHES YOUR FACTS: {', '.join(hit)} <<<" if hit else "")

            text = (f"Structure of {ref}: {struct}\n\nProvisos / Explanations ({len(mods)}), "
                    f"those matching the facts first:\n"
                    + ("\n\n".join(fmt(m) for m in mods) or "(none)")
                    + f"\n\nOther provisions referring to this section ({len(refs)}):\n"
                    + ("\n\n".join(fmt(m) for m in refs) or "(none)"))
        elif name == "get_request_field":
            f = str(args.get("field", "")).strip()
            if f not in REQUEST_FIELDS:
                raise ToolError(f"unknown field {f!r}; allowed: {', '.join(sorted(REQUEST_FIELDS))}")
            v = ctx.request
            for part in f.split("."):
                v = (v or {}).get(part) if isinstance(v, dict) else None
            out_record = {"field": f, "value": v}
            text = json.dumps({"field": f, "value": v}, default=str)
        elif name == "check_status":
            ref = str(args.get("ref", "")).strip()
            if not SECTION_REF.match(ref):
                raise ToolError(f"invalid ref {ref!r}; expected e.g. PGA1972:s4 or CSS2020")
            res = await ctx.retriever.status(ctx.run_id, ref)
            out_record = res
            text = json.dumps(res, default=str)
        else:
            raise ToolError(f"unknown tool {name!r}; available: {', '.join(TOOL_NAMES)}")
    except ToolError as e:
        status, text, out_record = "tool_error", f"ERROR: {e}", {"error": str(e)}
    except Exception as e:  # retriever down after retries etc.
        status, text, out_record = "error", f"ERROR: tool unavailable ({type(e).__name__}). Try another tool or finish.", {"error": repr(e)}
    await ctx.db.add_step(ctx.run_id, "research", "tool", name, status=status, input=args, output=out_record,
                          latency_ms=(time.perf_counter() - t0) * 1000)
    return f"<tool_result name=\"{name}\">\n{text}\n</tool_result>"
