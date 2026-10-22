"""Compare two or more evaluation result files side by side (Markdown).

    python scripts/compare_eval.py eval/results/v2_hybrid.json eval/results/v1_hybrid.json
"""
import json
import sys

METRICS = ["route_accuracy", "answer_accuracy", "case_4_1_correct", "escalation_recall", "gold_recall", "gold_cited",
           "groundedness", "context_relevance", "faithfulness", "hallucination_rate", "verifier_revisions_per_run",
           "llm_calls_per_run", "tool_calls_per_run", "latency_p50_s", "latency_p95_s", "cost_per_run_usd", "errors"]

runs = [json.load(open(p, encoding="utf-8")) for p in sys.argv[1:]]
print("| metric | " + " | ".join(r["label"] for r in runs) + (" | delta (2nd - 1st) |" if len(runs) == 2 else " |"))
print("|---|" + "---|" * len(runs) + ("---|" if len(runs) == 2 else ""))
for m in METRICS:
    vals = [r["summary"].get(m) for r in runs]
    fmt = [("-" if v is None else (f"{v:.4f}" if isinstance(v, float) else str(v))) for v in vals]
    delta = ""
    if len(runs) == 2 and all(isinstance(v, (int, float)) and not isinstance(v, bool) for v in vals):
        delta = f" {vals[1] - vals[0]:+.4f} |"
    elif len(runs) == 2:
        delta = " |"
    print(f"| {m} | " + " | ".join(fmt) + " |" + delta)

print("\nPer-scenario route / answer:")
ids = [s["id"] for s in runs[0]["scenarios"]]
print("| scenario | " + " | ".join(r["label"] for r in runs) + " |")
print("|---|" + "---|" * len(runs))
for i in ids:
    cells = []
    for r in runs:
        s = next((x for x in r["scenarios"] if x["id"] == i), {})
        if "error" in s:
            cells.append("error")
            continue
        mark = "ok" if s.get("route_ok") else "ROUTE"
        if s.get("answer_ok") is False and s.get("route_ok"):
            mark = "ANSWER"
        cells.append(f"{mark} ({(s.get('route') or '')[:12]}, {s.get('latency_s')}s)")
    print(f"| {i} | " + " | ".join(cells) + " |")
