# VeriFlow Agent — System Architecture

**VeriFlow Agent** is a production-grade sandboxed coding-agent harness, evaluation engine, and regression-gated self-improvement (ReasoningBank RSI) platform built in clean, typed Python 3.12.

## 1. High-Level Architecture

```mermaid
flowchart LR
    Client["CLI / HTTP Client"] --> API["FastAPI Async API\n/api/v1/runs | /metrics | /ui"]
    API --> Queue["TaskQueue\n(Redis Prod / Memory Dev)"]
    Queue --> Worker["Standalone Async Worker\n(Lease Lock + SIGTERM)"]
    Worker --> Harness["HarnessEngine State Machine\n(Checkpoint + Idempotency + Breakers)"]
    Harness --> LLM["LLM / Embedding / Rerank\n(qwen-plus / qwen-flash / text-embedding-v4 / qwen3-rerank)"]
    Harness --> Context["Context Layer\n(Traceback Compressor + Injection Sanitizer)"]
    Harness --> Sandbox["SandboxBackend\n(Hardened Docker Warm Pool + Reaper)"]
    Harness --> Store["StateStore\n(PostgreSQL + pgvector Prod / SQLite WAL Dev)"]
    Store --> RSI["ReasoningBank RSI Flywheel\n(Evolution-Only Distiller + Hybrid Retriever + Regression Gate)"]
    RSI --> Store
```

## 2. Explicit Task State Machine & Anti-Leakage Boundary

```mermaid
stateDiagram-v2
    [*] --> PENDING
    PENDING --> RUNNING: Acquire lease & restore step checkpoints
    RUNNING --> RUNNING: Self-Test -> Compress -> Sanitize -> Repair (steps 1..K)
    RUNNING --> CIRCUIT_OPEN: Budget exceeded / Repeated error / No-op diff
    RUNNING --> VERIFYING: Self-test passed OR max_steps reached
    CIRCUIT_OPEN --> VERIFYING: Evaluate best checkpoint blindly
    VERIFYING --> SUCCEEDED: Hidden unittest passed
    VERIFYING --> FAILED: Hidden unittest failed
```

### Anti-Leakage Contract
- **Online Solving (`GENERATE` -> `SELF_TEST` -> `REPAIR`)**: Only receives `instruct_prompt` (plus retrieved ReasoningBank lessons in RSI modes). Generates its own smoke `unittest` and debugs purely against sandbox tracebacks. **Never sees `hidden_test`.**
- **Blind Final Scoring (`BLIND_VERIFY`)**: Executes the final code snapshot against `hidden_test` once inside the isolated sandbox to measure objective `Pass@1`.
- **Dataset Split**: `BigCodeBench-Hard` tasks verified with zero environment noise (`canonical_solution` green in `Dockerfile.sandbox`) are deterministically stratified 50/50 by primary library into `EVOLUTION` (flywheel distillation + anchor gate) and `HELD_OUT` (strictly read-only blind evaluation).

## 3. Seven Production Engineering Dimensions

| Dimension | Concrete Implementation in This Repo |
| :--- | :--- |
| **1. Async Service & Real Middleware** | `api/app.py` (FastAPI), `worker/main.py`, `docker-compose.yml` (`pgvector/pgvector:pg16` + `redis:7-alpine`), `store/postgres_store.py`, `queue/redis_queue.py` |
| **2. Hardened Sandbox Pool** | `Dockerfile.sandbox` (non-root, 10 core libs), `sandbox/docker_pool.py` (`--network=none`, `--read-only`, `tmpfs`, CPU/Mem/PIDs caps, `--cap-drop=ALL`, Warm Pool + Orphan Reaper) |
| **3. Crash Recovery & Idempotency** | `harness/engine.py` Step-Level Checkpoint restore + `UNIQUE(idempotency_key)` (`sha256(run_id|task_id|step_idx|phase|payload_hash)`) + Redis Lua lease locks |
| **4. Context & Safety Guardrails** | `context/compressor.py` (semantic traceback frame extraction + unified diff compaction), `context/sanitizer.py` (`<untrusted_sandbox_output>` breakout escaping + injection detector), `harness/circuit_breaker.py` |
| **5. Observability & Perf Benchmarks** | `observability/logging.py` (JSON + `trace_id`/`run_id` + automatic secret redaction), `observability/metrics.py` (Prometheus `/metrics`), `api/templates.py` (`/ui` Trace Viewer), `scripts/bench_perf.py` |
| **6. Rigorous Eval & Gated RSI** | `eval/dataset.py`, `eval/runner.py`, `rsi/distiller.py` (Evolution-only), `rsi/retriever.py` (Lexical + `text-embedding-v4` + `qwen3-rerank` + utility score), `rsi/gate.py` (0-regression promotion gate) |
| **7. Delivery Hygiene** | `pyproject.toml`, `ruff`, `mypy`, `pytest` (unit + integration + crash-recovery), `Makefile`, `.github/workflows/ci.yml` |

## 4. Dual-Mode Dependency Injection (`local` vs `production`)

`src/veriflow/runtime.py` selects backends solely via `Settings`:
- `VERIFLOW_MODE=local` (default for zero-daemon local dev & GitHub CI): `SQLiteStateStore (WAL)` + `InMemoryTaskQueue` + `LocalSubprocessSandbox (scrubbed env)`.
- `VERIFLOW_MODE=production` (when OrbStack / Docker is running with `make infra-up && make sandbox-build`): `PostgresStateStore` + `RedisTaskQueue` + `DockerSandboxPool`.
