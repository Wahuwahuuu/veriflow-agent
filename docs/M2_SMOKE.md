# M2.1 | Verifying which code the tests exercised

**The shadowing fix worked. Blind accuracy stayed at 3/10.** In v1, only 3 of 24 public test executions reached the candidate function. In v2, all 20 of 20 did. Zero-shot and Harness both passed 879, 990 and 928 in both versions. The same ten EVOLUTION IDs ran in the same order, with no replacements.

## Candidate reachability

Nine stored Step 0 suites defined their own top-level `task_func`. The old runner copied candidate names into the test namespace and then executed the tests in it. A later definition displaced the original binding. This affected nine tasks and **12 of 14** repair attempts. The other two repairs belonged to 1137, the one suite without a duplicate definition. The blind scores remain observations of the submitted programs. The affected self-test scores cannot establish how well those repairs worked.

| Public replay in fresh Docker containers | Suites with top-level entry definitions | Tasks reaching the candidate | Executions reaching the candidate | Pass/fail bits matching the recorded run |
| --- | ---: | ---: | ---: | ---: |
| V1 suites and candidates, original runner | 9/10 | 1/10 | 3/24 | 24/24 |
| Identical v1 suites and candidates, only the runtime replaced | 9/10 | 10/10 | 24/24 | 24/24 |
| V2 checked suites and candidates, corrected runner | **0/10** | **10/10** | **20/20** | **20/20** |

The replay added a temporary Python profiling hook after candidate initialization. It checked function code-object identity on a call event and emitted a one-use marker inside the disposable container. The original sandbox launcher came from `c9a204e`. No provider or official suite participated in these replays. **The two v1 replays produced identical pass/fail bits even though the callee changed in 21 executions.** A green or red test alone could not detect this defect. The runtime-only comparison holds the original programs and public tests fixed.

## What changed in v2

1. The Step 0 self-test generator now uses `OPENAI_MODEL` and explicitly forbids providing an implementation or importing the entry point. A static AST pass removes top-level functions, async functions and classes matching the public entry point, plus imports from `candidate`. A syntax error or missing discoverable `unittest.TestCase` produces `invalid_self_test` and skips directly to blind scoring. Only the checked suite is checkpointed, executed and shown to the repair model.
2. After the suite loads, the runtime restores the candidate's own non-dunder definitions. Test fixtures and aliases of externally imported symbols are left alone. Both sources are registered in the sandbox interpreter's in-memory `linecache`. No additional source file is created.
3. The repair model receives the executed public tests, with the Task Specification taking precedence over fallible tests. Compression preserves one source line for the selected frame when available. The feedback path has no access to the private suite.

All ten raw v2 outputs already had zero top-level entry definitions and zero imports from `candidate`. All ten checked suites contained a direct call to `task_func`. The AST filter needed no removals in this sample. Separate tests deliberately introduced shadows, imports, invalid syntax and missing test cases to exercise its rejection and cleanup paths.

## Blind scores and API usage

| Version and scope | Passes | Calls | Input | Output | Total | Estimated USD |
| --- | ---: | ---: | ---: | ---: | ---: | ---: |
| V1 Zero-shot | 3/10 | 10 | 3,523 | 4,897 | 8,420 | 0.007285 |
| V1 Harness | 3/10 | 34 | 24,369 | 18,301 | 42,670 | 0.026308 |
| V1 including initial pilot overhead | — | 50 | 33,549 | 28,474 | 62,023 | 0.040200 |
| V2 Zero-shot | 3/10 | 10 | 3,523 | 4,690 | 8,213 | 0.007037 |
| V2 Harness | 3/10 | 30 | 22,848 | 14,038 | 36,886 | 0.025986 |
| V2 full batch | — | 40 | 26,371 | 18,728 | 45,099 | 0.033023 |

For a like-for-like comparison the v1 paired work used 44 calls and 51,090 tokens ($0.033593 estimated). Six additional v1 calls were spent on an invalid pilot, detailed in the archive below. V2 started a new ledger and generated every candidate again. All 40 requests returned `usage` and used `qwen-plus`. There were no pending reservations and no model changes. The v2 Harness used 4.49× the tokens and 3.69× the estimated cost of v2 Zero-shot.

