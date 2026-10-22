"""Runtime configuration. Every environment-specific value is injected through the environment
(see .env.example); nothing here names a credential, an endpoint or a model."""
from __future__ import annotations

from functools import lru_cache

from pydantic import Field
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=None, extra="ignore", case_sensitive=False)

    service_name: str = "cdesk"
    log_level: str = "INFO"

    # Wiring between services (set in docker-compose.yml from .env)
    redis_url: str = Field(..., description="redis://host:port/db")
    database_url: str = Field(..., description="postgresql://user:pass@host:port/db")
    retriever_url: str = ""
    llm_gateway_url: str = ""
    verifier_url: str = ""
    otel_exporter_otlp_endpoint: str = ""
    jaeger_ui_url: str = "http://localhost:16686"  # only used to build links for humans

    # Agent loop bounds (A1)
    agent_max_steps: int = 14
    agent_max_tool_calls: int = 10
    agent_run_timeout_s: float = 120.0
    agent_max_revisions: int = 2
    worker_concurrency: int = 4

    # Timeouts / retries (A5)
    tool_timeout_s: float = 10.0
    llm_call_timeout_s: float = 45.0
    verifier_timeout_s: float = 90.0
    retry_max_attempts: int = 3
    retry_base_delay_s: float = 0.5

    # Queue
    stream_name: str = "runs"
    stream_group: str = "agent-workers"
    stream_claim_idle_ms: int = 180_000  # reclaim runs whose worker died mid-run

    # Caching and rate limiting (D7)
    run_cache_enabled: bool = True
    run_cache_ttl_s: int = 86_400
    rate_limit_per_minute: int = 20
    rate_limit_burst: int = 10
    daily_run_budget_per_client: int = 500

    # Live evaluation sampling (L6)
    live_eval_sample_rate: float = 0.25

    # Admin operations (fault injection, prompt override for eval)
    admin_token: str = ""

    # Callback delivery (A4): only these hosts may receive callbacks (SSRF guard)
    callback_allowed_hosts: str = ""

    # Prompt registry
    prompts_dir: str = "/app/prompts"
    prompt_versions: str = ""  # e.g. "draft=v2,verify=v1" - overrides the registry defaults


@lru_cache
def get_settings() -> Settings:
    return Settings()
