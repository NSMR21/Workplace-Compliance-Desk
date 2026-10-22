"""Timeouts, bounded retry with exponential backoff + jitter, and a circuit breaker (A5).

The breaker's state lives in Redis so every replica of the LLM gateway sees the same state:
one replica observing the provider fail opens the circuit for all of them, and the half-open
probe is a single shared token rather than one probe per replica.
"""
from __future__ import annotations

import asyncio
import logging
import random
import time
from typing import Awaitable, Callable, TypeVar

from prometheus_client import Counter, Gauge

log = logging.getLogger(__name__)
T = TypeVar("T")

RETRIES = Counter("cdesk_retries_total", "Retries performed", ["component", "operation"])
CALLS = Counter("cdesk_dependency_calls_total", "Calls to dependencies", ["component", "operation", "outcome"])
BREAKER_STATE = Gauge("cdesk_circuit_state", "Circuit breaker state (0 closed, 1 half-open, 2 open)", ["breaker"])
BREAKER_TRANSITIONS = Counter("cdesk_circuit_transitions_total", "Circuit transitions", ["breaker", "to_state"])


class RetryableError(Exception):
    """A failure worth retrying (timeout, 429, 5xx, connection reset)."""


class CircuitOpenError(Exception):
    pass


async def retry_async(fn: Callable[[], Awaitable[T]], *, component: str, operation: str,
                      attempts: int = 3, base_delay: float = 0.5, max_delay: float = 8.0,
                      timeout: float | None = None,
                      retry_on: tuple[type[BaseException], ...] = (RetryableError, asyncio.TimeoutError)) -> T:
    """Run ``fn`` with a per-attempt timeout; retry retryable failures with full-jitter backoff."""
    last: BaseException | None = None
    for attempt in range(1, attempts + 1):
        try:
            coro = fn()
            result = await (asyncio.wait_for(coro, timeout) if timeout else coro)
            CALLS.labels(component, operation, "ok").inc()
            return result
        except retry_on as e:  # type: ignore[misc]
            last = e
            CALLS.labels(component, operation, "retryable_error").inc()
            if attempt == attempts:
                break
            delay = min(max_delay, base_delay * 2 ** (attempt - 1))
            delay = random.uniform(0, delay)  # full jitter
            RETRIES.labels(component, operation).inc()
            log.warning("retrying", extra={"component": component, "operation": operation,
                                           "attempt": attempt, "delay_s": round(delay, 3), "error": repr(e)})
            await asyncio.sleep(delay)
        except Exception:
            CALLS.labels(component, operation, "error").inc()
            raise
    assert last is not None
    raise last


class CircuitBreaker:
    """Closed -> (N failures within window) -> Open -> (cooldown) -> Half-open -> probe -> Closed/Open."""

    def __init__(self, redis, name: str, failure_threshold: int = 5, window_s: int = 30, cooldown_s: int = 30):
        self.r = redis
        self.name = name
        self.threshold = failure_threshold
        self.window = window_s
        self.cooldown = cooldown_s
        self.k_state = f"cb:{name}:state"
        self.k_fail = f"cb:{name}:failures"
        self.k_opened = f"cb:{name}:opened_at"
        self.k_probe = f"cb:{name}:probe"

    async def state(self) -> str:
        st = (await self.r.get(self.k_state)) or "closed"
        if st == "open":
            opened = float(await self.r.get(self.k_opened) or 0)
            if time.time() - opened >= self.cooldown:
                st = "half_open"
                await self._set("half_open")
        BREAKER_STATE.labels(self.name).set({"closed": 0, "half_open": 1, "open": 2}[st])
        return st

    async def _set(self, st: str) -> None:
        prev = await self.r.getset(self.k_state, st)
        if prev != st:
            BREAKER_TRANSITIONS.labels(self.name, st).inc()
            log.warning("circuit transition", extra={"breaker": self.name, "from": prev or "closed", "to": st})
        if st == "open":
            await self.r.set(self.k_opened, time.time())
        BREAKER_STATE.labels(self.name).set({"closed": 0, "half_open": 1, "open": 2}[st])

    async def before_call(self) -> None:
        st = await self.state()
        if st == "open":
            raise CircuitOpenError(self.name)
        if st == "half_open":
            # exactly one probe at a time across all replicas
            got = await self.r.set(self.k_probe, "1", nx=True, ex=max(5, self.cooldown))
            if not got:
                raise CircuitOpenError(self.name)

    async def on_success(self) -> None:
        if (await self.r.get(self.k_state)) in ("half_open", "open"):
            await self._set("closed")
        await self.r.delete(self.k_fail, self.k_probe)

    async def on_failure(self) -> None:
        st = await self.r.get(self.k_state) or "closed"
        if st == "half_open":
            await self.r.delete(self.k_probe)
            await self._set("open")
            return
        now = time.time()
        pipe = self.r.pipeline()
        pipe.zadd(self.k_fail, {f"{now}:{random.random()}": now})
        pipe.zremrangebyscore(self.k_fail, 0, now - self.window)
        pipe.zcard(self.k_fail)
        pipe.expire(self.k_fail, self.window * 2)
        _, _, count, _ = await pipe.execute()
        if count >= self.threshold:
            await self._set("open")

    async def reset(self) -> None:
        await self.r.delete(self.k_fail, self.k_probe, self.k_opened)
        await self._set("closed")

    async def snapshot(self) -> dict:
        return {"name": self.name, "state": await self.state(),
                "recent_failures": await self.r.zcard(self.k_fail),
                "threshold": self.threshold, "window_s": self.window, "cooldown_s": self.cooldown}