| V2 phase | Calls | Input | Output | Estimated USD |
| --- | ---: | ---: | ---: | ---: |
| Candidate generation, both modes | 20 | 7,046 | 9,905 | 0.014704 |
| Public self-test generation | 10 | 4,283 | 3,021 | 0.005339 |
| Repair | 10 | 15,042 | 5,802 | 0.012980 |

Generating the ten suites cost an estimated $0.003542 more than the v1 paired `qwen-flash` suites. There were four fewer repair calls. Estimated repair spend fell by $0.004092. The USD estimates apply the repository's planning rates to actual API usage. No tokenizer was used and these figures do not represent an invoice.

### V2 preflight and per-task results

The first two pairs (1137 and 528) finished before the remaining eight started. Both modes scored 0/2. The preflight used nine calls, 14,117 tokens and $0.011121 estimated. Both checked suites passed static validation, all five executed tests reached the candidate during replay, all 18 steps reconciled with the UI and API, and zero managed containers remained. Each mode then scored 3/8 on the other eight IDs.

`Z` denotes Zero-shot and `H` denotes Harness. `A` means `ASSERTION` and `T` means `TYPE_OR_VALUE`. The public sequence excludes Step 0, which only generated tests. Stops are independent of final blind outcomes. Prices are estimates from input and output usage.

| ID | V1 blind Z/H | V2 Z | V2 public self-tests | Repairs | Stop | V2 H | Z tokens | H tokens | Z / H estimated USD |
| ---: | --- | --- | --- | ---: | --- | --- | ---: | ---: | ---: |
| 1137 | A/A | A | T → A | 1 | token guard | A | 1,144 | 5,677 | 0.001187 / 0.004594 |
| 528 | A/A | A | A → A → A | 2 | repeat | A | 912 | 6,384 | 0.000874 / 0.004466 |
| 89 | T/A | T | T → A → A → A | 3 | repeat | A | 677 | 7,079 | 0.000543 / 0.004521 |
| 477 | A/A | A | A → PASS | 1 | — | A | 695 | 3,027 | 0.000568 / 0.002085 |
| 879 | PASS/PASS | PASS | PASS | 0 | — | PASS | 887 | 1,631 | 0.000712 / 0.001191 |
| 123 | A/A | A | PASS | 0 | — | A | 755 | 1,363 | 0.000678 / 0.001119 |
| 1006 | A/A | A | A → A → A | 2 | repeat | A | 801 | 5,041 | 0.000615 / 0.003173 |
| 990 | PASS/PASS | PASS | PASS | 0 | — | PASS | 1,020 | 1,878 | 0.000842 / 0.001430 |
| 928 | PASS/PASS | PASS | PASS | 0 | — | PASS | 503 | 1,088 | 0.000396 / 0.000830 |
| 273 | T/T | T | T → T | 1 | token guard | T | 819 | 3,718 | 0.000622 / 0.002577 |

- **Repair behavior.** Six tasks initially failed public checks. There were seven ordinary repairs and three enhanced repairs. Four returned unchanged code after stripping outer whitespace (528 step 2, 89 steps 2 and 3, 1006 step 1). The signature breaker fired on 528, 89 and 1006. On 89 the failure changed from T to A, resetting the streak. The third consecutive A triggered the breaker on the fourth and final step.
- **Remaining coverage gap.** Five tasks finished with passing public tests. Of these, 477 passed only after repair and 123 passed immediately, yet both failed blind verification. The other three passed both checks. The five tasks ending with a failed self-test also failed blind verification. On 990, v1's shadowed checks stopped the repair loop despite a passing blind result. In v2 the first public check passed as well.
- **Failure categories.** V2 Zero-shot had five A and two T blind failures. V2 Harness had six A and one T. No infrastructure failure or invalid suite occurred. The blind scores provide no private assertion details.
- **Interpretation.** There were zero added blind passes and zero regressions. Temperature zero did not guarantee identical initial programs. None of the ten v2 Zero-shot/Harness initial pairs was byte-identical. Across versions, one Zero-shot initial program and zero Harness initial programs matched exactly. The paired comparison cannot isolate the accuracy contribution of a single change on this small slice.

