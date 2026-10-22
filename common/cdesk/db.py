"""Postgres persistence: runs, per-step audit trail, quarantine, feedback, live quality scores.

``run_steps`` is what makes a run reconstructible from its id (D5): every tool call, query,
passage list, prompt version, per-step latency, token count, cost and the verification outcome
is one row.
"""
from __future__ import annotations

import json
import logging
from typing import Any

from psycopg.rows import dict_row
from psycopg_pool import AsyncConnectionPool

log = logging.getLogger(__name__)

SCHEMA = """
CREATE TABLE IF NOT EXISTS runs (
    run_id            TEXT PRIMARY KEY,
    status            TEXT NOT NULL,
    client_id         TEXT NOT NULL,
    correlation_id    TEXT NOT NULL,
    trace_id          TEXT,
    request           JSONB NOT NULL,
    request_hash      TEXT NOT NULL,
    result            JSONB,
    route             TEXT,
    error             TEXT,
    cache_hit         BOOLEAN NOT NULL DEFAULT FALSE,
    degraded          BOOLEAN NOT NULL DEFAULT FALSE,
    prompt_versions   JSONB,
    worker_id         TEXT,
    attempts          INT NOT NULL DEFAULT 0,
    steps             INT NOT NULL DEFAULT 0,
    tool_calls        INT NOT NULL DEFAULT 0,
    retries           INT NOT NULL DEFAULT 0,
    prompt_tokens     INT NOT NULL DEFAULT 0,
    completion_tokens INT NOT NULL DEFAULT 0,
    cost_usd          NUMERIC(14,8) NOT NULL DEFAULT 0,
    created_at        TIMESTAMPTZ NOT NULL DEFAULT now(),
    started_at        TIMESTAMPTZ,
    finished_at       TIMESTAMPTZ
);
CREATE INDEX IF NOT EXISTS runs_created_idx ON runs (created_at);
CREATE INDEX IF NOT EXISTS runs_hash_idx ON runs (request_hash);

CREATE TABLE IF NOT EXISTS run_steps (
    id                BIGSERIAL PRIMARY KEY,
    run_id            TEXT NOT NULL,
    agent             TEXT NOT NULL,
    step_type         TEXT NOT NULL,
    name              TEXT NOT NULL,
    status            TEXT NOT NULL DEFAULT 'ok',
    input             JSONB,
    output            JSONB,
    latency_ms        DOUBLE PRECISION,
    prompt_name       TEXT,
    prompt_version    TEXT,
    model             TEXT,
    prompt_tokens     INT NOT NULL DEFAULT 0,
    completion_tokens INT NOT NULL DEFAULT 0,
    cost_usd          NUMERIC(14,8) NOT NULL DEFAULT 0,
    created_at        TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS run_steps_run_idx ON run_steps (run_id, id);

CREATE TABLE IF NOT EXISTS quarantine (
    quarantine_id     TEXT PRIMARY KEY,
    received_at       TIMESTAMPTZ NOT NULL DEFAULT now(),
    client_id         TEXT,
    correlation_id    TEXT,
    reason            TEXT NOT NULL,
    errors            JSONB NOT NULL,
    payload           TEXT
);

CREATE TABLE IF NOT EXISTS feedback (
    id                BIGSERIAL PRIMARY KEY,
    run_id            TEXT NOT NULL REFERENCES runs(run_id),
    client_id         TEXT,
    satisfactory      BOOLEAN NOT NULL,
    reason_code       TEXT NOT NULL,
    comment           TEXT,
    created_at        TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE TABLE IF NOT EXISTS live_scores (
    id                BIGSERIAL PRIMARY KEY,
    run_id            TEXT NOT NULL,
    groundedness      DOUBLE PRECISION,
    context_relevance DOUBLE PRECISION,
    faithfulness      DOUBLE PRECISION,
    hallucination     BOOLEAN,
    details           JSONB,
    created_at        TIMESTAMPTZ NOT NULL DEFAULT now()
);
"""


class Database:
    def __init__(self, dsn: str, min_size: int = 1, max_size: int = 10):
        self.pool = AsyncConnectionPool(dsn, min_size=min_size, max_size=max_size, open=False,
                                        kwargs={"autocommit": True, "row_factory": dict_row})

    async def open(self, init_schema: bool = False) -> None:
        await self.pool.open(wait=True, timeout=60)
        if init_schema:
            async with self.pool.connection() as c:
                # serialise concurrent schema creation from several replicas
                await c.execute("SELECT pg_advisory_lock(424242)")
                try:
                    await c.execute(SCHEMA)
                finally:
                    await c.execute("SELECT pg_advisory_unlock(424242)")

    async def close(self) -> None:
        await self.pool.close()

    async def execute(self, sql: str, *args: Any) -> None:
        async with self.pool.connection() as c:
            await c.execute(sql, args)

    async def fetchone(self, sql: str, *args: Any) -> dict | None:
        async with self.pool.connection() as c:
            cur = await c.execute(sql, args)
            return await cur.fetchone()

    async def fetchall(self, sql: str, *args: Any) -> list[dict]:
        async with self.pool.connection() as c:
            cur = await c.execute(sql, args)
            return await cur.fetchall()

    async def ping(self) -> bool:
        try:
            await self.fetchone("SELECT 1 AS ok")
            return True
        except Exception:
            return False

    # ------------------------------------------------------------------ steps
    async def add_step(self, run_id: str, agent: str, step_type: str, name: str, *,
                       input: Any = None, output: Any = None, latency_ms: float | None = None,
                       status: str = "ok", prompt_name: str | None = None, prompt_version: str | None = None,
                       model: str | None = None, prompt_tokens: int = 0, completion_tokens: int = 0,
                       cost_usd: float = 0.0) -> None:
        try:
            await self.execute(
                """INSERT INTO run_steps (run_id, agent, step_type, name, status, input, output, latency_ms,
                   prompt_name, prompt_version, model, prompt_tokens, completion_tokens, cost_usd)
                   VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)""",
                run_id, agent, step_type, name, status, _j(input), _j(output), latency_ms,
                prompt_name, prompt_version, model, prompt_tokens, completion_tokens, cost_usd)
        except Exception:  # the audit trail must never take a run down
            log.exception("failed to persist step", extra={"step": name})


def _j(v: Any) -> str | None:
    if v is None:
        return None
    return json.dumps(v, default=str)[:200_000]
