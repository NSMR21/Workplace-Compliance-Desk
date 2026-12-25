"""Quality metrics shared by the offline evaluation (eval/run_eval.py) and live sampling (L3, L6).

Definitions (TruLens-equivalent feedback functions, computed by us so every number is auditable):

  groundedness       Per run: share of assertions that are grounded. An assertion is grounded iff
                     every citation (a) resolves to a passage retrieved in this run, (b) its quote is
                     found in that passage text, (c) the passage is in force, and (d) the verifier's
                     entailment judgement for the assertion is "supported". Only answer-with-citation
                     runs are scored: an escalation or a detail request makes no claims (its
                     "assertions" list provisions verbatim for the reviewer), so it is excluded
                     from the mean. On returned answers this is 1.0 by construction, because the
                     verifier refuses any draft that fails these same checks: it guards the
                     verifier rather than measuring answer quality.
  context_relevance  Per run: share of retrieved passages judged relevant to the question by the
                     judge model (TruLens "context relevance"). Falls back to lexical overlap if the
                     judge is unavailable (flagged in the output).
  faithfulness       Per run: share of atomic claims in the summary that the judge finds entailed by
                     the retrieved context taken together (RAGAS-style faithfulness). Unlike
                     groundedness it checks the prose summary, not the structured citations.
  hallucination rate Share of runs with at least one hallucination event: a citation that does not
                     resolve to retrieved text, a quote not found in the cited passage, a repealed
                     provision cited, an "unsupported" assertion, or a summary claim not entailed.
"""
from __future__ import annotations

import difflib
import re
from typing import Awaitable, Callable

_WS = re.compile(r"\s+")


def norm(s: str) -> str:
    s = (s or "").replace("’", "'").replace("‘", "'").replace("“", '"').replace("”", '"')
    s = s.replace("—", "-").replace("–", "-")
    return _WS.sub(" ", s).strip().lower().strip(" .;:,\"'")


def quote_in(quote: str, text: str, threshold: float = 0.92) -> bool:
    q, t = norm(quote), norm(text)
    if not q or len(q) < 8:
        return False
    if q in t:
        return True
    # tolerate small transcription differences (punctuation, a dropped word)
    sm = difflib.SequenceMatcher(None, t, q, autojunk=False)
    m = sm.find_longest_match(0, len(t), 0, len(q))
    if m.size >= 0.8 * len(q):
        return True
    win = len(q)
    best = 0.0
    step = max(1, win // 4)
    for i in range(0, max(1, len(t) - win + 1), step):
        r = difflib.SequenceMatcher(None, t[i:i + win], q, autojunk=False).ratio()
        best = max(best, r)
        if best >= threshold:
            return True
    return False


def citation_checks(assertions: list[dict], retrieved: dict[str, dict]) -> list[dict]:
    """Deterministic per-assertion checks; ``retrieved`` maps clause_id -> passage (with text, status)."""
    out = []
    for i, a in enumerate(assertions):
        cits = a.get("citations") or []
        per = []
        for c in cits:
            p = retrieved.get(c.get("clause_id", ""))
            per.append({
                "clause_id": c.get("clause_id"),
                "resolves": p is not None,
                "quote_found": bool(p) and quote_in(c.get("quote", ""), p.get("text", "")),
                "in_force": bool(p) and p.get("status") == "in_force",
            })
        out.append({"index": i, "has_citation": bool(cits), "citations": per,
                    "ok": bool(cits) and all(x["resolves"] and x["quote_found"] and x["in_force"] for x in per)})
    return out


def _lexical_relevance(question: str, text: str) -> int:
    qs = {w for w in re.findall(r"[a-z]{4,}", question.lower())}
    ts = {w for w in re.findall(r"[a-z]{4,}", text.lower())}
    return int(len(qs & ts) >= max(2, len(qs) // 5))


async def score_run(question: str, result: dict, retrieved: dict[str, dict],
                    judge: Callable[[str, str, list[dict]], Awaitable[dict | None]] | None) -> dict:
    """Compute the four metrics for one run. ``judge(question, answer, passages)`` returns the
    judge prompt's JSON or None."""
    assertions = result.get("assertions") or []
    # Only an answer makes claims. Scoring an escalation's reviewer list would inflate groundedness,
    # and its indices would be matched against the verifier's entailment of an earlier draft.
    claimed = assertions if result.get("route") == "answer-with-citation" else []
    checks = citation_checks(claimed, retrieved)
    entail = {e.get("index"): e.get("verdict") for e in
              (((result.get("verification") or {}).get("checks") or {}).get("entailment") or [])
              if isinstance(e, dict)}
    grounded_flags = [c["ok"] and entail.get(c["index"], "supported") == "supported" for c in checks]
    groundedness = (sum(grounded_flags) / len(grounded_flags)) if grounded_flags else None

    passages = list(retrieved.values())[:12]
    answer = (result.get("summary") or "") + "\n" + "\n".join(a.get("text", "") for a in assertions)
    j = None
    if judge and passages:
        try:
            j = await judge(question, answer, passages)
        except Exception:
            j = None
    judge_used = bool(j)
    if j and j.get("relevance"):
        rel = [int(x.get("relevant", 0)) for x in j["relevance"]]
        context_relevance = sum(rel) / len(rel) if rel else None
    else:
        rel = [_lexical_relevance(question, p.get("text", "")) for p in passages]
        context_relevance = (sum(rel) / len(rel)) if rel else None
    claims = (j or {}).get("claims") or []
    faithfulness = (sum(int(c.get("entailed", 0)) for c in claims) / len(claims)) if claims else None

    events = []
    for c in checks:
        for x in c["citations"]:
            if not x["resolves"]:
                events.append(f"citation_not_retrieved:{x['clause_id']}")
            elif not x["quote_found"]:
                events.append(f"quote_not_found:{x['clause_id']}")
            elif not x["in_force"]:
                events.append(f"repealed_cited:{x['clause_id']}")
        if entail.get(c["index"]) == "unsupported":
            events.append(f"unsupported_assertion:{c['index']}")
    events += [f"unentailed_claim:{c.get('claim', '')[:60]}" for c in claims if not int(c.get("entailed", 0))]
    return {"groundedness": groundedness, "context_relevance": context_relevance,
            "faithfulness": faithfulness, "hallucination": bool(events), "hallucination_events": events,
            "judge_used": judge_used, "citation_checks": checks}