### Two conservative budget stops

The per-task guard refused two second repairs. Calculations below reconstruct the exact local estimates from public specifications, persisted code, diffs and wrapped public diagnostics. No request was submitted for either refused repair.

| ID | API tokens already used | Estimated next input | Reserved maximum output | Estimated total | Over 16,000 by |
| ---: | ---: | ---: | ---: | ---: | ---: |
| 1137 | 5,677 | 9,649 | 2,048 | 17,374 | 1,374 |
| 273 | 3,718 | 10,408 | 2,048 | 16,174 | 174 |

Across the ten repairs actually sent, the UTF-8 and framing allowance estimated 67,701 input tokens. The API reported 15,042 input tokens. The allowance was about 4.50× actual input usage. Actual usage for the two refused requests is unknowable. The original guard stayed in effect for the entire batch. Ten global call slots remained unused.

## V2 feedback quality

| V2 diagnostics | Rows | Raw chars | Compact | Wrapped | Compact saved | Wrapped saved |
| --- | ---: | ---: | ---: | ---: | ---: | ---: |
| Failed self-tests | 15 | 13,446 | 6,324 | 7,151 | 52.97% | 46.82% |
| Sent to the repair model | 10 | 9,560 | 4,351 | 4,903 | 54.49% | 48.71% |

The ratios use sums of exact Python character counts, `(raw − stage) / raw`. A zero denominator leaves relative savings undefined. The sent subset excludes diagnostics on steps that stopped. It saved 4,657 characters after wrapping. The v1 paired sent subset saved 53.83% versus 48.71% in v2. V2 retains additional source context. Neither percentage measures whole-prompt token or cost savings.

All 20 executed candidate/suite pairs matched their stored idempotency keys. All 15 failures (11 A, 4 T) preserved a source line in the compact diagnostic, including all ten sent to repair. The 23 selected lines matched their checkpoints exactly (4 candidate, 19 public test). The injection detector flagged zero v2 failures. Reconstructing all 40 request budgets from the public inputs matched all 40 ledger reservations. The ten reconstructed repair messages each contained the checked suite, the specification-priority instruction and the isolated diagnostic. Raw request bodies were not retained.

## Experiment controls

Both versions ran on the same 10 EVOLUTION IDs from the [M1 manifest](../data/bcb_hard_manifest.json) on 2026-12-13 PST. The data revision was `298d2cc7b96612e15e47313c3603ee124cee0c1f` and the manifest SHA-256 was `befa8fea23f7351cd1f3f86d0671bd22e37cb7a32fc3755821b01166c60120db`. The [driver](../scripts/smoke_evolution.py) sorts each primary library by the SHA-256 bytes of `veriflow-m2-smoke-v1:<full task ID>`. It selects 1 bs4, 3 matplotlib, 1 numpy, 1 pandas, 1 requests and 3 stdlib tasks in that order. No selected task belongs to HELD_OUT or the reserve. The tables omit the `BigCodeBench/` prefix.

- Each version had its own $0.50 estimated / 50-call ceiling. Serial execution reserved the remaining mandatory requests before allowing repairs. Each task had 16,000 tokens, $0.10 estimated, `max_steps=4` and at most three repairs. The pre-request token allowance is an **estimate** using UTF-8 bytes, framing overhead and the full 2,048-token output limit. This conservative guard can stop a request even when actual usage to date is much lower.
- Both the primary and reasoning roles used `qwen-plus`. A second consecutive failure with the same nonempty signature adds a diagnostic hint if another repair is permitted. A third trips the breaker, even on the final step. An empty or different signature resets the streak. Thinking was off. Temperature was zero. Each logical request had one application attempt, zero SDK retries and no fallback. There was no retrieval, distillation or utility feedback.
- Initial code and self-tests were generated separately from the public specification. Official suites were reserved for `BLIND_VERIFY`. No reference solution was loaded for inference. Blind results alone determined terminal task status and failure category.
- WSL2 Linux x86_64, Python 3.12.3, Docker Engine 29.5.2 and the [M1 sandbox](BENCHMARKS.md) were used for both runs. Each of four single-use slots provided Python 3.11.16, one CPU, 512 MiB memory, 64 PIDs, a read-only root filesystem, no network and a 15-second execution timeout.

