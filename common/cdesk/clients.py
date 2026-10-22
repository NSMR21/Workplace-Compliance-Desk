"""HTTP clients for the LLM gateway and the retriever, used by the worker and the verifier.

Every call has a timeout and bounded retry (A5) and is recorded as a run step (D5, L5) with its
latency, prompt version, tokens and cost.
"""
from __future__ import annotations

import json
import logging
import re
import time
from typing import Any

import httpx

from cdesk.db import Database
from cdesk.logging import correlation_id_var
from cdesk.prompts import Prompt
from cdesk.resilience import RetryableError, retry_async

log = logging.getLogger(__name__)


class LLMUnavailable(Exception):
    """Gateway returned degraded/503: every provider failed or the circuit is open."""


class ToolError(Exception):
    pass


def parse_json_object(text: str) -> dict | None:
    """Models wrap JSON in prose or code fences; take the first balanced top-level object."""
    if not text:
        return None
    text = re.sub(r"^```(?:json)?|```$", "", text.strip(), flags=re.M).strip()
    try:
        v = json.loads(text)
        return v if isinstance(v, dict) else None
    except json.JSONDecodeError:
        pass
    start = text.find("{")
    while start != -1:
        depth, in_str, esc = 0, False, False
        for i in range(start, len(text)):
            ch = text[i]
            if in_str:
                esc = (ch == "\\") and not esc
                if ch == '"' and not esc:
                    in_str = False
                continue
            if ch == '"':
                in_str = True
            elif ch == "{":
                depth += 1
            elif ch == "}":
                depth -= 1
                if depth == 0:
                    try:
                        v = json.loads(text[start:i + 1])
                        return v if isinstance(v, dict) else None
                    except json.JSONDecodeError:
                        break
        start = text.find("{", start + 1)
    return None


def _headers(run_id: str) -> dict:
    return {"X-Correlation-ID": correlation_id_var.get(), "X-Run-ID": run_id}


class LLMClient:
    def __init__(self, http: httpx.AsyncClient, base_url: str, db: Database, timeout_s: float):
        self.http, self.base, self.db, self.timeout = http, base_url.rstrip("/"), db, timeout_s
        self.totals: dict[str, dict] = {}

    async def chat_json(self, prompt: Prompt, *, run_id: str, agent: str, step: str,
                        messages: list[dict] | None = None, **render) -> tuple[dict | None, dict]:
        msgs = messages if messages is not None else prompt.render(**render)
        body = {"messages": msgs, "prompt_name": prompt.name, "prompt_version": prompt.version,
                "temperature": prompt.temperature, "max_tokens": prompt.max_tokens, "json_mode": True}
        t0 = time.perf_counter()
        try:
            # The gateway already retries the provider; here we only retry transport failures to
            # the gateway itself, so retries do not multiply.
            async def call():
                try:
                    r = await self.http.post(f"{self.base}/v1/chat", json=body, headers=_headers(run_id),
                                             timeout=self.timeout)
                except (httpx.TimeoutException, httpx.TransportError) as e:
                    raise RetryableError(repr(e)) from e
                return r

            r = await retry_async(call, component="worker", operation="llm_gateway", attempts=2)
        except RetryableError as e:
            await self.db.add_step(run_id, agent, "llm", step, status="unavailable", output={"error": str(e)},
                                   latency_ms=(time.perf_counter() - t0) * 1000, prompt_name=prompt.name,
                                   prompt_version=prompt.version)
            raise LLMUnavailable(str(e)) from e
        latency = (time.perf_counter() - t0) * 1000
        if r.status_code == 503:
            await self.db.add_step(run_id, agent, "llm", step, status="unavailable", output=r.json(),
                                   latency_ms=latency, prompt_name=prompt.name, prompt_version=prompt.version)
            raise LLMUnavailable(json.dumps(r.json())[:300])
        if r.status_code >= 400:
            await self.db.add_step(run_id, agent, "llm", step, status="error", output={"body": r.text[:1000]},
                                   latency_ms=latency, prompt_name=prompt.name, prompt_version=prompt.version)
            raise LLMUnavailable(f"gateway HTTP {r.status_code}")
        data = r.json()
        parsed = parse_json_object(data["content"])
        meta = {"prompt_tokens": data["prompt_tokens"], "completion_tokens": data["completion_tokens"],
                "cost_usd": data["cost_usd"], "model": data["model"], "provider": data["provider"],
                "cache_hit": data.get("cache_hit", False), "attempts": data.get("attempts", 1),
                "latency_ms": latency}
        await self.db.add_step(run_id, agent, "llm", step, status="ok" if parsed is not None else "unparseable",
                               input={"messages": msgs[-2:] if len(msgs) > 2 else msgs},
                               output={"raw": data["content"][:6000], "parsed": parsed, "meta": meta},
                               latency_ms=latency, prompt_name=prompt.name, prompt_version=prompt.version,
                               model=data["model"], prompt_tokens=data["prompt_tokens"],
                               completion_tokens=data["completion_tokens"], cost_usd=data["cost_usd"])
        t = self.totals.setdefault(run_id, {"prompt_tokens": 0, "completion_tokens": 0, "cost_usd": 0.0,
                                            "llm_calls": 0, "retries": 0})
        t["prompt_tokens"] += data["prompt_tokens"]
        t["completion_tokens"] += data["completion_tokens"]
        t["cost_usd"] += data["cost_usd"]
        t["llm_calls"] += 1
        t["retries"] += max(0, data.get("attempts", 1) - 1)
        return parsed, meta


