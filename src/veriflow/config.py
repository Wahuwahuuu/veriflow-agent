"""Application configuration with SecretStr protection for all credentials.

SECURITY RULE: Never print, log, echo, or serialize raw SecretStr values to disk.
"""

from __future__ import annotations

from functools import lru_cache
from pathlib import Path
from typing import Literal, Self

from pydantic import Field, SecretStr, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


class SandboxSettings(BaseSettings):
    """Only sandbox limits, without a dotenv file or provider credential fields."""

    # --- Sandbox Guardrails ---
    veriflow_sandbox_image: str = Field(default="veriflow-sandbox:py311")
    veriflow_sandbox_pool_size: int = Field(default=4, ge=1, le=32)
    veriflow_sandbox_timeout_sec: int = Field(default=15, ge=1, le=120)
    veriflow_sandbox_memory_limit: str = Field(default="512m")
    veriflow_sandbox_cpu_limit: float = Field(default=1.0, gt=0.1, le=8.0)
    veriflow_sandbox_pids_limit: int = Field(default=64, ge=16, le=512)


class StorageSettings(BaseSettings):
    """No dotenv or model secrets. An explicit service URL takes precedence."""

    # --- Runtime Mode & Backends ---
    veriflow_mode: Literal["local", "production"] = Field(default="local")
    veriflow_store_backend: Literal["auto", "sqlite", "postgres"] = Field(default="auto")
    veriflow_queue_backend: Literal["auto", "memory", "redis"] = Field(default="auto")
    veriflow_sandbox_backend: Literal["auto", "local", "docker"] = Field(default="auto")

    veriflow_pg_host_port: int = Field(default=5432, ge=1, le=65535)
    veriflow_redis_host_port: int = Field(default=6379, ge=1, le=65535)

    # --- Storage & Broker ---
    veriflow_sqlite_path: Path = Field(default=Path("data/veriflow.db"))
    veriflow_database_url: str = Field(
        default="postgresql://veriflow:veriflow@localhost:5432/veriflow"
    )
    veriflow_redis_url: str = Field(default="redis://localhost:6379/0")

    @model_validator(mode="after")
    def _compose_ports(self) -> Self:
        if "veriflow_database_url" not in self.model_fields_set:
            self.veriflow_database_url = self.veriflow_database_url.replace(
                "@localhost:5432/", f"@127.0.0.1:{self.veriflow_pg_host_port}/"
            )
        if "veriflow_redis_url" not in self.model_fields_set:
            self.veriflow_redis_url = f"redis://127.0.0.1:{self.veriflow_redis_host_port}/0"
        return self


class Settings(SandboxSettings, StorageSettings):
    """Typed runtime configuration loaded from env vars and optional `.env.local`."""

    model_config = SettingsConfigDict(
        env_file=".env.local",
        env_file_encoding="utf-8",
        extra="ignore",
        case_sensitive=False,
    )

    # --- Harness & Circuit Breaker Guardrails ---
    veriflow_max_steps: int = Field(default=4, ge=1, le=12)
    veriflow_max_tokens_per_task: int = Field(default=16000, ge=500)
    veriflow_max_cost_usd_per_task: float = Field(default=0.10, gt=0.0)
    veriflow_enable_thinking_on_repair: bool = Field(default=False)
    veriflow_log_level: str = Field(default="INFO")

    # --- Migrated API Credentials (STRICTLY SecretStr; never logged) ---
    dashscope_api_key: SecretStr | None = Field(default=None)
    openai_api_key: SecretStr | None = Field(default=None)
    openai_base_url: str = Field(default="https://dashscope.aliyuncs.com/compatible-mode/v1")
    openai_model: str = Field(default="qwen-plus")
    responses_model: str = Field(default="qwen-plus")
    embedding_model: str = Field(default="text-embedding-v4")

    rerank_api_key: SecretStr | None = Field(default=None)
    rerank_url: str = Field(default="")
    rerank_model: str = Field(default="qwen3-rerank")

    anthropic_api_key: SecretStr | None = Field(default=None)
    anthropic_base_url: str = Field(default="")
    anthropic_model: str = Field(default="qwen-plus")

    # --- Optional Auxiliary Models ---
    reasoning_model: str = Field(default="qwen-plus")
    judge_model: str = Field(default="qwen-max")
    fast_model: str = Field(default="qwen-flash")
    vl_model: str = Field(default="qwen3-vl-plus")

    @property
    def effective_store_backend(self) -> Literal["sqlite", "postgres"]:
        if self.veriflow_store_backend != "auto":
            return self.veriflow_store_backend
        return "postgres" if self.veriflow_mode == "production" else "sqlite"

    @property
    def effective_queue_backend(self) -> Literal["memory", "redis"]:
        if self.veriflow_queue_backend != "auto":
            return self.veriflow_queue_backend
        return "redis" if self.veriflow_mode == "production" else "memory"

    @property
    def effective_sandbox_backend(self) -> Literal["local", "docker"]:
        if self.veriflow_sandbox_backend != "auto":
            return self.veriflow_sandbox_backend
        return "docker" if self.veriflow_mode == "production" else "local"

    def resolve_openai_api_key(self) -> SecretStr | None:
        return self.openai_api_key or self.dashscope_api_key

    def resolve_rerank_api_key(self) -> SecretStr | None:
        return self.rerank_api_key or self.dashscope_api_key or self.openai_api_key

    def secret_values_for_redaction(self) -> list[str]:
        """Return non-empty secret strings solely for in-memory log redaction."""
        candidates = (
            self.dashscope_api_key,
            self.openai_api_key,
            self.rerank_api_key,
            self.anthropic_api_key,
        )
        return [c.get_secret_value() for c in candidates if c and c.get_secret_value()]

    def safe_public_summary(self) -> dict[str, object]:
        """Return non-sensitive config summary safe for `/health` and logs."""
        return {
            "mode": self.veriflow_mode,
            "store_backend": self.effective_store_backend,
            "queue_backend": self.effective_queue_backend,
            "sandbox_backend": self.effective_sandbox_backend,
            "openai_model": self.openai_model,
            "fast_model": self.fast_model,
            "judge_model": self.judge_model,
            "embedding_model": self.embedding_model,
            "rerank_model": self.rerank_model,
            "api_configured": {
                "openai_or_dashscope": self.resolve_openai_api_key() is not None,
                "rerank": self.resolve_rerank_api_key() is not None and bool(self.rerank_url),
                "anthropic": self.anthropic_api_key is not None,
            },
        }


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    return Settings()
