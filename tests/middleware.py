"""Opt-in integration fixtures. Only private schemas and keys are removed."""

import os
import uuid
from dataclasses import dataclass, field
from pathlib import Path

import psycopg
import pytest
import redis
from psycopg import sql
from psycopg.conninfo import make_conninfo

from veriflow.config import StorageSettings
from veriflow.store.compose import verify_compose

LIVE = os.getenv("VERIFLOW_REQUIRE_INFRA") == "1"
SCHEMA = Path(__file__).resolve().parents[1] / "sql" / "schema.sql"


@dataclass(frozen=True)
class Middleware:
    cfg: StorageSettings = field(repr=False)
    schema: str

    @property
    def dsn(self):
        return make_conninfo(
            self.cfg.veriflow_database_url, options=f"-csearch_path={self.schema},public"
        )

    def queue_key(self):
        return f"{self.schema}:{uuid.uuid4().hex}"


@pytest.fixture(scope="session")
def infra():
    if not LIVE:
        pytest.skip("Run make test-infra or make test-chaos with Compose services")
    cfg = verify_compose()
    env = Middleware(cfg, "vf_test_" + uuid.uuid4().hex)
    name = sql.Identifier(env.schema)
    with psycopg.connect(cfg.veriflow_database_url) as conn:
        conn.execute(sql.SQL("CREATE SCHEMA {}").format(name))
        conn.execute(sql.SQL("SET LOCAL search_path TO {}, public").format(name))
        conn.execute(SCHEMA.read_text())
        assert conn.execute("SELECT current_schema()").fetchone()[0] == env.schema
        assert (
            conn.execute(
                "SELECT count(*) FROM pg_tables WHERE schemaname=%s AND tablename IN ('runs','tasks','step_traces')",
                (env.schema,),
            ).fetchone()[0]
            == 3
        )
    with redis.Redis.from_url(cfg.veriflow_redis_url) as client:
        version = client.info("server")["redis_version"]
        print(
            f"Verified Compose PG@{cfg.veriflow_pg_host_port} and Redis {version}@{cfg.veriflow_redis_host_port}"
        )
    try:
        yield env
    finally:
        with psycopg.connect(cfg.veriflow_database_url) as conn:
            conn.execute(sql.SQL("DROP SCHEMA {} CASCADE").format(name))
        with redis.Redis.from_url(cfg.veriflow_redis_url) as client:
            keys = list(client.scan_iter(match=f"{env.schema}:*"))
            if keys:
                client.delete(*keys)
