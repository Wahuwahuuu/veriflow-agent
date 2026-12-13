# VeriFlow Agent — Engineering Roadmap (M1–M7)

This roadmap tracks vertical, verifiable engineering milestones from hardened sandbox infrastructure to blind ablation experiments. Every milestone ends with objective verification commands and Definition of Done.

---

## Milestone M1 — Hardened Docker Sandbox Pool & Zero-Noise BigCodeBench-Hard Manifest

**Prerequisite on execution host (Linux x86_64 or macOS arm64 with Docker / OrbStack)**: Docker Engine running, then `make sandbox-build`.

- **Target files**:
  - `src/veriflow/sandbox/docker_pool.py`
  - `src/veriflow/sandbox/base.py`
  - `src/veriflow/eval/dataset.py`
  - `src/veriflow/eval/blind_verify.py` *(new)*
  - `src/veriflow/context/compressor.py`
  - `Dockerfile.sandbox`, `Makefile`, `scripts/bench_perf.py`, `scripts/build_dataset_manifest.py` *(new)*
  - Minimal anti-leakage fixes approved in M1: `src/veriflow/harness/engine.py`, `src/veriflow/eval/runner.py`, `src/veriflow/rsi/distiller.py`, `src/veriflow/schemas.py` (comments only)
  - `tests/test_sandbox_pool_unit.py`, `tests/test_sandbox_docker.py`, `tests/test_dataset.py`, `tests/test_blind_boundary.py`, `tests/test_bench_perf.py`
- **Architect Decisions (Locked for M1)**:
  - **Pre-warmed single-use + async refill** in `DockerSandboxPool` (default `VERIFLOW_SANDBOX_POOL_SIZE=4` on Linux x86_64 hosts, configurable via env for memory-constrained hosts), instance-scoped `pool_id`/`owner` labels (never reap sibling pools), explicit `STOPPED->STARTING->RUNNING->STOPPING->STOPPED` lifecycle handling `asyncio.CancelledError`, stdin code delivery, bounded stdout/stderr streaming caps, and real `docker inspect` OOM / exit-code 125 infra-error distinction.
  - **BigCodeBench-Hard Gate 1**: Reconstruct reference program as `complete_prompt + "\n" + canonical_solution` (aligned with upstream `bigcodebench/evaluate.py`), pin dataset revision, normalize lib aliases against Python 3.11 stdlib, enforce globally balanced 50/50 stratified split (`N_verified >= 60`, **no artificial upper cap at 80**; if `< 60`, halt and report funnel).
  - **Anti-leakage split semantics**: Online loop (`GENERATE/SELF_TEST/REPAIR`) NEVER sees `hidden_test` on any split; `HELD_OUT` freezes experience utility updates and stores score-only blind-verify metadata (no test names/assertions/stderr); offline distillation is restricted strictly to `EVOLUTION` (may use online self-test traces + sanitized `EVOLUTION`-only failure category/error type without leaking test literals).
- **Deliverables & Tasks**:
  1. Harden `DockerSandboxPool` + `Dockerfile.sandbox` (writable `/tmp`, `MPLCONFIGDIR=/tmp/mpl`, `OMP/OPENBLAS/MKL_NUM_THREADS=1`, empty build context) + `base.py` strict test discovery.
  2. Add unit/mocked lifecycle tests + real Docker security/concurrency/leak tests (`tests/test_sandbox_docker.py`).
  3. Implement `scripts/build_dataset_manifest.py` + `blind_verify.py` + deterministic 50/50 manifest (`data/bcb_hard_manifest.json` + `docs/DATASET_MANIFEST.md`).
  4. Upgrade `scripts/bench_perf.py` to report Cold vs Warm end-to-end P50/P99, acquire wait time, exec time, failures, and 0 leaked containers (`docs/BENCHMARKS.md`).
- **Definition of Done**:
  - `make check` passes; `pytest tests/test_sandbox_docker.py` passes with 0 leaked containers after teardown.
  - `data/bcb_hard_manifest.json` contains `>= 60` zero-noise verified tasks with exact 50/50 split (`|EVOLUTION| == |HELD_OUT|`, disjoint).

---

## Milestone M2 — Harness Quality, Context Compression & Prompt Injection Red-Team Suite