## Reproduce v2

The following commands use the configured provider on a fresh run. Review the first two tasks' usage, suite validation, rendered traces and reachability before proceeding to the other eight.

```sh
make sync-eval
make sandbox-build
bash scripts/with_env.sh .venv/bin/python -I -B scripts/smoke_evolution.py --stage preflight
bash scripts/with_env.sh .venv/bin/python -I -B scripts/smoke_evolution.py --stage remaining
VERIFLOW_REQUIRE_DOCKER=1 make check
docker ps -aq --filter label=veriflow.managed=true | wc -l
```

The v2 driver uses `outputs/m2/smoke-v2/` and run IDs beginning with `m2-v2-`. Keep its SQLite database, ledger and stage reports together. It audits the preflight again before running the remaining tasks and reuses completed work on restart. Unsettled provider requests block unattended replay. All raw run artifacts under `outputs/` are excluded from Git.

Data retrieval was intermittent on this host. The initial preflight launch stopped before it created a ledger. The remaining stage encountered transfer timeouts and one temporary transport adapter error. The ledger still contained just the nine completed preflight requests. An in-memory HTTPS range download then passed the pinned file digest check both at transfer and in the repository loader. The retries left the model inputs, data revision, repository network settings and budget unchanged.

### Final checks

The four v2 run pages returned HTTP 200 with 4, 14, 16 and 46 steps. All 80 traces, ten repairs, five stops and 20 blind scores reconciled. The public blind rows contained no code, stderr, diff or signature. The index, run and trace APIs and metrics endpoint returned 200. The loopback verifier was stopped.

All seven Docker integration tests passed, as did the 134 tests without Docker. With Docker required, `make check` passed lint, formatting (65 files), mypy (44 source files) and all 141 tests. The driver also passed a separate mypy check. Managed containers remaining, including stopped containers, totaled zero.

## V1 archive and initial preflight

The original scored runs remain under `outputs/m2/smoke/`. The SHA-256 of `traces.db` was `52432ff0205e995b71a925aa87f0178493c9a5e32bfee0ccccb6e458f99a63f3` before and after the work. The v1 usage ledger, both stage reports and the original terminal receipt also matched their pre-hotfix hashes.

| Scope | Blind passes | Calls | Input tokens | Output tokens | Total tokens | Estimated USD |
| --- | ---: | ---: | ---: | ---: | ---: | ---: |
| Zero-shot | 3/10 | 10 | 3,523 | 4,897 | 8,420 | 0.007285 |
| Harness | 3/10 | 34 | 24,369 | 18,301 | 42,670 | 0.026308 |
| Paired sample | 6/20 | 44 | 27,892 | 23,198 | 51,090 | 0.033593 |
| Extra work from the initial preflight | — | 6 | 5,657 | 5,276 | 10,933 | 0.006607 |
| **Whole batch** | — | **50/50** | **33,549** | **28,474** | **62,023** | **0.040200 / 0.50** |

Every call returned provider `usage`. The input and output counts above are exact. The dollar estimates use the existing project planning rates per 1,000 tokens for `qwen-plus` ($0.0004 input, $0.0012 output) and `qwen-flash` ($0.0001 input, $0.0003 output), rounded to six decimals per call. The provider's invoice may differ. Across both stages, 38 calls went to Plus and 12 to Flash. There were no fallbacks or in-flight reservations left.

