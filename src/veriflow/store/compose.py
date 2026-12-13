"""Read-only Compose identity checks for integration tests and the SQL benchmark."""

from __future__ import annotations

import os
import subprocess
from urllib.parse import urlsplit

import psycopg
import redis

from veriflow.config import StorageSettings


def _compose(*args: str) -> str:
    allowed = (
        "PATH",
        "HOME",
        "DOCKER_HOST",
        "DOCKER_CONTEXT",
        "DOCKER_CONFIG",
        "COMPOSE_PROJECT_NAME",
        "VERIFLOW_PG_HOST_PORT",
        "VERIFLOW_REDIS_HOST_PORT",
    )
    env = {k: os.environ[k] for k in allowed if k in os.environ}
    return subprocess.check_output(
        ["docker", "compose", *args],
        text=True,
        timeout=15,
        env={**env, "COMPOSE_DISABLE_ENV_FILE": "1"},
    ).strip()


def verify_compose(*, check_redis: bool = True) -> StorageSettings:
    """Fail before DDL if a host port points to a different cluster or database."""
    cfg = StorageSettings()
    pg = urlsplit(cfg.veriflow_database_url)
    port = _compose("port", "postgres", "5432")
    if pg.hostname != "127.0.0.1" or port != f"127.0.0.1:{pg.port}" or pg.query:
        raise RuntimeError("PostgreSQL endpoint is not the Compose loopback binding")
    sql = "SELECT current_database() || '|' || system_identifier FROM pg_control_system()"
    expected = _compose(
        "exec",
        "-T",
        "postgres",
        "sh",
        "-c",
        'exec psql -XAt -v ON_ERROR_STOP=1 -U "$POSTGRES_USER" -d "$POSTGRES_DB" -c "$1"',
        "verify",
        sql,
    )
    with psycopg.connect(cfg.veriflow_database_url, connect_timeout=5) as conn:
        conn.read_only = True
        row = conn.execute(sql).fetchone()
        if not row or row[0] != expected:
            raise RuntimeError("Compose and client PostgreSQL identities differ")
    if check_redis:
        endpoint = urlsplit(cfg.veriflow_redis_url)
        binding = _compose("port", "redis", "6379")
        if (
            endpoint.hostname != "127.0.0.1"
            or binding != f"127.0.0.1:{endpoint.port}"
            or endpoint.query
        ):
            raise RuntimeError("Redis endpoint is not the Compose loopback binding")
        server = _compose("exec", "-T", "redis", "redis-cli", "INFO", "server")
        with redis.Redis.from_url(cfg.veriflow_redis_url, socket_timeout=5) as client:
            info = client.info("server")
            if f"run_id:{info['run_id']}" not in server.splitlines():
                raise RuntimeError("Compose and client Redis identities differ")
    return cfg
