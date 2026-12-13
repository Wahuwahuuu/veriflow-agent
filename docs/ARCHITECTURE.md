# How VeriFlow executes and evaluates code

A run fixes the task IDs and execution policy. Each task has its own recovery position. If a worker dies after recording a failed public self-test, the replacement worker must decide whether to repair that failure before doing any more work. Only the final candidate reaches the official verifier.

## Runtime and entry points

[Settings](../src/veriflow/config.py) and [runtime construction](../src/veriflow/runtime.py) select defaults for each backend. Explicit backend settings and injected test doubles can override them.

| Mode | State | Delivery | Execution |
| --- | --- | --- | --- |
| `local` | SQLite WAL | Process-local memory queue | Subprocess with a scrubbed environment, for trusted fixtures |
| `production` | PostgreSQL 16 with pgvector | Redis 7 Streams | Single-use Docker containers |
| Controlled evaluation | Isolated experiment state and a separate SQLite budget ledger | Bounded in-process scheduling | Frozen Docker image for live measurements |

The service runs on Python 3.12. The [sandbox image](../Dockerfile.sandbox) uses Python 3.11. [Compose](../docker-compose.yml) manages PostgreSQL and Redis on loopback. The API and worker run as separate processes. A standalone worker requires a configured model provider and a shared queue. Two local processes cannot share the memory queue.

```mermaid
flowchart TB
    accTitle: Service dispatch and checkpoint flow
    accDescr: The API records a plan before dispatch. A worker supplies a lease epoch. Inline and queued execution share the runner, harness and official verifier.
    API["FastAPI"] -->|validate IDs and store plan| DB[("Run and task store")]
    API -->|execute_inline = false| Stream["Redis Streams"]
    Stream -->|reserve| Worker["Worker + heartbeat"]
    API -->|default inline| Runner["EvalRunner"]
    Worker -->|epoch| Runner
    Runner -->|validated task| Engine["HarnessEngine"]
    Engine -->|checkpoint| DB
    Engine -->|public inputs| LLM["Model client"]
    Engine -->|generated tests| Pool["Docker warm pool"]
    Engine -->|final candidate| Blind["blind_verify"]
    Blind -->|official tests| Pool
    classDef service fill:#e7f1fb,stroke:#4977a6,color:#0e3357
    classDef store fill:#eff0fb,stroke:#7971ae,color:#302858
    classDef execution fill:#e1f5ee,stroke:#347764,color:#123e35
    class API,Worker,Runner,Engine,LLM service
    class DB,Stream store
    class Blind,Pool execution
```

### Creating a run

1. [FastAPI](../src/veriflow/api/app.py) rate-limits `POST /api/v1/runs` and validates the requested mode, split and IDs. It persists the selected IDs in `runs.config_json.task_ids` with the dispatch policy. The response is HTTP 202 for accepted work.
2. The default `execute_inline=true` schedules a background batch in the API process. With `false`, the API publishes routing metadata with a dispatch key per run and task. No suite, prompt or solution travels through Redis.
3. The [worker](../src/veriflow/worker/main.py) loads the persisted run and resolves the selected task. Both service paths use [EvalRunner.execute_one](../src/veriflow/eval/runner.py). It checks task membership, frozen benchmark identity and model consistency. Terminal redelivery returns before retrieval and generation.
4. API startup reconciles unfinished queued runs against their complete ID lists. An interrupted SQL-to-Redis publication may need that startup pass. Inline runs are excluded. There is no atomic commit across the database and Redis.

## Task state and phase recovery

```mermaid
stateDiagram-v2
    accTitle: Persisted task states
    accDescr: A circuit stop still leads to verification. Only the official score determines success or failure.
    [*] --> PENDING
    PENDING --> RUNNING : begin execution
    RUNNING --> RUNNING : online steps
    RUNNING --> VERIFYING : finish online work
    VERIFYING --> SUCCEEDED : blind pass
    VERIFYING --> FAILED : blind failure
    SUCCEEDED --> [*]
    FAILED --> [*]
```

