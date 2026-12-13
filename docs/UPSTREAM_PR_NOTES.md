# Upstream contribution notes

These are local findings with proposed tests or documentation changes. The linked upstream revisions identify where to investigate. No upstream defect has been confirmed, and no issue or pull request has been filed. All the small checks below use synthetic fixtures. They need no model credentials, benchmark download or access to the sealed cohort.

| Finding | Possible destination | First contribution |
| --- | --- | --- |
| A reference body needs its prefix and original indentation | [BigCodeBench evaluator](https://github.com/bigcode-project/bigcodebench/blob/09dd993f46c3fbf3a799465bb96d524edcb0b199/bigcodebench/evaluate.py#L56-L67) | Tiny reference-assembly test or dataset example |
| Declared imports do not predict every runtime failure | [EvalScope BigCodeBench adapter](https://github.com/modelscope/evalscope/blob/7214e2713595caed0a7b2461da24c3ecce29e781/evalscope/benchmarks/bigcodebench/bigcodebench_adapter.py#L143-L181) | Optional sandbox preflight with stage counts |
| Generated tests can hide the function under test | [EvalScope scoring path](https://github.com/modelscope/evalscope/blob/7214e2713595caed0a7b2461da24c3ecce29e781/evalscope/benchmarks/bigcodebench/bigcodebench_adapter.py#L197-L224) | Opt-in check for generated suites, with a fixture-preservation test |
| Large Docker output needs an explicit capture policy | [mini-swe-agent Docker environment](https://github.com/SWE-agent/mini-swe-agent/blob/04d809ceab9df28f9adaed044884180159172930/src/minisweagent/environments/docker.py#L101-L129) | Bounded-output example or opt-in adapter test |
| Short leases can expire during host clock changes | VeriFlow integration tests | Keep the timing probe local unless another project reproduces it |

## 1. Reconstruct a reference before checking it

**Evidence.** BigCodeBench's evaluator already joins `complete_prompt`, a newline and `canonical_solution`. A consumer treating the last field as a standalone program can lose the function header or indentation. VeriFlow follows the upstream convention in [the dataset loader](../src/veriflow/eval/dataset.py). A regression test supplies an import, a header and a separately indented body.

**Small reproduction.** Start with a prefix ending in `def f():` and a body consisting of four spaces followed by `return 2`. Compile the assembled program and check that `f()` returns 2. Compiling the indented body alone should fail. Stripping the body before joining should also fail. Keep instructions separate from the code prefix.

```sh
uv run --no-sync pytest -q tests/test_dataset.py::test_complete_prompt_keeps_indentation_and_alias_normalization
```

**Contribution boundary.** Propose an example or fixture if the pinned convention is missing from the consumer's tests. The upstream evaluator already implements the required behavior. Independently generated full solutions can already include their own imports and function header.

## 2. Separate dependency screening from execution

**Evidence.** Two [reference builds](DATASET_MANIFEST.md#gate-1-results) produced the same funnel. Of 148 rows, the Python 3.11 standard library and ten-library filter excluded 38. Of the 110 that ran, 99 passed. The 11 failures comprised seven import errors, two assertion errors, one runtime error and one timeout. The counts apply to one image. They do not identify missing packages or defects in a different adapter.

**Small reproduction.** Supply three synthetic records to a sandbox preflight. One declares an unsupported package, one declares only supported roots but imports a deliberately absent module, and one has a complete passing program. Expect counts of three inputs, one metadata exclusion, two executions, one import error and one pass. Include an alias such as `Pillow` → `PIL` and a Python 3.11 standard module that differs from the host environment.

```sh
uv run --no-sync pytest -q tests/test_dataset.py
```

The local suite exercises normalization, deterministic splitting, count thresholds and fail-closed publication. The three-record fixture above is a proposed upstream test. For EvalScope, first check which packages its selected sandbox image provides. Keep any preflight opt-in, report the original denominator and never silently drop failures from a benchmark score.

## 3. Prove the generated tests call the candidate

**Evidence.** In [M2's controlled replay](M2_SMOKE.md#candidate-reachability), 9/10 suites declared the entry point again. Only 3/24 executions called the candidate. Restoring its bindings raised that to 24/24 on the same inputs. All 24 pass/fail bits stayed identical across the two replays. Verdicts alone missed the defect.

**Small reproduction.** Define a candidate `target(x)` that returns `x`. Give a generated suite its own `target(x)` that always returns 3 and a check expecting `target(2) == 3`. In a shared namespace the wrong implementation can pass. The protected runner should fail the original candidate, then pass a corrected candidate returning `x + 1`. A helper class, an import alias and an unrelated fixture should survive unchanged.

```sh
uv run --no-sync pytest -q tests/test_selftest.py
```

The [AST filter](../src/veriflow/context/selftest.py) removes matching top-level definitions and candidate imports from generated tests. The [runner](../src/veriflow/sandbox/base.py) restores only candidate-owned names after loading the suite. In-memory `linecache` entries provide source lines in tracebacks without writing a file.

**Contribution boundary.** EvalScope's linked adapter joins model output with dataset tests. The VeriFlow incident involved a separately generated suite. First establish whether the target integration accepts generated suites and shares bindings. Do not rewrite trusted benchmark tests. If no such integration exists, keep this as a local harness test.

## 4. Bound captured output while continuing to drain pipes

**Evidence.** [VeriFlow's Docker integration test](../tests/test_sandbox_docker.py) emits 90,000 multibyte characters on stdout and 250,000 ASCII characters on stderr. The [CLI adapter](../src/veriflow/sandbox/docker_cli.py) limits retained output to 64 KiB per stream including its truncation notice. The test also checks that the program finishes and the completion marker stays internal.

With a local sandbox image, run the focused check.

```sh
VERIFLOW_REQUIRE_DOCKER=1 uv run --no-sync pytest -q tests/test_sandbox_docker.py::test_timeout_and_capped_streams
```

**Possible contribution.** The pinned mini-swe-agent Docker implementation collects combined subprocess output. Use the [custom environment extension point](https://mini-swe-agent.com/latest/advanced/cookbook/) to test a finite command with multibyte output larger than the configured limit. Verify valid decoding, a visible truncation notice, the exit status and timeout behavior. Measure retained bytes separately from downstream prompt truncation. Preserve the combined-stream contract. A limit on stored output still requires draining the child to avoid a blocked writer. No upstream memory or latency improvement has been measured.

## 5. Compare Redis time with monotonic process time

**Evidence.** The [WSL2 timing investigation](BENCHMARKS.md#timing-failure-found-during-validation) found a failed renewal at 602 ms of elapsed process time and 1,883 ms on Redis with a 1.8 s test lease. A separate probe observed 622.7 ms versus 1,903.2 ms. A stale ACK was rejected. The final recovery fixture uses a 6 s lease, and the worker default remains 120 s.

**Small reproduction.** Use an isolated Redis stream and record monotonic elapsed time, Redis `TIME`, token TTL and `XPENDING` idle time around each renewal. Verify that a valid renewal resets idle time with the same ID, consumer and delivery count. If ownership changes, verify cancellation, stale-write rejection and a failed stale ACK. Record both clocks before diagnosing a short-lease failure. Clock movement is host-dependent. Do not adjust the system clock to force a result.

With the project Compose services and Docker image available, run the [Redis ownership tests](../tests/test_redis_queue.py) and [worker controls](../tests/test_chaos_sigkill.py).

```sh
make test-infra test-chaos
```

These tests check the recovery guarantees. They do not promise to reproduce the historical clock jump. Keep the diagnosis local until an upstream project shows the same lease protocol and a reproducible failure.