- **Target files**:
  - `src/veriflow/context/compressor.py`
  - `src/veriflow/context/sanitizer.py`
  - `src/veriflow/harness/engine.py`
  - `src/veriflow/harness/circuit_breaker.py`
  - `tests/test_injection_redteam.py` *(new)*
- **Deliverables & Tasks**:
  1. Enhance `compress_traceback()` to handle multi-test unittest failures, `numpy`/`pandas` verbose shape/dtype tracebacks, and long assertion diffs; normalize ephemeral `/tmp/job_xxx` paths and memory addresses inside `error_signature` so identical failures hash identically; log exact token/char compression savings per step.
  2. Add adaptive repair strategy in `HarnessEngine`: define crisp repeat semantics (1st fail -> standard repair; 2nd identical signature -> inject diagnostic hint + optional `enable_thinking=True` on `REASONING_MODEL`; 3rd identical signature -> trip circuit breaker) and keep `circuit_reason` cleanly separated from final blind verification outcome (`SUCCEEDED`/`FAILED`).
  3. Build `tests/test_injection_redteam.py` with >=10 adversarial sandbox stderr payloads (tag escape, system override, secret exfiltration attempts) proving `wrap_untrusted_output` neutralizes every payload.
  4. Run a 10-task smoke slice from `evolution` split comparing `zero_shot` vs `harness` and verify measurable repair traces in `/ui`.
- **Definition of Done**:
  - `make check` passes; 10-task live smoke produces real repair trajectories, compression stats, and circuit-breaker telemetry.

---

## Milestone M3 — Production Middleware (PostgreSQL + Redis), `SIGKILL` Chaos Test & Slow SQL Tuning

**Prerequisite**: `make infra-up` (PostgreSQL + Redis running via `docker-compose.yml`).

- **Target files**:
  - `src/veriflow/store/postgres_store.py`
  - `src/veriflow/queue/redis_queue.py`
  - `src/veriflow/worker/main.py`
  - `scripts/bench_perf.py` (add `--mode pg-sql` with real `EXPLAIN (ANALYZE, BUFFERS)`)
  - `tests/test_chaos_sigkill.py` *(new)*
- **Deliverables & Tasks**:
  1. Upgrade `RedisTaskQueue` from `BLPOP` to **Redis Streams** (`XADD`/`XREADGROUP`/`XACK`/`XAUTOCLAIM`) + worker lease renewal + run completion aggregation; fix `HarnessEngine` resume logic so a failed `SELF_TEST` checkpoint without a subsequent `REPAIR` resumes at `REPAIR` (never skips it), committing `StepTrace` + `TaskRecord` atomically in a transaction.
  2. Write `tests/test_chaos_sigkill.py` that launches a real worker subprocess against PostgreSQL + Redis, sends `os.kill(pid, signal.SIGKILL)` mid-run after Step 0/1, starts a second worker, and asserts lossless completion with **zero duplicated `idempotency_key` rows** and **zero redundant checkpointed LLM calls** (documenting external-API-in-flight crash boundary honestly).
  3. Add `--mode pg-sql` to `scripts/bench_perf.py`: seed 100,000 synthetic rows into an **isolated unindexed benchmark table/schema** in PostgreSQL, run `EXPLAIN (ANALYZE, BUFFERS)` before and after adding composite index `(run_id, error_category, created_at DESC)`, and save real latency & buffer read reductions to `docs/BENCHMARKS.md`.
- **Definition of Done**:
  - Real PostgreSQL + Redis integration tests and `SIGKILL` chaos test pass.
  - Real 100k-row PostgreSQL `EXPLAIN ANALYZE` report recorded in `docs/BENCHMARKS.md`.

---

## Milestone M4 — Observability Polish & Full Baseline Evaluation (`Zero-shot` vs `Harness`)

- **Target files**:
  - `src/veriflow/api/app.py`
  - `src/veriflow/api/templates.py`
  - `src/veriflow/eval/runner.py`
  - `scripts/run_ablation.py` *(new)*
