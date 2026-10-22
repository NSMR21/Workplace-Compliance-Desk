"""Load test (D6). Measures the COMPLETE run - submission to final result - not just the 202.

Run against the stub model (LLM_BASE_URL=http://llm-stub:8000/v1, the .env.example default):

    docker compose --profile loadtest run --rm --service-ports locust \
        -f locustfile.py --headless -u 20 -r 2 -t 3m --csv results/u20 --host http://api:8000

Each simulated user submits a run, polls every 0.5 s until it completes, then waits ``think_time``.
The custom request type "RUN complete_run" in Locust's statistics is the SLO quantity.

Caching: by default every question carries a unique suffix so the whole-run cache is bypassed and
the test measures the full agent path. Set LOCUST_REPEAT_QUESTIONS=1 to measure the cache's effect.
"""
from __future__ import annotations

import os
import random
import time
import uuid

from locust import HttpUser, LoadTestShape, between, events, task

QUESTIONS = [
    ("An employee engaged after 21 November 2025 on a written fixed-term contract of 18 months has completed the contract. Is gratuity payable?", "gratuity"),
    ("At what rate is gratuity calculated for each completed year of service?", "gratuity"),
    ("What is the maximum period of maternity benefit a woman employee is entitled to?", "maternity_benefit"),
    ("A woman employee already has two surviving children. For how long can she receive maternity benefit?", "maternity_benefit"),
    ("Within what time must a complaint of sexual harassment be made to the Internal Committee?", "workplace_harassment"),
    ("Within how many days must the Internal Committee complete its inquiry?", "workplace_harassment"),
    ("From what number of employees must an establishment provide a creche facility?", "maternity_benefit"),
    ("How is the amount of gratuity worked out for an employee on fixed term employment?", "gratuity"),
]
REPEAT = os.getenv("LOCUST_REPEAT_QUESTIONS", "0") == "1"
POLL_S = 0.5
RUN_TIMEOUT_S = 240


class DeskUser(HttpUser):
    wait_time = between(1, 3)

    def on_start(self):
        self.client_id = f"load-{uuid.uuid4().hex[:10]}"

    @task
    def complete_run(self):
        q, dom = random.choice(QUESTIONS)
        if not REPEAT:
            q = f"{q} (ref {uuid.uuid4().hex[:8]})"
        body = {"question": q, "domain_hint": dom}
        t0 = time.perf_counter()
        with self.client.post("/v1/advisories", json=body, headers={"X-Client-Id": self.client_id},
                              name="POST /v1/advisories", catch_response=True) as r:
            if r.status_code != 202:
                r.failure(f"submit {r.status_code}: {r.text[:120]}")
                self._fire(t0, ok=False, exc=f"submit {r.status_code}")
                return
            r.success()
            run_id = r.json()["run_id"]
        while True:
            s = self.client.get(f"/v1/advisories/{run_id}", name="GET /v1/advisories/{id}")
            if s.status_code == 200 and s.json()["status"] in ("completed", "failed"):
                st = s.json()
                ok = st["status"] == "completed" and not (st.get("result") or {}).get("degraded")
                self._fire(t0, ok=ok, exc=None if ok else "failed or degraded",
                           route=(st.get("result") or {}).get("route", "none"))
                return
            if time.perf_counter() - t0 > RUN_TIMEOUT_S:
                self._fire(t0, ok=False, exc="run timeout")
                return
            time.sleep(POLL_S)

    def _fire(self, t0, ok, exc=None, route="none"):
        events.request.fire(request_type="RUN", name="complete_run", response_time=(time.perf_counter() - t0) * 1000,
                            response_length=0, exception=None if ok else Exception(exc), context={"route": route})


if os.getenv("LOCUST_STEP", "0") == "1":
    # Defined only on request: Locust uses any LoadTestShape it finds and would ignore -u/-r.
    class StepLoad(LoadTestShape):
        """Add STEP_USERS users every STEP_S seconds up to MAX_USERS, to find the concurrency at
        which the p95 target fails."""

        def tick(self):
            step_users = int(os.getenv("STEP_USERS", "10"))
            step_s = int(os.getenv("STEP_S", "90"))
            max_users = int(os.getenv("MAX_USERS", "120"))
            t = self.get_run_time()
            if t > step_s * (max_users // step_users):
                return None
            return min(max_users, step_users * (int(t // step_s) + 1)), step_users
