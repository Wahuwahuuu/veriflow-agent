# VeriFlow Agent — Repository Engineering Guidelines

Read this file together with `docs/ARCHITECTURE.md` and `docs/ROADMAP.md` before contributing.

## 1. Non-Negotiable Engineering Redlines

1. **Zero Secret Exposure**:
   - NEVER print, echo, log, commit, or copy any value from `.env.local` or `*_API_KEY` env vars.
   - Always keep credentials in `pydantic.SecretStr` (`src/veriflow/config.py`) and run commands via `scripts/with_env.sh`.
   - Never pass host `os.environ` into sandboxed code execution.
2. **Zero Benchmark / Test Leakage**:
   - `BenchmarkTask.hidden_test` MUST NEVER enter online generation, self-test, or repair prompts. It is strictly reserved for `StepPhase.BLIND_VERIFY`.
   - `DatasetSplit.HELD_OUT` tasks MUST NEVER be used for experience distillation, utility updates, prompt tuning, or regression-gate selection (`rsi/distiller.py` enforces this at runtime).
3. **Zero Framework Bloat**:
   - Do NOT introduce LangChain, LlamaIndex, AutoGen, CrewAI, or heavy frontend build pipelines (React/Next/Node).
   - Keep the codebase clean, pure Python 3.12, strongly typed, and concise so every module remains transparent and auditable.
4. **Preserve Protocol & Schema Contracts**:
   - `src/veriflow/protocols.py` and `src/veriflow/schemas.py` define the architectural seams between Harness/API and concrete backends (`DockerSandboxPool`, `PostgresStateStore`, `RedisTaskQueue`).
   - Do not break existing protocol signatures without updating all implementations and tests.
5. **Honest Empirical Reporting Only**:
   - Never fabricate benchmark numbers or cherry-pick runs. If an experiment (e.g., Naive Memory vs Gated RSI) shows flat or negative results on some slice, record the exact real numbers and analyze why.

## 2. Standard Verification Gate (Run Before Every Commit / PR)

```bash
make check          # ruff check + mypy src + pytest
make check-api      # live API probe (never prints keys)
make smoke          # end-to-end smoke run
```

## 3. Milestone Execution Guide

Follow `docs/ROADMAP.md` milestone by milestone (`M1` -> `M6`). Each milestone specifies exact target files, architectural invariants, verification commands, and Definition of Done.

- **M7 (`posttrain/`, optional)**: Strictly post-M6 extension for closed-loop `LoRA SFT -> On-policy DPO -> RLVR GRPO` on `BigCodeBench-Full \ Hard` (zero overlap with `BigCodeBench-Hard`). Keep all training scripts isolated under `posttrain/` so the core `src/veriflow/` service remains clean and lightweight.