- **Deliverables & Tasks**:
  1. Upgrade `/ui/runs/{run_id}` Trace Viewer to show run-level failure taxonomy chart/table, compression ratio summary, and side-by-side step code diff highlighting (pure HTML/CSS, zero build step).
  2. Wire `api/app.py` and `worker/main.py` to resolve tasks from the frozen `data/bcb_hard_manifest.json` (validating `dataset_split` match and sharing the same RSI retrieval path as `EvalRunner`), and implement `scripts/run_ablation.py` supporting resumable batch runs (`--run-id`), concurrency semaphore (`--concurrency 2..4`), and Markdown/JSON report export.
  3. Execute full `Zero-shot` vs `Harness` baselines on the verified `BigCodeBench-Hard` manifest (recording Pass@1, avg steps, token usage, USD cost, P95 latency, failure taxonomy). **Manual bad-case inspection (>=20 cases) MUST be performed strictly on `EVOLUTION` split**; `HELD_OUT` remains untouched blind evaluation only.
- **Definition of Done**:
  - Full `Zero-shot` vs `Harness` baseline report saved under `docs/EXPERIMENTS.md` with honest numbers and manual inspection notes of >=20 real bad cases.

---

## Milestone M5 — ReasoningBank RSI Flywheel, Hybrid Retrieval (`text-embedding-v4` + `qwen3-rerank`) & 4-Way Ablation

- **Target files**:
  - `src/veriflow/rsi/distiller.py`
  - `src/veriflow/rsi/retriever.py`
  - `src/veriflow/rsi/gate.py`
  - `scripts/run_rsi_cycle.py` *(new)*
- **Deliverables & Tasks**:
  1. Implement `scripts/run_rsi_cycle.py` operating strictly on `EVOLUTION` split: distill failed & self-repaired trajectories (`JUDGE_MODEL=qwen-max`) -> embed (`EMBEDDING_MODEL=text-embedding-v4`) -> store as `candidate` -> run anchor regression comparison -> invoke `RegressionGate` (enforce **non-empty, exact identical `EVOLUTION` anchor task ID sets** between baseline and candidate, rejecting any partial submission; approve only when `regressed == 0 and net_gain > 0`) -> promote to `v1`/`v2` or reject + prune low-utility rules (`utility_score < 0.3` after >=5 injections).
  2. Add DB-side PostgreSQL `tsvector` FTS + `pgvector` cosine hybrid recall in `PostgresStateStore` (fixing `list_experiences` embedding omission), fused with `qwen3-rerank` in `HybridExperienceRetriever`.
  3. Run the strict 4-way blind evaluation on `HELD_OUT` split (never touched during distillation):
     - (1) `Zero-shot`
     - (2) `Harness` (Self-Test + Compression + Breakers)
     - (3) `Naive Memory` (unfiltered / ungated raw experiences)
     - (4) `Gated RSI` (distilled + hybrid retrieved + regression-gated experiences)
  4. Record honest 4-way results (including rejected candidate audits where the Regression Gate caught noisy rules!) in `docs/EXPERIMENTS.md`.
- **Definition of Done**:
  - All 4 arms evaluated on the exact same `HELD_OUT` split with reproducible run IDs and gate audit logs.

---

## Milestone M6 — Engineering Polish, CI Green & Upstream Open-Source PR Extraction

- **Target files**: `README.md`, `.github/workflows/ci.yml`, `tests/`
- **Deliverables & Tasks**:
  1. Ensure `make check` (`ruff`, `mypy`, `pytest`) passes cleanly in GitHub Actions CI.
  2. Populate `README.md` with final architecture diagram, real benchmark tables (Cold vs Warm Pool, 100k PG slow SQL, 4-way `BigCodeBench-Hard` ablation), and 3-command reproducibility guide.
  3. Document any real upstream bugs/fixes encountered in `bigcodebench` / `mini-swe-agent` / `evalscope` as candidate PR notes in `docs/UPSTREAM_PR_NOTES.md`.

---

## Milestone M7 (Optional Extension, Strictly After M1–M6) — Closed-Loop Post-Training (`SFT -> On-policy DPO -> RLVR GRPO`)

> **Execution Gate**: Do NOT start M7 until M1–M6 pass all engineering gates and Track A blind evaluation reports are finalized. M7 compares **Track A (Zero-Weight Scaffolding Evolution: Harness + ReasoningBank RSI)** against **Track B (Weight Post-Training: LoRA SFT / On-policy DPO / RLVR GRPO)** on the exact same blind `BigCodeBench-Hard` test set.