Task status is distinct from step phase and run status. The [engine](../src/veriflow/harness/engine.py) records a circuit stop in `circuit_reason` and still enters `VERIFYING`. The compatibility enum contains `CIRCUIT_OPEN`. This engine uses `SUCCEEDED` or `FAILED` for a scored task. The blind outcome determines its final failure category.

| Latest committed evidence | Next action |
| --- | --- |
| No generation | Generate a candidate at step 0 |
| Generated candidate in Zero-shot mode | Enter blind verification |
| Candidate without a generated suite in a harness mode | Generate black-box tests from the public specification at step 0 |
| Valid suite or a committed repair at step *i* | Execute the suite against the current candidate at step *i + 1* |
| Failed execution *i*, no repair *i* | Restore that failure, apply the stop checks, then repair at *i* if permitted |
| Passing check, invalid suite, exhausted repair allowance or circuit stop | Verify the last candidate without another repair |
| `VERIFYING` or a matching legacy blind trace | Continue scoring or reuse the recorded score |
| Terminal task redelivered | Recheck completion and acknowledge without another model request |

Step 0 creates the candidate and suite. It never increments the repeated-failure count. The [breaker](../src/veriflow/harness/circuit_breaker.py) counts consecutive nonempty signatures of failed executions. A different signature starts a new streak and an empty signature breaks it. On recovery only failures with a committed repair seed the history. The outstanding failure is evaluated once.

The first failure normally gets a repair. The second consecutive match gets a diagnostic hint and can select the reasoning model, even after an unchanged edit. The third trips the repeated-signature guard. A no-op can otherwise stop repair. The engine checks the breaker before the step limit. At `max_steps=4` a valid suite can run four times with up to three repairs. The controlled baselines used the same model for ordinary and enhanced repairs with Thinking disabled.

## Delivery, fencing and checkpoints

The [protocols](../src/veriflow/protocols.py) add `ReliableTaskQueue` and `CheckpointStore` as capability interfaces. The memory queue and SQLite store support the same recovery contracts in local tests.

| Stage | Enforced condition |
| --- | --- |
| Publish | [RedisTaskQueue](../src/veriflow/queue/redis_queue.py) creates the `workers` group with `MKSTREAM` on `veriflow:jobs:stream:v1`. Lua pairs `XADD` with a dispatch key and reuses a still-present message. |
| Reserve | Each poll tries one bounded `XAUTOCLAIM` scan, retains the returned cursor and handles Redis 7 deleted IDs. If nothing is claimed, `XREADGROUP` reads a new message. The pending owner must match before a token with a TTL can be acquired. |
| Claim | [Checkpoint transactions](../src/veriflow/store/checkpoints.py) lock the run and task, recheck Redis ownership after waiting for the locks, then increment `tasks.lease_epoch`. Inline writes use epoch zero. |
| Renew | The default worker lease is 120 s. The heartbeat runs every third of the TTL. A Lua check verifies owner and token, resets pending idle time with `XCLAIM ... IDLE 0 JUSTID` and extends the lease. A loss, timeout or transport failure cancels the current coroutine. |
| Commit | A transaction checks the epoch, inserts the step and updates the task snapshot and cumulative usage. After takeover the previous epoch cannot write. Recovery adds active time since resumption to the prior checkpoint and excludes downtime. |
| Finish and ACK | Run completion requires exactly the expected IDs, each with a terminal state and score, under the run lock. The worker checks the epoch again. Redis checks pending owner and token before `XACK`, message deletion and lease cleanup. |

The [SQL schema](../sql/schema.sql) has uniqueness constraints for both `idempotency_key` and `(run_id, task_id, step_idx, phase)`. The key incorporates a payload hash. A matching replay returns the stored record without adding usage. Conflicting payloads or slots raise `CheckpointConflict`. SQLite uses serialized `BEGIN IMMEDIATE` transactions where PostgreSQL uses row locks.

