# VeriFlow Agent

[![VeriFlow CI](https://github.com/Wahuwahuuu/veriflow-agent/actions/workflows/ci.yml/badge.svg?branch=main)](https://github.com/Wahuwahuuu/veriflow-agent/actions/workflows/ci.yml)

VeriFlow is a Python harness for evaluating coding agents. It runs generated code in single-use Docker containers, recovers interrupted work from step checkpoints and tests whether lessons from past runs improve new solutions. A two-round regression gate decides which experience banks qualify for production.

**Release decision — keep `v0`.** A bank of 22 rules appeared to add one pass in the first evaluation round. The gain disappeared in round two. On 49 unseen BigCodeBench-Hard tasks, the rejected bank and the no-memory production harness agreed on every outcome. The bank cost 11.92% more.

[Quick start](#quick-start) · [Architecture](#architecture) · [Engineering measurements](#engineering-measurements) · [Blind evaluation](#blind-evaluation) · [Documentation](#documentation)

## Quick start

Run from the repository root with Python 3.12, [uv](https://docs.astral.sh/uv/) and GNU Make. The first sync needs package access or a populated cache. The examples assume a clean checkout.

### Local checks and an offline run

```sh
make sync
make check
uv run --no-sync veriflow smoke --offline
```

Expect two `SUCCEEDED` tasks and a `pass_rate` of `1.0`. The offline command uses a deterministic model fixture. It needs no account, dataset download or daemon. Run `make serve` in the same directory to inspect the saved SQLite traces at `/ui`. Use the local subprocess backend only for trusted fixtures.

`make check` runs Ruff, formatting checks, mypy and pytest. The development install skips two optional Parquet checks. PostgreSQL and Redis tests require explicit opt-in. Docker tests run when the daemon and image are available.

**`make smoke` and `make check-api` call live providers** and may incur charges.

### Production backends with Docker Compose

Use a Linux container runtime with Compose v2 and access to images and packages. If ports 5432 or 6379 are occupied, export `VERIFLOW_PG_HOST_PORT` and `VERIFLOW_REDIS_HOST_PORT` first. These checks use synthetic tasks and local model fixtures.

```sh
make sync-eval
make sandbox-build
make -j1 infra-up test-docker test-infra test-chaos test-rsi
```

Compose leaves PostgreSQL and Redis running on loopback. Run `VERIFLOW_REQUIRE_INFRA=1 VERIFLOW_REQUIRE_DOCKER=1 make check` for the full suite. Use `make infra-down` when finished.

To serve requests, configure a provider using [the example settings](.env.example). Start `VERIFLOW_MODE=production make serve` and `VERIFLOW_MODE=production make worker` in separate terminals with the same port settings. Set `execute_inline` to `false` in `POST /api/v1/runs` to dispatch through the worker. The default runs in the API process.

[Readiness](http://127.0.0.1:8000/ready) · [Trace Viewer](http://127.0.0.1:8000/ui) · [Prometheus metrics](http://127.0.0.1:8000/metrics)

## Architecture

```mermaid
flowchart TB
    accTitle: VeriFlow service and offline release gate
    accDescr: Inline and queued tasks share a runner. Public checks and official scoring use separate single-use containers. The offline gate controls memory versions in PostgreSQL.
    API["FastAPI · /api/v1/runs"] -->|enqueue| Redis["Redis Streams"]
    Redis -->|leased delivery| W["Worker"]
    API -->|inline| E["EvalRunner"]
    W --> E
    E --> H["HarnessEngine"]
    H -->|public inputs| L["Model client"]
    H -->|self-tests| Pool["Hardened Docker warm pool"]
    H -->|final candidate| V["blind_verify"]
    V -->|official scoring| Pool
    H -->|checkpoints| PG[("PostgreSQL + pgvector")]
    PG -.->|optional retrieval| E
    PG --> UI["Trace Viewer · /ui"]
    API --> M["Prometheus · /metrics"]
    Evo["EVOLUTION evidence"] --> Gate["Two-round regression gate"]
    Gate -->|version decision| PG
    classDef service fill:#e7f1fb,stroke:#4977a6,color:#0e3357
    classDef store fill:#eff0fb,stroke:#7971ae,color:#302858
    classDef execution fill:#e1f5ee,stroke:#347764,color:#123e35
    classDef audit fill:#fff1db,stroke:#ae742f,color:#643908
    class API,W,E,H,L,UI,M service
    class Redis,PG store
    class V,Pool execution
    class Evo,Gate audit
```

- **Recovery.** Redis Streams delivers work at least once. A database epoch fences stale writes. Each trace, usage update and task checkpoint commits together. A model request interrupted before commit can be charged again.
- **Isolation.** Four warm slots by default, one use per container, no network, a read-only root, bounded output and a writable `/tmp`. The pool replaces spent containers asynchronously.
- **Scoring.** The repair loop sees the public specification, its own tests and sanitized diagnostics. Only the final verifier opens an official suite. Experiments use isolated state and a separate SQLite budget ledger. The ordinary API cannot open the blind split.

## Engineering measurements

Measured on Linux x86-64 under WSL2. The [benchmark report](docs/BENCHMARKS.md) gives the hardware, timing boundaries, raw sandbox samples and query plans. The [experiment report](docs/EXPERIMENTS.md) covers retrieval and compression.

| Workload | Measured result | Interpretation |
| --- | --- | --- |
| Docker cold, 20 sequential | P50 **626.613 ms**, P99 653.217 ms | Local image, new container per request |
| Warm steady, 20 sequential | P50 **327.309 ms**, P99 342.610 ms | 47.77% lower median after waiting for refill outside the timer |
| Warm burst, 20 simultaneous, parallel refill | P50 **2,775.932 ms**, P99 5,130.507 ms | Four ready slots, 16 requests depended on replacements |
| Refill control, four alternating bursts | Parallel P99 5.235–5.241 s, serial 6.070–6.303 s | Same pool ceiling and workload, two bursts per strategy |
| PostgreSQL, 100,000 rows | Client P50 4.239 → 0.280 ms (**15.14×**), shared hits 950 → 24 (**−97.47%**) | Same ordered top 20, sequential scan → composite index scan |
| Worker recovery, 7/7 | Five real `SIGKILL` barriers, one renewal and one revocation | Zero repeated committed model calls, duplicate step keys or pending deliveries at close |
| Shadow retrieval, 49 queries | PostgreSQL P95 **19.55 ms**, `qwen3-rerank` P95 **293.53 ms** | Database time includes frozen bank checks |
| 185 failed public self-tests | 267,375 → 74,987 characters, **71.95%** saved | Includes the safety wrapper. The 136 diagnostics sent to repair saved 71.83% |

All final sandbox groups had zero failures and zero leaks. With 20 observations, nearest-rank P99 is the sample maximum. The burst and cold groups had different arrival patterns. Both PostgreSQL plans showed zero shared reads in `EXPLAIN (ANALYZE, BUFFERS)`. The hit reduction measures buffer visits on a warm workload. The compression figures measure characters. Billing uses provider token counts.

## Blind evaluation

The [reference gate](docs/DATASET_MANIFEST.md) verified 99 of 148 BigCodeBench-Hard programs in this image. One stayed in reserve. The frozen [manifest](data/bcb_hard_manifest.json) assigned **49 EVOLUTION tasks** to development and **49 disjoint HELD_OUT tasks** to a single four-arm evaluation. The 33 memory sources and 16 gate anchors came exclusively from EVOLUTION.

All arms used `qwen-plus`, temperature 0, Thinking off, no fallback and zero SDK retries. Each arm submitted one final candidate per task. Harness arms had at most three repairs. Two tasks could run concurrently. Request, token and estimated USD totals include retrieval. Solver P95 includes final scoring and excludes precomputed retrieval.

| HELD_OUT arm | Passed | Pass@1 | Gains / losses vs v0 | Calls | Tokens | Est. USD | Solver P95 |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| Zero-shot | **12/49** | **24.49%** | +1 / 0 | 49 | 33,646 | 0.028153 | 16.16 s |
| Harness v0 · production, no memory | 11/49 | 22.45% | baseline | 145 | 146,893 | 0.100523 | 64.23 s |
| Naive Memory · 33 raw observations | 11/49 | 22.45% | +1 / −1 | 140 | 148,218 | 0.098702 | 51.23 s |
| Shadow Rejected · 22 rules | 11/49 | 22.45% | 0 / 0 | 199 | 261,222 | 0.112506 | 59.60 s |

**Why the gate rejected the bank.** The candidate passed 5 of 16 anchors in round one against 4 for v0. The only gain occurred on a task that received no rule. Round two tied 4–4. The apparent +1 never repeated.

On the blind set, 23 of 49 tasks actually received shadow rules. Even in that subset the bank added no passes and lost none. It cost an estimated USD 0.011983 more across all 49 tasks. This supports keeping v0. One comparison cannot establish that the gate prevented a regression or measure its accuracy across candidates.

**The verifier bottleneck.** When the no-memory harness passed its own last self-test, it still failed official scoring in **24/33 cases (72.73%)** on EVOLUTION and **23/31 (74.19%)** on HELD_OUT. A passing self-test ends repair, so these failures give the agent no further feedback. Three v0 blind passes also followed a failing self-test. Independently sampled workflows cannot isolate the causal effect of a repair.

The rejected version remains `SHADOW_REJECTED_NOT_PROMOTED`. All 196 executions finished in one batch with 533 settled requests, 589,979 tokens and USD 0.339884 estimated cost. See [the complete six paired comparisons, usage ledger and frozen inputs](docs/EXPERIMENTS.md#paired-outcomes-and-the-gate-decision).

## Documentation

| Guide | What to look for |
| --- | --- |
| [Architecture](docs/ARCHITECTURE.md) | Routing, checkpoint recovery, scoring boundaries and budget settlement |
| [Benchmarks](docs/BENCHMARKS.md) | Docker timings, real process failures and PostgreSQL plans |
| [Dataset manifest](docs/DATASET_MANIFEST.md) | Pinned inputs, dependency funnel and deterministic 49/49 split |
| [Self-test investigation](docs/M2_SMOKE.md) | Why nine generated suites exercised a shadow implementation |
| [Experiments](docs/EXPERIMENTS.md) | Development baselines, gate decisions and the sealed comparison |
| [Roadmap](docs/ROADMAP.md) | Delivered milestones and the optional post-training extension |
| [Upstream contribution notes](docs/UPSTREAM_PR_NOTES.md) | Evidence, small reproducers and limits on upstream claims |
| [Contributor guidelines](AGENTS.md) | Engineering conventions, data access rules and verification requirements |