class RetrieverClient:
    def __init__(self, http: httpx.AsyncClient, base_url: str, timeout_s: float, attempts: int = 3,
                 base_delay: float = 0.3):
        self.http, self.base, self.timeout = http, base_url.rstrip("/"), timeout_s
        self.attempts, self.base_delay = attempts, base_delay

    async def _req(self, method: str, path: str, run_id: str, op: str, **kw) -> Any:
        async def call():
            try:
                r = await self.http.request(method, f"{self.base}{path}", headers=_headers(run_id),
                                            timeout=self.timeout, **kw)
            except (httpx.TimeoutException, httpx.TransportError) as e:
                raise RetryableError(repr(e)) from e
            if r.status_code >= 500:
                raise RetryableError(f"retriever HTTP {r.status_code}")
            return r

        r = await retry_async(call, component="retriever", operation=op, attempts=self.attempts,
                              base_delay=self.base_delay, timeout=self.timeout + 1)
        if r.status_code == 404:
            return {"not_found": True, **(r.json().get("detail") or {})}
        if r.status_code >= 400:
            raise ToolError(f"{op}: HTTP {r.status_code} {r.text[:300]}")
        return r.json()

    async def search(self, run_id: str, query: str, k: int = 6, include_repealed: bool = False,
                     doc_ids: list[str] | None = None, mode: str | None = None) -> dict:
        body = {"query": query, "k": k, "include_repealed": include_repealed}
        if doc_ids:
            body["doc_ids"] = doc_ids
        if mode:
            body["mode"] = mode
        return await self._req("POST", "/search", run_id, "search", json=body)

    async def clause(self, run_id: str, clause_id: str) -> dict:
        return await self._req("GET", f"/clause/{clause_id}", run_id, "clause")

    async def clauses(self, run_id: str, ids: list[str]) -> dict:
        return await self._req("POST", "/clauses", run_id, "clauses", json={"clause_ids": ids[:50]})

    async def related(self, run_id: str, ref: str) -> dict:
        return await self._req("GET", f"/related/{ref}", run_id, "related")

    async def status(self, run_id: str, ref: str) -> dict:
        return await self._req("GET", f"/status/{ref}", run_id, "status")
