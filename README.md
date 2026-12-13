# VeriFlow Agent

**Production-grade sandboxed coding-agent harness with step-level crash recovery, observability, and a regression-gated ReasoningBank RSI flywheel.**

## Why VeriFlow?

Most agent demos stop at a single-file script calling an LLM and `docker run`. VeriFlow is built around the 7 production engineering dimensions required for real coding-agent systems:

1. **Async Service & Real Middleware**: FastAPI API + standalone async Worker + PostgreSQL (`pgvector`) + Redis (`docker-compose.yml`), with a zero-daemon `local` mode (`SQLite WAL` + in-memory queue) for instant dev & CI.
2. **Hardened Sandbox Pool**: Non-root `Dockerfile.sandbox` (`--network=none`, `--read-only`, bounded `tmpfs`, CPU/Mem/PIDs caps, `--cap-drop=ALL`), pre-warmed container pool, and Orphan Reaper.
3. **Crash Recovery & Idempotency**: Explicit state machine (`PENDING -> RUNNING -> VERIFYING -> SUCCEEDED/FAILED/CIRCUIT_OPEN`), step-level checkpoints, and `UNIQUE(idempotency_key)` deduplication.
4. **Context & Security Guardrails**: Semantic traceback compression (preserving exception + user stack frames), unified diff compaction, `<untrusted_sandbox_output>` prompt-injection boundary isolation, and multi-layer circuit breakers.
5. **Observability & Benchmarks**: Structured JSON logs (`trace_id`/`run_id` + automatic secret redaction), Prometheus `/metrics`, zero-build read-only Trace Viewer (`/ui`), plus repeatable sandbox & SQL index benchmarks.
6. **Leakage-Free Eval & Gated RSI**: Deterministic 50/50 `BigCodeBench-Hard` `EVOLUTION` / `HELD_OUT` split, online self-test repair loop (strictly blind to `hidden_test`), Hybrid Retrieval (Lexical + `text-embedding-v4` + `qwen3-rerank`), and a 0-regression `RegressionGate`.
7. **Delivery Quality**: Pydantic v2 contracts, strict `mypy`, `ruff`, `pytest`, `Makefile`, and GitHub Actions CI.

## Quick Start (Local Zero-Daemon Mode)

```bash
cd veriflow-agent
make sync        # Install Python 3.12 env via uv
make check       # Run ruff + mypy + pytest
make check-api   # Probe migrated LLM / Embedding / Rerank APIs (never prints keys)
make smoke       # Run live end-to-end smoke evaluation
make serve       # Launch FastAPI + /metrics + /ui Trace Viewer on http://127.0.0.1:8000/ui
```

## Production Mode (OrbStack / Docker + PostgreSQL + Redis)

```bash
make infra-up        # Start PostgreSQL (pgvector) + Redis
make sandbox-build   # Build hardened veriflow-sandbox:py311 image
VERIFLOW_MODE=production make serve
VERIFLOW_MODE=production make worker
```

## Architecture & Roadmap

- System Architecture & Invariants: [`docs/ARCHITECTURE.md`](docs/ARCHITECTURE.md)
- Engineering Roadmap (M1–M7): [`docs/ROADMAP.md`](docs/ROADMAP.md)
- Repository Engineering Guidelines: [`AGENTS.md`](AGENTS.md)
