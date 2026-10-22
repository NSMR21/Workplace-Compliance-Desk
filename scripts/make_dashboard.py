"""Generate observability/grafana/dashboards/compliance-desk.json (keeps the dashboard reviewable as code).

    python scripts/make_dashboard.py
"""
import json
from pathlib import Path

SLO_P95_S = 30  # declared in docs/SLO.md before any measurement

panels = []
_y = 0


def row(title):
    global _y
    panels.append({"type": "row", "title": title, "gridPos": {"x": 0, "y": _y, "w": 24, "h": 1}, "collapsed": False})
    _y += 1


def ts(title, targets, x, w=8, h=8, unit="short", desc="", thresholds=None):
    p = {"type": "timeseries", "title": title, "description": desc, "datasource": {"type": "prometheus", "uid": "prometheus"},
         "gridPos": {"x": x, "y": _y, "w": w, "h": h},
         "fieldConfig": {"defaults": {"unit": unit, "custom": {"lineWidth": 2, "fillOpacity": 8}}, "overrides": []},
         "options": {"legend": {"displayMode": "list", "placement": "bottom"}, "tooltip": {"mode": "multi"}},
         "targets": [{"expr": e, "legendFormat": l, "refId": chr(65 + i)} for i, (e, l) in enumerate(targets)]}
    if thresholds:
        p["fieldConfig"]["defaults"]["thresholds"] = {"mode": "absolute", "steps": thresholds}
        p["fieldConfig"]["defaults"]["custom"]["thresholdsStyle"] = {"mode": "line"}
    panels.append(p)


def stat(title, expr, x, w=4, h=4, unit="short", legend=""):
    panels.append({"type": "stat", "title": title, "datasource": {"type": "prometheus", "uid": "prometheus"},
                   "gridPos": {"x": x, "y": _y, "w": w, "h": h},
                   "fieldConfig": {"defaults": {"unit": unit}, "overrides": []},
                   "options": {"reduceOptions": {"calcs": ["lastNotNull"]}, "colorMode": "value", "graphMode": "area"},
                   "targets": [{"expr": expr, "legendFormat": legend, "refId": "A"}]})


def nl(h=8):
    global _y
    _y += h


row("Service level (D5, D6)")
stat("Run p95 (5m) vs SLO 30s", 'histogram_quantile(0.95, sum by (le) (rate(run_e2e_latency_seconds_bucket[5m])))', 0, unit="s")
stat("Runs completed / s", "sum(rate(runs_total[1m]))", 4, unit="reqps")
stat("Availability (scrape up)", "avg(up{job=~\"api|worker|verifier|retriever|llm-gateway\"})", 8, unit="percentunit")
stat("API 5xx ratio", 'sum(rate(http_request_duration_seconds_count{status=~"5.."}[5m])) / clamp_min(sum(rate(http_request_duration_seconds_count[5m])),1e-9)', 12, unit="percentunit")
stat("Escalation share (5m)", 'sum(rate(runs_total{route="legal-counsel-review"}[5m])) / clamp_min(sum(rate(runs_total[5m])),1e-9)', 16, unit="percentunit")
stat("Circuit (0 closed, 2 open)", 'max(cdesk_circuit_state{breaker="llm-primary"})', 20)
nl(4)
ts("End-to-end run latency (submission -> result)", [
    ('histogram_quantile(0.50, sum by (le) (rate(run_e2e_latency_seconds_bucket[2m])))', "p50"),
    ('histogram_quantile(0.95, sum by (le) (rate(run_e2e_latency_seconds_bucket[2m])))', "p95"),
    ('histogram_quantile(0.95, sum by (le) (rate(run_queue_wait_seconds_bucket[2m])))', "p95 queue wait")],
   0, unit="s", thresholds=[{"color": "green", "value": None}, {"color": "red", "value": SLO_P95_S}])
ts("API latency by route", [
    ('histogram_quantile(0.50, sum by (le, route) (rate(http_request_duration_seconds_bucket[2m])))', "p50 {{route}}"),
    ('histogram_quantile(0.95, sum by (le, route) (rate(http_request_duration_seconds_bucket[2m])))', "p95 {{route}}")], 8, unit="s")
ts("Throughput and error rate", [
    ("sum by (outcome) (rate(submissions_total[1m]))", "submit {{outcome}}"),
    ("sum by (route) (rate(runs_total[1m]))", "done {{route}}"),
    ('sum(rate(http_request_duration_seconds_count{status=~"5.."}[1m]))', "API 5xx/s")], 16, unit="reqps")
nl()

row("Agents (A6)")
ts("Task success rate per agent", [
    ('sum by (agent) (rate(agent_tasks_total{outcome=~"success|completed"}[5m])) / clamp_min(sum by (agent) (rate(agent_tasks_total[5m])),1e-9)', "{{agent}}")],
   0, unit="percentunit")
ts("LLM steps and tool calls per run", [
    ("sum by (agent) (rate(agent_steps_per_run_sum[5m])) / clamp_min(sum by (agent) (rate(agent_steps_per_run_count[5m])),1e-9)", "steps {{agent}}"),
    ("sum by (agent) (rate(agent_tool_calls_per_run_sum[5m])) / clamp_min(sum by (agent) (rate(agent_tool_calls_per_run_count[5m])),1e-9)", "tools {{agent}}")], 8)