**Recovery guarantee.** Delivery is at least once. A committed model step survives a process death. If a provider serves a request and the worker dies before committing the response, a replacement can send another request. The database cannot deduplicate a charge it never observed. A crash after terminal commit but before ACK only needs completion checks and acknowledgement. [Five real kills and two lease controls](BENCHMARKS.md#worker-recovery) exercise these boundaries.

## Sandbox and online feedback

The [Docker pool](../src/veriflow/sandbox/docker_pool.py) moves through `STOPPED → STARTING → RUNNING → STOPPING → STOPPED`. It prewarms four slots by default. One execution consumes a container. Disposal releases capacity for concurrent replacement. An empty queue therefore adds real acquisition latency. Pool and owner labels separate siblings and let the reaper identify stale owners. Cancellation runs cleanup before propagating.

- The container runs as UID/GID 10001, with no network, a read-only root, a 64 MiB `/tmp` tmpfs, dropped capabilities and no new privileges. Defaults are one CPU, 512 MiB memory, 64 PIDs and a 15 s timeout.
- The [Docker CLI adapter](../src/veriflow/sandbox/docker_cli.py) sends programs over stdin and drains stdout and stderr with a 64 KiB limit per stream. Failure inspection distinguishes an OOM from a bare exit 137 or Docker infrastructure exit 125.
- The [AST check](../src/veriflow/context/selftest.py) strips generated entry definitions and candidate imports. The [runtime](../src/veriflow/sandbox/base.py) restores the candidate's own definitions after loading tests. In-memory source registration lets tracebacks show the failing line. Test discovery and completion checks reject empty, incomplete or skipped suites.
- The [compressor](../src/veriflow/context/compressor.py) retains diagnostic frames and scientific shape or dtype evidence, and normalizes unstable identifiers for comparison. The [sanitizer](../src/veriflow/context/sanitizer.py) detects suspicious content on bounded text, escapes boundary tags and limits feedback. Repair sees the checked public tests and current candidate. The task specification takes priority over generated tests and memory.

## Official scoring and data access

The [manifest](../data/bcb_hard_manifest.json) contains metadata. Preparation verifies the pinned Parquet bytes before projecting the appropriate population. The public specification and opaque suite payloads are stored separately. [blind_verify](../src/veriflow/eval/blind_verify.py) is the single execution boundary for official suites. For benchmark tasks it verifies and decodes the suite at scoring time. The online loop never receives the suite, its stderr or a reference solution.

| Path | Accessible data and writes |
| --- | --- |
| Ordinary [catalog](../src/veriflow/eval/catalog.py) | Built-in SMOKE works without a data cache. The service accepts EVOLUTION only in Zero-shot and Harness modes with the verified shard. It rejects HELD_OUT and cross-split selections. |
| EVOLUTION experiments | The offline cycle can use public trajectories and only the allowed blind category and exception type. It excludes SMOKE and HELD_OUT. Calibration writes utility once per unique exposure. |
| M5-B [sealed driver](../scripts/run_blind.py) | A dedicated catalog required all 49 IDs after registration. It used read-only experience transactions and isolated checkpoints. The standard service could not open the projection. No distillation or utility writes were permitted. |
| Blind trace | The score consists of pass, exit code, failure category and elapsed milliseconds. HELD_OUT adds no exception type. Public projections remove private payloads and signatures even from legacy records. |

For M5-B the [four-arm scheduler](../src/veriflow/eval/blind_batch.py) called the shared harness with precomputed, version-checked selections. It exposed progress and budget only. All 196 scores and the ledger had to reconcile before aggregate release. That transaction also cleared online code, diffs, diagnostic text and signatures in the private checkpoint store. The committed [experiment report](EXPERIMENTS.md) is the reference for this closed cohort.

## ReasoningBank and the admission decision

1. **Distill.** The [distiller](../src/veriflow/rsi/distiller.py) used only 33 EVOLUTION sources. The 16 anchors were reserved for the gate. The judge could return a positive rule, an anti-pattern or abstain. [Validation](../src/veriflow/rsi/validation.py) enforces a single line, at most 80 words and 320 characters, content exclusions, exact hashes and a 0.95 cosine duplicate threshold. Naive Memory uses a separate bank of raw observations, lexical and library overlap, and the same injection safety limits.
2. **Retrieve.** [Database recall](../src/veriflow/store/recall.py) excludes the source task and inactive or unrelated versions. PostgreSQL ranks up to 12 English `tsvector` matches with `ts_rank_cd` and 12 exact pgvector cosine neighbors using 1,024-dimensional `text-embedding-v4` vectors. It joins the lists by experience ID. Each rank contributes `(13 − rank) / 12` or zero when absent. Initial weights are 35% text rank, 35% vector rank, 20% library Jaccard and 10% utility. SQLite uses FTS5 BM25 and exact cosine with the same fusion policy. Lexical ordering can differ.
3. **Rerank.** The [retriever](../src/veriflow/rsi/retriever.py) sends up to 12 fused candidates to `qwen3-rerank`. Final score combines 70% relevance and 30% initial score, with `exp_id` breaking ties. Relevance must be at least 0.35. If a rule has third-party library tags, at least one must match the task. A `zipfile` rule also requires a `zipfile` task. Retrieval can return zero to three rules.
4. **Calibrate.** A saved retrieval snapshot avoids recharging for selection on recovery. [Registration and settlement](../src/veriflow/store/experiences.py) deduplicate `(run_id, task_id, exp_id)`. After at least five observations, [retirement](../src/veriflow/rsi/utility.py) compares passes to the M4 Harness baseline on exactly those tasks. A decrease retires the rule, as does zero passes with a zero baseline. The bank is frozen before evaluation.
5. **Gate.** The [two-round gate](../src/veriflow/rsi/gate.py) requires nonempty, identical anchor sets, no regressions and positive net gain in each round, plus a repeated gain on at least one ID. Audit and version decision commit atomically. The measured rounds were +1 and 0 with no repeated gain. The [shadow adapter](../src/veriflow/eval/blind_bank.py) binds the rejected digest and audit in read-only PostgreSQL snapshots. It cannot publish that version. Production remains `v0`.

## Accounting and observability

[BatchBudget](../src/veriflow/llm/budget.py) uses an independent SQLite file for controlled experiments. A short `BEGIN IMMEDIATE` transaction checks request counts and integer microdollars, protects future mandatory work and inserts a unique `RESERVED` row. The provider call is outside the transaction. A second transaction validates usage and records `SETTLED`. Embedding and reranking have input-only charges. Model usage determines the token totals. USD uses versioned planning rates.

The per-task chat estimate reserves `32 + 16 × messages + ceil(0.30 × UTF-8 bytes) + max_output_tokens`. Very long, dense non-ASCII or irregular inputs use the full byte count. The monetary reservation always uses the full byte count for the prompt. A per-task limit can stop repair and send the current candidate to scoring.

`BatchBudgetExhausted` pauses dispatch without turning unfinished tasks into scored failures. An unresolved reservation or a paid step missing its checkpoint blocks automatic replay. The separate budget database cannot atomically commit a provider response and a task checkpoint together.

| Endpoint | Meaning |
| --- | --- |
| `/health` and `/ready` | Redacted configuration, backend selection and sandbox health. Readiness is based on the sandbox. |
| `/metrics` | [Prometheus metrics](../src/veriflow/observability/metrics.py) for the serving process. A separate worker has its own registry. |
| `/api/v1/runs/{run_id}/traces` | Public step projection. Online candidate snapshots are visible in ordinary runs. Blind records carry score metadata only. |
| `/ui` and `/ui/runs/{run_id}` | [Read-only HTML](../src/veriflow/api/templates.py) with failure categories, separate circuit counts, weighted diagnostic sizes and escaped side-by-side diffs. The sealed database is never mounted here. |

The service is designed for a trusted local network boundary. Keep the default loopback binding. A scrubbed subprocess environment alone cannot isolate untrusted programs.