1. The first two tasks were 1137 and 528. Zero-shot and Harness each scored 0/2 in the initial preflight. Both generated suites reached the original 1,024-token output limit with an open code fence. The sandbox reported a syntax error in the test module on all six executions. Each task spent two repair calls rewriting its candidate while the test module remained broken.
2. The remaining eight tasks stayed blocked. The self-test prompt was narrowed to two small specification-based tests and the output ceiling was raised to 2,048 tokens. The Harness stops repairs on a test-module compilation failure, records `invalid_self_test` and blind-scores the candidate. The preflight gate rejects such a pilot.
3. The original database, ledger and report remain in the ignored `outputs/m2/preflight-v1/` directory. The complete controls and the two initial Harness generation checkpoints were reused. All four original generation snapshots and their idempotency keys matched. Only the two invalid suites and their four dependent repair calls were superseded. Those six keys received a `preflight-v1/` prefix in the continuing ledger. All ten original charges, their order, usage and costs were retained.
4. After the v1 length fix, the suites used 479 and 569 output tokens. Both modes again scored 0/2. The four task cards, 20 step rows, four repairs, two stops and score-only blind traces passed the v1 preflight checks, which did not check callee identity. At that point the shared ledger contained 16 calls and $0.017703 estimated. The other eight pairs then ran once, in the fixed order. Both modes passed 3/8. The last request was call 50. No task was substituted or dropped.

### V1 recorded trajectories

These are historical diagnostic records. The first row is the only one whose online tests reached the candidate. `A` means `ASSERTION` and `T` means `TYPE_OR_VALUE`. Each three-letter sequence represents identical signatures within a task. Token pairs are input/output, with estimated cost in USD.

| ID | Primary library | Zero-shot blind | Tokens | USD | Harness self-tests | Harness blind | Tokens | USD |
| ---: | --- | --- | ---: | ---: | --- | --- | ---: | ---: |
| 1137 | bs4 | A | 232/912 | 0.001187 | A → A → A | A | 4087/3881 | 0.005784 |
| 528 | matplotlib | A | 275/621 | 0.000855 | T → T → T | A | 2605/2359 | 0.003270 |
| 89 | matplotlib | T | 337/331 | 0.000532 | T → T → T | A | 2866/1719 | 0.002695 |
| 477 | matplotlib | A | 333/350 | 0.000553 | pass | A | 691/729 | 0.000709 |
| 879 | numpy | pass | 441/636 | 0.000940 | pass | pass | 907/999 | 0.000984 |
| 123 | pandas | A | 285/479 | 0.000689 | A → A → A | A | 2551/1995 | 0.002876 |
| 1006 | requests | A | 433/374 | 0.000622 | A → A → A | A | 2868/1774 | 0.002750 |
| 990 | stdlib | pass | 477/568 | 0.000872 | A → A → A | pass | 3566/1957 | 0.003196 |
| 928 | stdlib | pass | 259/253 | 0.000407 | pass | pass | 543/488 | 0.000469 |
| 273 | stdlib | T | 451/373 | 0.000628 | T → T → T | T | 3685/2400 | 0.003575 |

V1 issued seven standard and seven enhanced repair requests. Four returned unchanged code. All seven repaired tasks recorded three identical failures. Six of those seven tasks had shadowed entry points. The final blind failure counts were five A and two T for Zero-shot, six A and one T for Harness. The costs include the real API usage even where the online diagnostic was misleading.

| Scope | Rows | Raw chars | Compact chars | After wrapping | Compact saved | Wrapped saved |
| --- | ---: | ---: | ---: | ---: | ---: | ---: |
| Paired failed self-tests | 21 | 15,303 | 5,898 | 7,065 | 61.46% | 53.83% |
| Paired diagnostics sent to repair | 14 | 10,202 | 3,932 | 4,710 | 61.46% | 53.83% |
| Initial invalid pilot failures alone | 6 | 882 | 378 | 1,146 | 57.14% | −29.93% |
| All failed self-tests including the pilot | 27 | 16,185 | 6,276 | 8,211 | 61.22% | 49.27% |
| All diagnostics sent including the pilot | 18 | 10,790 | 4,184 | 5,474 | 61.22% | 49.27% |

All six invalid pilot diagnostics included a Markdown fence and triggered the injection detector. The security notice explains the negative savings on these short errors. The 21 subsequent v1 failures triggered no alerts. The v1 trace viewer contained 88 rows. The two recovered pilot tasks measured time from resume, so wall times are not compared.
