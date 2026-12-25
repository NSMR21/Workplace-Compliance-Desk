# Runbook

The two most likely failure modes, plus one common setup failure. For each: symptom, how to
confirm, how to recover.

Useful endpoints: API `:8080` (`/health`, `/v1/stats`), gateway `:8001` (`/admin/breakers`),
retriever `:8002` (`/health`, `/index/meta`), Grafana `:3000`, Prometheus `:9090`, Jaeger `:16686`.

---

## 1. Model provider unavailable or rate-limited (circuit open)

The most likely failure on a free tier: HTTP 429 rate limits, provider outages, an expired key.

**Symptom**
* Grafana *Circuit (0 closed, 2 open)* shows 2. *Escalation share* jumps towards 100 %.
* Results come back as `legal-counsel-review` with `degraded: true` and a basis starting
  "Degraded mode: model provider unavailable".
* Gateway logs show `provider failed` or `circuit transition ... to: open`.

**Confirm**
```bash
curl -s localhost:8001/admin/breakers -H "X-Admin-Token: $ADMIN_TOKEN"
docker compose logs llm-gateway --since 10m | grep -E "provider failed|circuit"
```
The error text tells the cause apart: `HTTP 429` is a rate limit, `HTTP 401/403` is a key problem
(those return 502 and are not retried), and `transport`/`timeout` is a provider outage or a
network problem. Also check that a fault injection isn't still active (`"faults": {"primary": "none"}`).

**Recover**
1. Rate limit: lower `LLM_MAX_CONCURRENCY` (and `WORKER_CONCURRENCY`) in `.env`, then
   `docker compose up -d llm-gateway worker`. Per-client limits (`RATE_LIMIT_PER_MINUTE`) cap
   the inflow.
2. Outage: configure `LLM_FALLBACK_*` (a second provider, or a local Ollama) and
   `docker compose up -d llm-gateway`. The breaker routes to the fallback automatically.
3. Bad key: fix `LLM_API_KEY`, then `docker compose up -d llm-gateway`.
4. After the cause is fixed, the breaker half-opens after `BREAKER_COOLDOWN_S` and closes on the
   first successful probe. To force it:
   `curl -X POST localhost:8001/admin/breakers/reset -H "X-Admin-Token: $ADMIN_TOKEN"`.
5. Clear a leftover demo fault:
   `curl -X POST localhost:8001/admin/fault -H "X-Admin-Token: $ADMIN_TOKEN" -H "Content-Type: application/json" -d '{"mode":"none"}'`.
6. Verify: `python scripts/demo.py valid` returns `degraded=False`.

Runs that were degraded during the incident are *not* retried automatically. They were returned
as escalations, which is the safe outcome. Callers can resubmit.

---

## 2. Queue backlog: runs stuck in `queued` / `running`, p95 above the SLO

**Symptom**
* Grafana *Queue → waiting* keeps growing. *End-to-end run latency p95* is above the 30 s line.
* The client polls and sees `queued` for a long time.
* `/v1/stats` shows `in_progress` rising.

**Confirm.** Is anyone consuming?
```bash
docker compose ps worker                     # running? restarting?
docker compose logs worker --since 5m | grep -E "run completed|run crashed|Traceback"
docker compose exec redis redis-cli XINFO GROUPS runs     # pending vs lag
curl -s localhost:8080/v1/stats
```
* `lag` grows and `pending` is flat: workers aren't reading. They have crashed or are wedged.
* `pending` is high and runs complete slowly: workers are saturated. Look at the per-step
  latency panel. If `research/llm` dominates, the model is the bottleneck. If `research/tool`
  dominates, the retriever is (check retriever CPU).

**Recover**
1. Crashed or wedged: `docker compose restart worker`. Messages left un-ACKed are reclaimed
   after `STREAM_CLAIM_IDLE_MS` (180 s) by any worker and re-run.
2. Saturated: `docker compose up -d --scale worker=3`. The scaling results in REPORT.md show the
   point where adding workers stops helping, because the model's concurrency becomes the limit.
   Raising workers beyond that only moves the queue into the gateway.
3. Retriever-bound: it is a single replica. Give it more CPU, or enable the retrieval cache
   (`RETRIEVAL_CACHE_ENABLED=true`).
4. If a run is poisoned (it crashes every worker), it closes after 3 deliveries as `failed`, which
   is not an answer. Find it with
   `docker compose exec postgres psql -U cdesk -c "select run_id, attempts, error from runs where attempts>1"`.

---

## 3. (Setup) Index missing or stale: `docker compose up` stops at `ingest`

**Symptom:** `service "ingest" didn't complete successfully`. The retriever never starts and the
API health shows `retriever: false`.

**Confirm:** `docker compose logs ingest | tail -30`. Typical causes are a dependency conflict in
the retriever image (see INC-002, INC-003), no internet on the first start (the embedding model
download), or a corpus file whose sha256 doesn't match `corpus/manifest.yaml`.

**Recover:** fix the cause, then `docker compose up -d --build`. Ingest is idempotent: an unchanged
corpus embeds 0 chunks. To re-embed one document:
`docker compose run --rm ingest python -m retriever.ingest reembed --doc PGA1972`, then
`curl -X POST localhost:8002/admin/reload -H "X-Admin-Token: $ADMIN_TOKEN"`.
Check freshness with `curl -s localhost:8002/index/meta` or the Grafana *Index age* tile.
