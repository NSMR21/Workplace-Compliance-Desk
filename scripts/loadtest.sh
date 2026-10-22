#!/usr/bin/env bash
# Load-test matrix (D6, A7). Forces the stub model for its duration, so it measures this system,
# not a provider. Restore your provider afterwards with: docker compose up -d llm-gateway worker api
#   bash scripts/loadtest.sh            # default matrix
#   USERS="10 30" WORKERS="1 3" DURATION=2m bash scripts/loadtest.sh
#   CACHE=on REPEAT=1 USERS=20 WORKERS=1 bash scripts/loadtest.sh   # measure the caches (D7)
set -euo pipefail
export MSYS_NO_PATHCONV=1   # Git Bash on Windows would otherwise rewrite container paths
cd "$(dirname "$0")/.."
USERS=${USERS:-"5 10 20 40 60"}
WORKERS=${WORKERS:-"1 3"}
DURATION=${DURATION:-2m}
CACHE=${CACHE:-off}
REPEAT=${REPEAT:-0}
TAG=${TAG:-}
OUT=loadtest/results
mkdir -p "$OUT"
cache_flag=$([ "$CACHE" = on ] && echo true || echo false)
# load tests measure the full agent path (caches off unless CACHE=on), generous client limits
export LLM_BASE_URL=http://llm-stub:8000/v1 LLM_MODEL=stub-model LLM_API_KEY= \
       RUN_CACHE_ENABLED=$cache_flag LLM_CACHE_ENABLED=$cache_flag RETRIEVAL_CACHE_ENABLED=$cache_flag \
       RATE_LIMIT_PER_MINUTE=100000 RATE_LIMIT_BURST=100000 DAILY_RUN_BUDGET_PER_CLIENT=1000000 \
       LIVE_EVAL_SAMPLE_RATE=0
docker compose --profile loadtest build locust >/dev/null
for w in $WORKERS; do
  docker compose up -d --scale worker="$w" api worker llm-gateway retriever >/dev/null
  sleep 20
  for u in $USERS; do
    name="w${w}_u${u}${TAG}"
    echo "== $name (cache=$CACHE repeat=$REPEAT)"
    docker compose --profile loadtest run --rm -T -e LOCUST_REPEAT_QUESTIONS="$REPEAT" locust \
      -f locustfile.py --headless -u "$u" -r "$(( u < 10 ? u : 10 ))" -t "$DURATION" \
      --host http://api:8000 --only-summary > "$OUT/$name.log" 2>&1 || true
    # the summary table at the end of the log is the record (RPS, p50, p95 per request type)
    grep -E "complete_run" "$OUT/$name.log" | tail -2 || true
  done
done
