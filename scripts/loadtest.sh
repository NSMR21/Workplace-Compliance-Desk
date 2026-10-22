#!/usr/bin/env bash
# Load-test matrix (D6, A7). Forces the stub model for its duration, so it measures this system,
# not a provider. Restore your provider afterwards with: docker compose up -d llm-gateway worker api
#   bash scripts/loadtest.sh            # default matrix
#   USERS="10 30" WORKERS="1 3" DURATION=2m bash scripts/loadtest.sh
set -euo pipefail
cd "$(dirname "$0")/.."
USERS=${USERS:-"5 10 20 40 60"}
WORKERS=${WORKERS:-"1 3"}
DURATION=${DURATION:-3m}
OUT=loadtest/results
mkdir -p "$OUT"
# load tests measure the full agent path: caches off (see docs/SLO.md), generous client limits
export LLM_BASE_URL=http://llm-stub:8000/v1 LLM_MODEL=stub-model LLM_API_KEY= RUN_CACHE_ENABLED=false LLM_CACHE_ENABLED=false RATE_LIMIT_PER_MINUTE=100000 RATE_LIMIT_BURST=100000 \
       DAILY_RUN_BUDGET_PER_CLIENT=1000000 LIVE_EVAL_SAMPLE_RATE=0
docker compose --profile loadtest build locust >/dev/null
for w in $WORKERS; do
  docker compose up -d --scale worker="$w" api worker llm-gateway >/dev/null
  sleep 20
  for u in $USERS; do
    name="w${w}_u${u}"
    echo "== $name"
    docker compose --profile loadtest run --rm -T --name "locust_$name" locust -f locustfile.py --headless \
      -u "$u" -r "$(( u < 10 ? u : 10 ))" -t "$DURATION" --csv "/tmp/$name" --host http://api:8000 \
      --only-summary > "$OUT/$name.log" 2>&1 || true
    # the container is removed after the run; the summary in the log is the record
    grep -E "RUN +complete_run|Aggregated" "$OUT/$name.log" | tail -2 || true
  done
done
