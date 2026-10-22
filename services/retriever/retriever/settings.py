from __future__ import annotations

from functools import lru_cache

from pydantic_settings import BaseSettings, SettingsConfigDict


class RetrieverSettings(BaseSettings):
    model_config = SettingsConfigDict(extra="ignore")

    corpus_dir: str = "/app/corpus"
    index_dir: str = "/data/index"
    collection: str = "statutes"
    embedding_model: str  # injected (D4); a sentence-transformers model name or local path
    embedding_device: str = "cpu"
    embedding_batch_size: int = 32
    retrieval_mode: str = "hybrid"  # hybrid | dense | bm25
    rrf_k: int = 60
    candidate_pool: int = 30
    redis_url: str = ""
    cache_ttl_s: int = 3600
    cache_enabled: bool = True
    otel_exporter_otlp_endpoint: str = ""
    log_level: str = "INFO"
    admin_token: str = ""


@lru_cache
def get_settings() -> RetrieverSettings:
    return RetrieverSettings()