ts("Per-step latency p95", [
    ("histogram_quantile(0.95, sum by (le, agent, step_type) (rate(agent_step_latency_seconds_bucket[5m])))", "{{agent}}/{{step_type}}")], 16, unit="s")
nl()
ts("Retry rate", [("sum by (component, operation) (rate(cdesk_retries_total[5m]))", "{{component}}/{{operation}}"),
                  ("sum(rate(run_llm_retries_total[5m]))", "provider retries in runs")], 0, unit="ops")
ts("Container uptime", [("time() - process_start_time_seconds", "{{job}} {{instance}}")], 8, unit="s")
ts("Verifier verdicts and redeliveries", [("sum by (verdict) (rate(verifier_verdicts_total[5m]))", "{{verdict}}"),
                                         ("sum(rate(runs_redelivered_total[5m]))", "runs reclaimed")], 16, unit="ops")
nl()

row("Model, cost and caching (L5, D7, A5)")
ts("Tokens / s by prompt", [("sum by (prompt, kind) (rate(llm_tokens_total[5m]))", "{{prompt}} {{kind}}")], 0)
ts("Cost (USD at list price)", [("sum by (prompt) (increase(llm_cost_usd_total[1h]))", "{{prompt}} / h"),
                                ("sum(rate(run_cost_usd_total[15m])) / clamp_min(sum(rate(runs_total[15m])),1e-9) * 100", "cost per 100 runs")], 8, unit="currencyUSD")
ts("Cache hit ratio", [
    ('sum(rate(llm_cache_total{result="hit"}[5m])) / clamp_min(sum(rate(llm_cache_total[5m])),1e-9)', "LLM response"),
    ('sum by (cache) (rate(retriever_cache_total{result="hit"}[5m])) / clamp_min(sum by (cache) (rate(retriever_cache_total[5m])),1e-9)', "{{cache}}"),
    ('sum(rate(submissions_total{outcome="cache_hit"}[5m])) / clamp_min(sum(rate(submissions_total[5m])),1e-9)', "whole run")], 16, unit="percentunit")
nl()
ts("Circuit breaker and provider outcomes", [("max by (breaker) (cdesk_circuit_state)", "state {{breaker}}"),
                                             ("sum by (provider, outcome) (rate(llm_requests_total[1m]))", "{{provider}} {{outcome}}"),
                                             ("sum by (path) (rate(llm_fallback_total[1m]))", "fallback {{path}}")], 0, w=12)
ts("Provider latency p95", [("histogram_quantile(0.95, sum by (le, prompt) (rate(llm_latency_seconds_bucket[5m])))", "{{prompt}}")], 12, w=12, unit="s")
nl()

row("Queue and resources (A7, D5)")
ts("Queue", [("max(queue_lag_runs)", "waiting"), ("max(queue_pending_runs)", "in progress (unacked)"),
             ("sum(worker_inflight_runs)", "executing (all workers)")], 0)
ts("CPU per container (cores)", [("rate(process_cpu_seconds_total[1m])", "{{job}} {{instance}}"),
                                 ('sum by (name) (rate(container_cpu_usage_seconds_total{name!=""}[1m]))', "cadvisor {{name}}")], 8)
ts("Memory per container", [("process_resident_memory_bytes", "{{job}} {{instance}}"),
                            ("redis_memory_used_bytes", "redis"),
                            ('sum by (name) (container_memory_working_set_bytes{name!=""})', "cadvisor {{name}}")], 16, unit="bytes")
nl()

row("Quality, feedback, guardrails, data (L3, L4, L6, D1, D2)")
ts("Live quality (sampled runs)", [
    ("sum by (metric) (rate(live_quality_score_sum[30m])) / clamp_min(sum by (metric) (rate(live_quality_score_count[30m])),1e-9)", "{{metric}}"),
    ("sum(rate(live_hallucination_runs_total[30m])) / clamp_min(sum(rate(live_scored_runs_total[30m])),1e-9)", "hallucination rate")],
   0, unit="percentunit")
ts("Feedback", [("sum by (satisfactory) (increase(feedback_total[1h]))", "satisfactory={{satisfactory}}")], 8)
ts("Quarantine and guardrail blocks", [("sum by (reason) (increase(quarantine_total[15m]))", "quarantine {{reason}}"),
                                      ("sum by (guardrail, rule) (increase(guardrail_blocks_total[15m]))", "{{guardrail}} {{rule}}")], 16)
nl()
stat("Index age", "max(index_age_seconds)", 0, w=6, unit="s")
stat("Chunks in force", 'sum(index_chunks_total{status="in_force"})', 6, w=6)
stat("Chunks repealed", 'sum(index_chunks_total{status="repealed"})', 12, w=6)
stat("Embedding throughput (chunks/s)", "max(ingest_throughput_chunks_per_second)", 18, w=6)
nl(4)

dash = {"title": "Compliance Desk", "uid": "compliance-desk", "schemaVersion": 39, "version": 1, "editable": True,
        "time": {"from": "now-30m", "to": "now"}, "refresh": "10s", "tags": ["cdesk"], "panels": panels,
        "annotations": {"list": []}, "templating": {"list": []}}
for i, p in enumerate(panels, 1):
    p["id"] = i
out = Path(__file__).resolve().parents[1] / "observability/grafana/dashboards/compliance-desk.json"
out.write_text(json.dumps(dash, indent=1))
print(f"wrote {out} ({len(panels)} panels)")
