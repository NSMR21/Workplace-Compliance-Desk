"""Per-client rate limiting (D7) - a cost control as much as a capacity control: one client looping
against a multi-step agent can exhaust a model budget in minutes.

Two limits, both atomic in Redis so they hold across API replicas:
  * token bucket: RATE_LIMIT_PER_MINUTE sustained, RATE_LIMIT_BURST burst;
  * daily run budget per client (DAILY_RUN_BUDGET_PER_CLIENT).
Cache hits are not charged against the daily budget (they cost nothing).
"""
from __future__ import annotations

import time

TOKEN_BUCKET = """
local key = KEYS[1]
local rate = tonumber(ARGV[1])      -- tokens per second
local burst = tonumber(ARGV[2])
local now = tonumber(ARGV[3])
local b = redis.call('HMGET', key, 'tokens', 'ts')
local tokens = tonumber(b[1]) or burst
local ts = tonumber(b[2]) or now
tokens = math.min(burst, tokens + (now - ts) * rate)
local allowed = 0
local retry = 0
if tokens >= 1 then
  tokens = tokens - 1
  allowed = 1
else
  retry = (1 - tokens) / rate
end
redis.call('HSET', key, 'tokens', tokens, 'ts', now)
redis.call('EXPIRE', key, math.ceil(burst / rate) + 60)
return {allowed, tostring(retry)}
"""


class RateLimiter:
    def __init__(self, redis, per_minute: int, burst: int, daily_budget: int):
        self.r = redis
        self.rate = per_minute / 60.0
        self.burst = burst
        self.daily = daily_budget
        self._script = redis.register_script(TOKEN_BUCKET)

    async def check(self, client_id: str) -> tuple[bool, float, str]:
        allowed, retry = await self._script(keys=[f"rl:{client_id}"], args=[self.rate, self.burst, time.time()])
        if not int(allowed):
            return False, float(retry), "rate"
        used = int(await self.r.get(self._day_key(client_id)) or 0)
        if used >= self.daily:
            return False, 3600.0, "daily_budget"
        return True, 0.0, ""

    async def charge(self, client_id: str) -> None:
        k = self._day_key(client_id)
        pipe = self.r.pipeline()
        pipe.incr(k)
        pipe.expire(k, 90_000)
        await pipe.execute()

    @staticmethod
    def _day_key(client_id: str) -> str:
        return f"budget:{client_id}:{time.strftime('%Y%m%d', time.gmtime())}"
