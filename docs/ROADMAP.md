# VeriFlow engineering roadmap

**M1–M5 are accepted and published. M6 documentation and local verification are complete, pending publication review.** The production policy remains Harness `v0`. The single HELD_OUT evaluation is closed. M7 is optional and has not started.

| Milestone | Status | Evidence |
| --- | --- | --- |
| M1 — Sandbox and reference gate | Complete | [Docker timings](BENCHMARKS.md#m1-sandbox-latency) · [Manifest](DATASET_MANIFEST.md) |
| M2 — Repair and self-test isolation | Complete, including M2.1 | [Ten-task smoke and replay](M2_SMOKE.md) |
| M3 — Worker recovery and PostgreSQL | Complete | [Seven recovery scenarios](BENCHMARKS.md#worker-recovery) · [Query plans](BENCHMARKS.md#postgresql-composite-index-on-100000-rows) |
| M4 — Catalog, traces and baseline | Complete | [Paired outcomes](EXPERIMENTS.md#paired-outcomes) · [40 reviewed cases](EXPERIMENTS.md#manual-review-of-every-pair-with-a-failure) |
| M5-A — ReasoningBank and gate | Complete, candidate rejected | [Two rounds on 16 anchors](EXPERIMENTS.md#paired-gate-on-16-registered-evolution-anchors) |
| M5-B — One blind comparison | Complete, production stays at v0 | [Six comparisons](EXPERIMENTS.md#paired-outcomes-and-the-gate-decision) · [CI run for the published commit](https://github.com/Wahuwahuuu/veriflow-agent/actions/runs/49132784174) |
| M6 — Engineering handoff | Complete locally, awaiting review | [Quick start](../README.md#quick-start) · [Architecture](ARCHITECTURE.md) · [Upstream notes](UPSTREAM_PR_NOTES.md) |
| M7 — Post-training study | Optional, not started | [Separate proposal](#m7-optional-post-training-study) |

## M1 — Sandbox and reference gate

- The [pool](../src/veriflow/sandbox/docker_pool.py) uses single-use containers with parallel refill, cancellation-safe cleanup and ownership labels. Live tests covered process identity, read-only execution, bounded output, timeouts, actual OOM and ordinary exit codes.
- The reference gate pinned the source revision and Parquet digest. It checked Python 3.11 dependencies, verified reconstructed programs in Docker and enforced a minimum of 60 verified tasks without an upper cap. Two builds produced the same [metadata manifest](../data/bcb_hard_manifest.json).
- Of 148 tasks, 110 passed the declared dependency filter and 99 passed execution. The deterministic library-stratified split assigned 49 to EVOLUTION, 49 to HELD_OUT and one to reserve.
- Verification used `make test-docker` and `make bench-docker TRIALS=20`. The measured cold, warm steady and warm burst groups each had zero failures and zero leaks. Rebuilding the manifest is outside routine verification of the closed experiment.

## M2 — Repair and self-test isolation

The [engine](../src/veriflow/harness/engine.py) separates online phases from blind scoring. Repeated failures can trigger an enhanced repair, then a circuit stop. The final official score determines task status. [Red-team cases](../tests/test_injection_redteam.py) check prompt boundaries and benign diagnostics. Compression uses measured characters and provider usage supplies billed token counts.

M2.1 addressed generated functions shadowing the candidate. An AST check, restoration of candidate definitions and in-memory traceback source lines improved reachability from 3/24 to 24/24 executions on the same saved public fixtures. All 20 fresh v2 checks reached the intended function. The blind result stayed at 3/10. [Isolation tests](../tests/test_selftest.py) cover both layers.

## M3 — Delivery and recovery

PostgreSQL checkpoints commit the trace, cumulative usage and task snapshot atomically. Redis Streams supplies at-least-once delivery. Renewal, takeover, epoch fencing and acknowledgement checks prevent a previous owner from updating a newly claimed task. After a committed self-test failure, recovery continues at the repair decision. In-flight external requests can still be repeated after a crash.

- `make test-infra` checks both storage and queue implementations. `make test-chaos` exercises five real process kills, renewal and revocation with separate workers and a loopback model fixture.
- `make bench-pg` compares a plain unindexed table with the same table after adding `(run_id, error_category, created_at DESC)`. The isolated 100,000-row benchmark preserved the ordered results, reduced client median latency by a factor of 15.14 and removed its schema.

## M4 — Observability and the EVOLUTION baseline

The [catalog](../src/veriflow/eval/catalog.py) and [runner](../src/veriflow/eval/runner.py) unify task selection, public inputs and checkpoint recovery. The [Trace Viewer](../src/veriflow/api/templates.py) displays run metrics, separate circuit counts, weighted compression and escaped code diffs. Blind traces have a restricted projection.

The [paired baseline](../scripts/run_ablation.py) used all 49 EVOLUTION tasks. Zero-shot passed 10 and Harness passed 11. Forty distinct tasks with a failure in at least one arm were reviewed using public evidence. All 49 HELD_OUT tasks stayed sealed throughout development. A separate SQLite request ledger protected the batch budget and accounted for provider usage.

## M5 — Memory and the release decision

### M5-A development

- Only the 33 designated EVOLUTION sources supplied evidence to the [distiller](../src/veriflow/rsi/distiller.py). The other 16 EVOLUTION tasks formed the gate. The first calibration retired all six rules. An empty bank was rejected and the 64 planned comparisons were skipped.
- The second version added bounded public code evidence, refined validation, required domain and relevance matches, and measured utility against the M4 baseline on the same exposed tasks. Two of 24 validated rules were retired. The remaining 22 were frozen for a single two-round decision.
- PostgreSQL combined English full-text ranks and exact cosine ranks with library overlap and utility. The [retriever](../src/veriflow/rsi/retriever.py) reranked and selected up to three rules. Empty results were allowed. Naive Memory used an independent bank of 33 raw observations.
- The [gate](../src/veriflow/rsi/gate.py) required zero regressions and a positive net gain in each round plus at least one repeated gain. Round one gained one task without memory exposure. Round two tied. Audit `gate-839c24e800f34fc70337` rejected the bank. There was no `v1` promotion.

### M5-B blind evaluation

The [published M5-A commit](https://github.com/Wahuwahuuu/veriflow-agent/commit/01831a7bfa8b7d1155b2a5f09d58fd6a2b429158), additional runtime sources, image, model settings, prompts, manifest, banks and audit were bound before the dedicated projection was prepared. The [sealed driver](../scripts/run_blind.py) executed one four-arm batch. Production v0 had no memory. The fourth arm was explicitly `SHADOW_REJECTED_NOT_PROMOTED`.

Zero-shot passed 12/49. Production, Naive and Shadow each passed 11/49. Shadow matched production on every pair and cost 11.92% more. All 533 requests settled. The read-only audit found no changes to either development database. The blind scores cannot be reused to tune a rule, revise the gate or retroactively promote the candidate.

## M6 — Engineering handoff

The [README](../README.md) documents three-command local and service-backend checks. The architecture follows the actual state machine, fencing, scoring, retrieval and budget boundaries. `make help` groups existing commands and identifies live provider calls. The [upstream notes](UPSTREAM_PR_NOTES.md) distinguish local reproductions from proposed contributions. No upstream issue or PR has been opened.

Verification on the development host covers offline and infrastructure-enabled `make check`, `make test-infra`, `make test-chaos`, `make test-rsi`, Markdown links, rendered Mermaid diagrams and repository hygiene. This step uses no commercial model calls. The linked GitHub Actions run covers the published M5-B code. Publication and CI for the documentation update follow review.

## M7 optional post-training study

This separate proposal requires a new decision after M6. No training data, model weights, GPU jobs or new dependencies have been added.

- Keep any future training and export tools under `posttrain/`. Exclude **all** BigCodeBench-Hard tasks from training and verify zero overlap by task ID. Candidate data comes from BigCodeBench-Full minus Hard, with optional MBPP+ or KodCode augmentation and 10–15% general instruction replay for retention checks.
- Compare a small base model such as Qwen3-4B or Qwen2.5-Coder-3B, LoRA SFT, SFT plus on-policy DPO, and SFT plus execution-reward GRPO. The original design proposes four to eight rollouts, DPO beta values 0.1 and 0.5, and a GRPO reward weighting valid format at 0.2 and passing tests at 0.8. Measure peak memory, throughput, pass rate, format compliance, latency, cost and general capability retention. Record reward, mean response length and KL divergence during RL.
- Profile actual hardware. Distinguish single-device offload and activation checkpointing from measured multi-device sharding. Use an isolated reward process with CPU and memory limits, a timeout and process-group cleanup. Keep generated code separate from training processes and credentials.
- Pre-register data, controls, budgets and an independently authorized evaluation before training. Any future report should compare the four training stages with the frozen harness results and include all three learning curves. M5-B is a historical comparison. Its completed cohort is not an open tuning or rerun target.
