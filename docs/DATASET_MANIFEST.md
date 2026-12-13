# BigCodeBench-Hard reference gate

Measured on 2026-12-12 PST on WSL2, Linux amd64. Two independent builds read the pinned source and verified every eligible reference in a fresh single-use sandbox. Both produced the same counts and byte-identical [manifest](../data/bcb_hard_manifest.json).

## Reproduction

```sh
make sync-eval
make sandbox-build
make test-docker
make build-manifest
sha256sum data/bcb_hard_manifest.json
```

The build uses the public [BigCodeBench-Hard repository at the pinned revision](https://huggingface.co/datasets/bigcode/bigcodebench-hard/tree/298d2cc7b96612e15e47313c3603ee124cee0c1f) and its `v0.1.2` split. The loader checks the downloaded bytes before decoding the in-memory Parquet table. A temporary HTTPS `HF_ENDPOINT` may change the transfer route. The expected digest remains fixed. No provider credentials or dataset scripts are needed.

| Input or output | Identifier |
| --- | --- |
| Dataset revision | `298d2cc7b96612e15e47313c3603ee124cee0c1f` |
| Data file | `data/v0.1.2-00000-of-00001.parquet` |
| Parquet SHA-256 | `4249a9c44eeac49d7fca73aa97c5ecf1f3561b99596399646b376bc127e3a34e` |
| Sandbox image ID | `sha256:87f2025be594738b5d82c25fdfaac5260f8121c25882c3cbcd21d2e29137a234` |
| Manifest SHA-256 | `befa8fea23f7351cd1f3f86d0671bd22e37cb7a32fc3755821b01166c60120db` |

## Gate 1 results

| Stage | Count |
| --- | ---: |
| Source rows, all IDs unique | 148 |
| Excluded by declared dependencies | 38 |
| Reference programs executed | 110 |
| Failed verification | 11 |
| Verified, minimum 60 | **99** |
| Assigned to evaluation | **98** |
| Reserve | **1** |
| Managed containers after each shutdown | 0 |

The 11 exclusions at execution were 7 `IMPORT`, 2 `ASSERTION`, 1 `RUNTIME` and 1 `TIMEOUT`. There were no infrastructure failures. Categories are aggregate observations. A declared dependency match alone cannot guarantee that every import and runtime requirement is available.

The filter normalizes import roots and package aliases against Python 3.11's standard library and the ten core libraries in [Dockerfile.sandbox](../Dockerfile.sandbox). The host used Python 3.12.3. The standard library set was cross-checked against all 305 module names from the Python 3.11.16 image.

Following [the upstream evaluator](https://github.com/bigcode-project/bigcodebench/blob/main/bigcodebench/evaluate.py), the reference program is `complete_prompt + "\n" + canonical_solution`. Each invocation uses the blind verification boundary, a 15 s execution timeout, one CPU, 512 MiB memory, 64 PIDs and no external network. The pool size was four. An empty, interrupted or skipped suite cannot establish a full pass. Fewer than 60 verified tasks or a sandbox infrastructure error halts the build with the funnel. Publication uses an atomic replacement after teardown. There is no upper cap.

## Deterministic split

The primary library is the lexicographically first normalized non-standard-library import, falling back to `stdlib`. Within each stratum, sort by SHA-256 of `veriflow-2026:<task_id>` and assign pairs alternately to the two splits. Pool the last item from each odd stratum and sort those tails by the same digest. If their count is odd, reserve the greatest digest. Alternate the remaining tails globally. Input order has no effect.

| Primary library | EVOLUTION | HELD_OUT | Reserve |
| --- | ---: | ---: | ---: |
| bs4 | 2 | 3 | 0 |
| matplotlib | 18 | 18 | 0 |
| numpy | 5 | 5 | 1 |
| pandas | 6 | 6 | 0 |
| requests | 2 | 1 | 0 |
| stdlib | 16 | 16 | 0 |
| **Total** | **49** | **49** | **1** |

The reserve is `BigCodeBench/760`. The groups are disjoint and each stratum differs by at most one between evaluation splits. The reserve participates in neither split.

## Data boundary

The public artifact contains provenance, aggregate counts and only `task_id`, `libs` and `primary_lib` per entry. It excludes prompts, solutions, test code, output and individual failure diagnostics. Only this artifact is eligible for tracking under `data/`.

Online generation, self-testing and repair receive no official tests. HELD_OUT blind traces retain the standard trace identifiers and four score fields only. Duration maps to the existing `sandbox_ms` field. No HELD_OUT utility updates or distillation are allowed. EVOLUTION distillation can use online self-test diagnostics plus a blind failure category and an allowlisted exception type. Public trace views also redact legacy blind records.

The reference pass counts describe this image and these runs. A new base image, dependency change or nondeterministic upstream program can change the verified population. Recheck the digest before comparing evaluation runs.