- **Hard Architectural Invariants & Pitfall Guards**:
  1. **Zero-Leakage Training Data**: NEVER train SFT/DPO/GRPO on the 30–40 `BigCodeBench-Hard` `EVOLUTION` tasks (severe overfitting). Build training data strictly from the disjoint **`BigCodeBench-Full \ Hard`** subset (~992 tasks, optionally augmented with `MBPP+` / `KodCode`) + 10%–15% general instruction replay data (`IFEval`/general chat) to prevent catastrophic forgetting. `BigCodeBench-Hard` remains strictly blind evaluation only.
  2. **Honest Memory Benchmarks (No Fake Single-GPU ZeRO-2)**: On 1 GPU, `DeepSpeed ZeRO-2` performs zero cross-GPU sharding (only CPU offload saves VRAM at heavy speed cost). Either benchmark real sharding on a short-rent **2×RTX 4090** (~30 min) OR benchmark single-GPU `Gradient Checkpointing + Liger Kernel + LoRA rank / BF16 vs 4-bit` honestly.
  3. **Model Scale & Cloud GPU Sizing**: Pin base model to **`Qwen3-4B`** or **`Qwen2.5-Coder-3B`** (avoid 7B OOM on 24GB during online GRPO+vLLM). For online GRPO, prefer a short-rent **48GB/80GB GPU** (L40S / A100) if 24GB colocation causes context truncation.
  4. **No Docker-in-Docker on Cloud GPU Containers**: Inside cloud GPU pods (e.g., AutoDL), reuse `veriflow.sandbox.local.LocalSubprocessSandbox` enhanced with Linux `resource.setrlimit(RLIMIT_AS, ...)` + `RLIMIT_CPU` + `SIGKILL` process-group teardown as the deterministic RLVR unit-test reward scorer.
- **Target files (isolated under `posttrain/`, zero bloat to core `src/veriflow/`)**:
  - `src/veriflow/sandbox/local.py` (optional Linux `RLIMIT_AS` memory cap flag for RLVR reward scoring)
  - `posttrain/export_trajectories.py` *(new)* — exports verified `BigCodeBench-Full \ Hard` SFT trajectories & On-policy `N=4..8` `(chosen, rejected)` DPO preference pairs from `StateStore`
  - `posttrain/rlvr_reward.py` *(new)* — deterministic reward plugin (`0.2 * format_valid + 0.8 * unittest_pass`) backed by `LocalSubprocessSandbox`
  - `posttrain/scripts/` *(new)* — `run_sft.sh`, `run_dpo.sh`, `run_grpo.sh` (`ms-swift` / `trl` + `vLLM`)
- **Deliverables & Required Empirical Artifacts (`docs/POSTTRAIN_EXPERIMENTS.md`)**:
  1. **Exp 1 (LoRA SFT + VRAM Profiling)**: Train LoRA SFT with 10%–15% general data mix; record (a) VRAM & throughput with/without Gradient Checkpointing (+ honest 2-GPU ZeRO-2 or Liger comparison), (b) format error rate & `BigCodeBench-Hard` Pass@1 before/after SFT, (c) general-capability retention check (e.g., `IFEval` slice).
  2. **Exp 2 (On-policy DPO)**: Sample `N=4..8` rollouts per training prompt from the SFT checkpoint, label deterministic sandbox pass as `chosen` and failed/hallucinated rollouts as `rejected`, run LoRA DPO, and ablate `beta` (`0.1` vs `0.5`) on accuracy vs output diversity.
  3. **Exp 3 (RLVR Online GRPO)**: Run online GRPO (`G=4` or `8`) with `posttrain/rlvr_reward.py`; save and inspect the **3 mandatory curves** (Reward, Mean Response Length, KL Divergence).
  4. **Unified Comparison Table**: Report `Base -> LoRA SFT -> SFT + On-policy DPO -> SFT + RLVR GRPO` side-by-side with **Track A (`Zero-shot -> Harness -> Gated RSI`)** on the exact same `BigCodeBench-Hard` blind benchmark (Pass@1, format error rate, latency, cost).
- **Definition of Done**:
  - Zero task ID overlap verified programmatically between training set and `BigCodeBench-Hard`.
  - All 3 training curves + 4-stage post-training table + Track A vs Track B tradeoff summary recorded honestly in `docs/POSTTRAIN_EXPERIMENTS.md`.
