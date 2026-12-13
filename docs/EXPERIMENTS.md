# M4 | What changed across 49 EVOLUTION pairs

**Harness passed 11 of 49 tasks (22.45%). Zero-shot passed 10 (20.41%).** The net difference was one task, or **+2.04 percentage points**, at 4.21× the tokens, 3.47× the estimated cost and 3.53× the P95 latency. Only three pairs changed outcome. Only three pairs had byte-identical initial candidates, even at temperature zero. Six pairs had matching Python syntax trees after ignoring formatting and comments. All three pairs with changed outcomes started from different syntax trees. This run measures the two complete workflows and cannot isolate the effect of repair.

## Paired outcomes

Nine tasks passed in both arms, 37 failed in both, two improved and one regressed. The nine joint passes were 1004, 637, 879, 870, 678, 990, 906, 928 and 19. All IDs below are the numeric suffix of `BigCodeBench/<ID>`.

| ID | Zero-shot | Harness | Self-tests | Repairs | Identical first drafts | Observation |
| --- | ---: | ---: | ---: | ---: | ---: | --- |
| 1137 | RUNTIME | Pass | 2 | 1 | No | Path handling |
| 532 | Pass | TYPE_OR_VALUE | 1 | 0 | No | Different first drafts |
| 963 | ASSERTION | Pass | 1 | 0 | No | Different first drafts |

- **1137 improved after one repair.** Its public self-test exposed a file URI being opened as a literal path. The repaired candidate decoded the URI and passed the public rerun. The initial Harness candidate was never scored separately.
- **963 improved with no repair.** Its first Harness draft included subdirectories and retained relative paths. Zero-shot used a flat list. The public tests did not inspect the archive members.
- **532 regressed with no repair.** Both drafts construct a histogram. They differ in missing-value handling and curve extent. The Harness draft passed its own tests immediately. The observed regression cannot be attributed to a repair.

## Usage and latency

| Mode | Pass@1 | Self-tests per task | Repairs per task | Calls | Input | Output | Tokens | Est. USD | Mean ms | P95 ms |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| Zero-shot | 10/49 (20.41%) | 0.000 | 0.000 | 49 | 15,282 | 18,194 | 33,476 | 0.027948 | 9,666.47 | 17,439.96 |
| Harness | 11/49 (22.45%) | 1.878 | 0.878 | 141 | 89,902 | 50,952 | 140,854 | 0.097105 | 27,083.65 | 61,517.77 |

| Online phase | Calls | API input | API output | Est. USD | Median TTFT ms | Median request ms |
| --- | ---: | ---: | ---: | ---: | ---: | ---: |
| First candidate, both arms | 98 | 30,564 | 36,435 | 0.055952 | 312.98 | 8,073.81 |
| Self-test generation | 49 | 19,006 | 13,445 | 0.023735 | 292.12 | 6,560.53 |
| Repair | 43 | 55,614 | 19,266 | 0.045366 | 302.25 | 8,993.94 |

The full batch used **190 of 294** allowed requests, **105,184 input + 69,146 output = 174,330 tokens** and **USD 0.125053 of 1.12** estimated. All reservations settled. There were 0 missing checkpoints, duplicate logical calls, fallback calls, Thinking calls, or calls to a retrieval or distillation model. Both experiment runs reached `completed`.

### Failures and circuit stops

| Final failure category | Zero-shot | Harness |
| --- | ---: | ---: |
| ASSERTION | 18 | 20 |
| RUNTIME | 4 | 2 |
| TYPE_OR_VALUE | 17 | 16 |

These are final score categories. The 16 Harness stops all came from repeated public failure signatures. Thirteen occurred at round 3 with a repair slot remaining. The other three occurred at round 4 when no slot remained. Two stopped candidates still passed blind scoring, 637 and 870. Their public suites respectively required an unprescribed table layout and treated a column containing a number as wholly nonnumeric. No task stopped on its token or cost guard. No infrastructure failure was scored.

| Primary library | IDs | Zero-shot passed | Harness passed | Net |
| --- | ---: | ---: | ---: | ---: |
| bs4 | 2 | 0 | 1 | 1 |
| matplotlib | 18 | 3 | 2 | -1 |
| numpy | 5 | 2 | 2 | 0 |
| pandas | 6 | 1 | 1 | 0 |
| requests | 2 | 0 | 0 | 0 |
| stdlib | 16 | 4 | 5 | 1 |

Library assignment follows the manifest’s primary library rule. The small slices are descriptive.

### Where the extra work went

| Last public self-test | Blind pass | Blind fail | Total |
| --- | ---: | ---: | ---: |
| Pass | 9 | 24 | 33 |
| Fail | 2 | 14 | 16 |
| Total | 11 | 38 | 49 |

Twenty-six tasks passed their first self-test. Eighteen of those failed blind scoring without a repair. Of the 23 tasks entering repair, seven transitioned to a passing self-test and only one of those seven passed blind scoring. The remaining 16 triggered the breaker. Six tasks received one repair, 14 received two and three received all three. **19 of 43 repair outputs were byte-identical to their immediate input.** Comparing parsed Python trees with docstrings retained, 23 of 43 repairs left the tree unchanged. All candidates parsed. Four repaired tasks ended with their initial code (637, 1129, 857, 765).

Self-test coverage is the largest observable gap. Of 38 Harness failures, 24 passed the final public check. Some generated tests also reject viable programs. These observations justify evaluating test quality separately from repair success. No prompt or rule was adjusted during this batch.

### Compression and injection detection

| Harness failure subset | N | Raw chars | Compact chars | Saved | Wrapped chars | Saved after wrapping | Injection flags |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| All failed executions | 59 | 65,024 | 20,948 | 67.78% | 24,578 | 62.20% | 5 |
| Followed by a repair request | 43 | 47,757 | 15,471 | 67.60% | 18,142 | 62.01% | 4 |

Each saved fraction is one minus the ratio of summed character counts to summed raw characters. The wrapped measurement includes trust-boundary markup. For the first row it describes what wrapping each failure would cost. Only the second row went into actual repair prompts. Both ratios permit negative values. Zero-shot has no self-test failures, so both savings are N/A. All five flags matched the fence rule, including four passed to repair after filtering. These are detector events. They establish neither intent nor a successful injection.

### Token calibration

The ordinary per-task estimate is `32 + 16N + ceil(0.30B) + M`, with N messages, B UTF-8 content bytes and M the full output limit. High non-ASCII density, long unbroken runs, very long inputs or control characters trigger the byte allowance. Money retains that conservative byte allowance for every reservation. Final token accounting always uses provider usage.

Across the archived M2 v1 and v2 ledgers, the 0.30 coefficient covered all 90 reported input counts using the conservative lower endpoints reconstructed from the rounded quotes. For the ten v2 repair prompts with exact byte counts, the input estimate was 20,763 tokens against 15,042 reported. No additional model calls were used for calibration.

For M4, replaying the public message builders offline reproduced every monetary reservation. All 190 input estimates covered reported usage in this sample. The smallest margin was 125 tokens. No byte fallback was needed. These margins do not guarantee coverage on different content.

| Phase | Observed requests | API input | Calibrated estimated input | Old estimated input |
| --- | ---: | ---: | ---: | ---: |
| Generate | 98 | 30,564 | 47,590 | 143,842 |
| Generate self-tests | 49 | 19,006 | 29,995 | 92,599 |
| Repair | 43 | 55,614 | 75,620 | 245,584 |
| **Batch** | **190** | **105,184** | **153,205 (1.46×)** | **482,025 (4.58×)** |

Holding actual prior usage and public history fixed, the old 16,000-token guard would have blocked two observed repairs. At round 2 of 273 the projected totals were 16,373 old and 9,014 calibrated. At round 3 of 13 they were 16,440 and 11,463. Both candidates ultimately failed. The maximum actual per-task total was 9,657 tokens. Sixteen repairs included the enhanced hint. Thinking remained off.

## Manual review of every pair with a failure

All **40 distinct IDs** with a failure in either arm were reviewed, in frozen order. The two outcome columns use only the allowed final categories. The repair count belongs to Harness. The evidence comes from the public specification, generated candidates, generated self-tests, and their online diagnostics. A failure in a public test can be diagnosed directly. For a green self-test with a failed final score, each note identifies a coverage gap or an observable assumption. The private cause remains unknown.

| ID | Zero-shot / Harness | Repairs | Public finding |
| --- | --- | ---: | --- |
| 1124 | ASSERTION / ASSERTION | 2 | **Offline fixture.** A generated success case requires an external web page in the network-disabled sandbox. All three checks rejected the fetch failure, even with headers and a timeout. The repeated-signature stop prevented a third repair. |
| 1137 | RUNTIME / Pass | 1 | **Path handling.** The first public run passed a file URI to a raw path opener. The repair decoded the URI and reran both local file checks successfully. The two arms generated different starting programs. |
| 654 | TYPE_OR_VALUE / TYPE_OR_VALUE | 1 | **Numerical validity.** A one-point fit raised an error. The repair substituted the initial parameters for short or failed fits and used an increasing ordinal as the target. The tests only check the returned types. They cannot distinguish a fit from that fallback. |
| 513 | TYPE_OR_VALUE / TYPE_OR_VALUE | 0 | **Validation coverage.** The negative-value guard recognises three exact spellings and compares columns before numeric coercion. The generated data use those spellings and positive numbers. The only error case exercises the empty list. No negative input or aggregate value is checked. |
| 443 | TYPE_OR_VALUE / TYPE_OR_VALUE | 1 | **Shape handling.** The repair added a path for one feature after a scatter-index failure. With one sample and more than two features, the other branch still asks PCA for two components. The normal public check verifies the title and type, leaving the clustering layout unchecked. |
| 579 | TYPE_OR_VALUE / TYPE_OR_VALUE | 0 | **Text normalization.** Removing combining marks leaves some non-ASCII letters intact. The alphanumeric filter also discards a whole token when punctuation touches it. The generated success check accepts any nonempty word list without checking the counts. |
| 636 | TYPE_OR_VALUE / TYPE_OR_VALUE | 0 | **Randomness and plots.** The candidate resets NumPy’s global seed inside each call. The tests check shape, range and bar count without comparing the bar heights to the actual column counts or checking repeated calls. |
| 532 | Pass / TYPE_OR_VALUE | 0 | **Different first drafts.** The two candidates differ before any repair. Harness drops missing rows and uses data extrema where Zero-shot uses plot limits. Both public examples exercise ordinary data, leaving empty series and conditional fitting unchecked. No repair ran. |
| 267 | ASSERTION / ASSERTION | 0 | **Signal assumptions.** The candidate tiles dictionary values to a hard-coded 1,024 samples. Both generated tests check only tuple types and the chart title. Neither validates the mutation, spectral length or transform against a small known signal. |
| 528 | ASSERTION / ASSERTION | 0 | **CSV/plot contract.** Both examples are headerless CSV files. They require a tuple-keyed mapping and merely check that a plot object exists. The candidate counts every row and hides the axes for empty output. Neither the chart counts nor the invalid-extension branch is exercised. |
| 553 | TYPE_OR_VALUE / TYPE_OR_VALUE | 1 | **Column cardinality.** The public empty-column failure led to an early return with blank axes. For long inputs the data matrix still uses the entire list length while the column labels stop at five. That mismatch remains outside both examples. |
| 560 | TYPE_OR_VALUE / TYPE_OR_VALUE | 2 | **Self-test overfitting.** The generated lists carry no year, yet both self-tests demand one particular year. After fixing list handling the next repair hard-coded that year as the default. The new default satisfies the generated examples but lacks support in the specification. |
| 399 | ASSERTION / ASSERTION | 0 | **Waveform coverage.** The time span is scaled by 2π divided by frequency, while the phase already multiplies frequency by 2π. The public test counts curves and inspects legend text. It checks neither sampled amplitudes nor the nonpositive sample-size branch. |
| 567 | TYPE_OR_VALUE / TYPE_OR_VALUE | 3 | **Wrong measurement.** The public suite uses axis limits as a proxy for histogram edges. The candidate follows the stated bin formula but narrows the bars. Its single-value check kept failing through all three repairs. Plot margins and bin boundaries measure different quantities. |
| 574 | ASSERTION / ASSERTION | 0 | **Fit fallback.** The numerical fit can fall back to plotting the original clean curve on a solver failure. Both checks require only an axes object. A missing or inaccurate fit would look equally successful to this suite. |
| 477 | ASSERTION / ASSERTION | 1 | **Plot representation.** A self-test required one scatter collection. The repair merged separate series into a single collection. Its points use inferred category codes while the legend uses the input order. Counting collections cannot establish that the colors correspond to the right categories. |
| 915 | TYPE_OR_VALUE / TYPE_OR_VALUE | 2 | **Contradictory self-test.** For two distinct prices, both absolute z-scores are positive. The public zero-threshold example demands an empty selection. Repeated changes around the same comparison produced three public failures and a stop. |
| 89 | TYPE_OR_VALUE / ASSERTION | 2 | **Impossible public example.** The largest population z-score in the five-row public fixture is 1.9988. Its own test asks a strict threshold of 2 to remove that point. The same shape disagreement survived two repairs, triggering the breaker. |
| 763 | TYPE_OR_VALUE / TYPE_OR_VALUE | 0 | **Unchecked file output.** The tests pre-create the destination and delete it after comparing the returned dictionary. They never read the CSV. The candidate also skips a field entirely when no numeric value was collected for it. |
| 503 | TYPE_OR_VALUE / TYPE_OR_VALUE | 0 | **Date semantics.** The stock-price generator includes the current instant and preserves its wall-clock time. The tests check shape, labels and range. They leave the interpretation of past dates, daily alignment and reproducibility uncovered. |
| 1057 | ASSERTION / ASSERTION | 2 | **Branch ordering.** Both empty lists get replaced with defaults before the joint-empty check. That makes the required empty result unreachable. The self-test reproduced this public contract violation three times, including after both repairs. |
| 458 | ASSERTION / ASSERTION | 0 | **DataFrame layout.** The implementation wraps the whole mapping as a single row, keeping numeric lists inside object cells. The test enforces this same layout. It does not probe column-wise expansion or multiple numbers in one string, for which only the first match survives. |
| 123 | TYPE_OR_VALUE / ASSERTION | 0 | **File selection.** The implementation skips unreadable files and iterates an unsorted glob. The public success check verifies a row count, leaving selection order, row identity and the mutation of the input list unchecked. |
| 120 | ASSERTION / ASSERTION | 0 | **Reproducibility gap.** The candidate reseeds the process-wide generator and uses whole-day offsets from the original time. The tests use midnight bounds and never repeat a seed or exercise the documented invalid arguments. The public evidence does not identify the failing assertion. |
| 952 | TYPE_OR_VALUE / ASSERTION | 1 | **Over-specified errors.** The public negative-count example rejected the wording of a ValueError even though the specification only names the exception class. A repair matched that wording. The suite also prescribes task order without examining repeated random assignment. |
| 161 | ASSERTION / ASSERTION | 0 | **Skipped validation.** Only lines matching a strict timestamp pattern reach the date parser. In a mixed file, a malformed timestamp can be skipped while another row keeps the result nonempty. The generated happy path checks file existence and suffix, leaving CSV fields unverified. |
| 1129 | TYPE_OR_VALUE / TYPE_OR_VALUE | 2 | **Unsupported assumptions.** The public download example needs an external service, splits a name at the first underscore even though its key contains one, and mandates an unspecified exception type for a missing key. Both repairs left the original candidate unchanged at the end. |
| 147 | ASSERTION / ASSERTION | 0 | **Weak value checks.** Both arms submitted identical code. The generated checks establish mapping size, keys and boolean types. They never establish the correctness of any boolean value. A constant result with the same shape could pass these checks. |
| 857 | ASSERTION / ASSERTION | 2 | **Contradictory ordering.** The generated test sorts the returned filenames but compares them to a list in reverse lexical order. The same two names appear on both sides. After two repairs the final code equals the initial code and the third failure stops the loop. |
| 273 | TYPE_OR_VALUE / TYPE_OR_VALUE | 2 | **Fixture binding.** The specification returns a handler class. Both public examples call its instance method without a bound instance. Three attempts failed at the test call site before reaching the candidate’s request logic. |
| 785 | ASSERTION / ASSERTION | 2 | **Unspecified empty match.** The generated no-match case insists on an existing archive. The candidate returns an empty path and never enters creation in that branch. Both repairs retained this disagreement. The specification does not settle the empty-match behavior. |
| 771 | ASSERTION / ASSERTION | 0 | **Filename collisions.** The implementation drops the numeric suffix and always opens the destination for writing. Two source files sharing the same prefix can overwrite each other. The success fixture contains only a single matching file. |
| 765 | TYPE_OR_VALUE / TYPE_OR_VALUE | 2 | **Wrong return contract.** The public specification requests a list. Both self-tests treat it as a mapping and index by a string. The repeated type error occurs in the generated test itself. The list-producing candidate survived both attempted repairs. |
| 454 | RUNTIME / RUNTIME | 0 | **File effects.** The fixture accepts a filename suffix and destination existence. It does not check absolute paths for relative directory inputs or compare the bytes of a pre-existing destination. The implementation simply joins paths, so a relative directory yields a relative path. |
| 594 | RUNTIME / TYPE_OR_VALUE | 3 | **Repair followed by drift.** The first repair fixed a missing time-delta import. The public check then required a timestamp separator absent from the specification. Three later failures repeated that formatting complaint, exhausting the rounds. |
| 998 | ASSERTION / ASSERTION | 2 | **Disconnected fixture.** The generated success case creates a local archive and then requests an external URL in an offline sandbox. That local setup does not provide a successful download. All three executions returned failure for the supposed positive case. |
| 13 | RUNTIME / RUNTIME | 3 | **Unavailable dependency.** The success example assumes a reachable external file service in an offline sandbox. Name resolution failed on all four public executions. The later file-handling path was never exercised by that example. |
| 963 | ASSERTION / Pass | 0 | **Different first drafts.** Zero-shot takes only top-level files and stores basenames. The first Harness draft preserves relative paths and traverses subdirectories. Its public check verifies archive existence without examining members. The gain happened with no repair. |
| 326 | ASSERTION / ASSERTION | 2 | **Platform mismatch.** The public suite assumes a Windows batch file can exit successfully in the Linux container. The observed shell exit was 126 on three attempts. The test fails to separate a launch failure from the program’s exit code. |
| 1006 | ASSERTION / ASSERTION | 0 | **Permissive success test.** The generated positive example accepts either an extracted directory or any error message. In an offline sandbox the error branch can therefore pass both checks without ever validating a ZIP file or its extracted contents. |

## What ran

- **Population.** The two arms used the same 49 EVOLUTION IDs in frozen manifest order. The first two pairs (1124, 1137) count in all totals. Neither the held-out split nor the reserve supplied a task, a trajectory or a tuning example. This is development-set evidence. Ten of these IDs also participated in the earlier M2 smoke experiment.
- **Source.** BigCodeBench-Hard v0.1.2 at revision `298d2cc7b96612e15e47313c3603ee124cee0c1f`. Preparation verifies the full source in memory, projects the allowlisted IDs, discards reference solutions and separates public specifications from opaque suite blobs. The loader authenticates the public projection. Only the blind verifier decodes a selected suite and checks its digest at scoring time.
- **Execution.** Independent generations in both arms, with the same generation prompt. One final candidate per task, no selection across attempts. Zero-shot goes directly to scoring. Harness generates black-box self-tests from the public specification, runs up to four self-test rounds and can repair up to three times. A repeated diagnostic can add a hint to the second repair. No retrieval, utility writes, distillation or use of blind diagnostics for repair.
- **Controls.** `qwen-plus` throughout, temperature 0, Thinking off, fallback off, SDK retries 0 and one application attempt. Each response was capped at 2,048 tokens. The per-task guards used 16,000 tokens and USD 0.10 estimated. Two concurrent jobs used a four-slot single-use Docker warm pool with a 15-second timeout, one CPU, 512 MiB and a 64-process limit per sandbox. Both arms used the same immutable image.
- **Measurement.** Pass@1 uses the final blind result. Mean self-tests count executions after step 0. Mean repairs count completed repair calls. Both use all scored tasks as denominator. Task latency includes active model, sandbox and checkpoint work, excluding queue wait and downtime between phases. P95 is the nearest rank (47th of 49). TTFT is time to the first nonempty streamed content. Token totals are returned API usage. USD figures use repository estimates of 0.0004 per 1,000 input tokens and 0.0012 per 1,000 output tokens, rounded per request to six decimals. The provider invoice was not queried.

| Frozen artifact | SHA-256 |
| --- | --- |
| Manifest | `befa8fea23f7351cd1f3f86d0671bd22e37cb7a32fc3755821b01166c60120db` |
| Parquet | `4249a9c44eeac49d7fca73aa97c5ecf1f3561b99596399646b376bc127e3a34e` |
| Public projection including suite digests | `2c7ec986eb413c2c3a06fb85479760d5b71235de45f0934be87f77559b34166a` |
| Sandbox image | `87f2025be594738b5d82c25fdfaac5260f8121c25882c3cbcd21d2e29137a234` |
| Execution policy | `3ca475014ebdc88ea267cc14597bf29540ec4d807d2a8f39f90f812768e25b40` |

### Pilot and recovery

The two preflight pairs used 9 calls, 5,932 input tokens and 4,847 output tokens (USD 0.008191 estimated). Zero-shot scored 0/2, Harness 1/2. Task 1124 failed in both arms. Task 1137 passed in Harness. Both runs stayed open against their **full 49-ID** populations. Replaying the four terminal checkpoints added zero reservations. The loopback UI and trace endpoints returned HTTP 200 for 4 Zero-shot and 14 Harness steps. The three repairs produced three diffs. Four blind rows contained no public diagnostics. No managed sandbox remained before dispatching the other 47 pairs.

The separate SQLite ledger serializes reservations with `BEGIN IMMEDIATE`. Each key identifies one run, task, step and phase. Before the first request, protecting the 147 mandatory calls required an estimated USD 0.455845 of capacity. Repairs share the remaining capacity and amounts released on settlement. An unresolved request retains its reservation. A settled call with no checkpoint blocks automatic replay. Reconciling an external request after interruption may require operator evidence. A batch stop suspends dispatch and drains in-flight calls without scoring incomplete tasks. A per-task stop still permits blind scoring of the current candidate.

## Verification record

- The two SQLite databases passed integrity checks. Each of the 190 settled request keys matched one billable checkpoint and its usage. The original four pilot rows were unchanged in the final reports. All 49 generated suites were nonempty with zero top-level entry-point shadows.
- The real loopback server returned HTTP 200 for the index, both detail pages and the API. The viewer rendered 98 Zero-shot traces, 282 Harness traces and 43 full candidate diffs. All 98 blind rows had empty diagnostic and code fields. A second, credential-free process placed synthetic markers on in-memory copies of each blind row for both output formats. Across 196 challenges, HTML and API responses were unchanged. No marker was written to the experiment database.
- There were zero experience rows, zero leftover managed sandbox containers, and no new rows in the shared PostgreSQL run, task or trace tables.

## Reproducing the checks

Run from the repository root. The default development install and built-in SMOKE tasks work without any Parquet cache. Only data preparation needs the optional evaluation dependencies. The preparation command reuses a pinned projection if one exists. The local sandbox image and a working Docker daemon are prerequisites for scoring.

```bash
make sync-eval
VERIFLOW_ENV_FILE=/dev/null bash scripts/with_env.sh uv run --no-sync python scripts/prepare_evolution.py
```

The recorded run ID is `m4-evolution-v1`. The next commands describe the two billable stages. Use the same ID, concurrency, data, image and policy to resume an interrupted stage. A fresh ID starts a separate budget. The second stage checks the original pilot evidence against the persisted outcomes before it admits the remaining IDs.

```bash
bash scripts/with_env.sh uv run --no-sync python scripts/run_ablation.py --run-id m4-evolution-v1 --stage preflight --concurrency 2
bash scripts/with_env.sh uv run --no-sync python scripts/run_ablation.py --run-id m4-evolution-v1 --stage remaining --concurrency 2
```

For an existing experiment, the following command checks accounting, exercises a short-lived read-only loopback viewer and regenerates the reports without model calls.

```bash
VERIFLOW_ENV_FILE=/dev/null bash scripts/with_env.sh uv run --no-sync python scripts/run_ablation.py --run-id m4-evolution-v1 --stage report --concurrency 2
```

The ignored directory `outputs/m4/m4-evolution-v1/` contains `config.json`, `preflight.json`, `traces.db`, `budget.db`, `report.json` and `report.md`. The two SQLite files separate experiment checkpoints from accounting. The default API database and shared PostgreSQL tables do not contain this experiment. The blind score projection drops all private diagnostics, signatures, code and idempotency hashes. The trace API retains public candidate and self-test code. Treat the raw experiment directory as local material. The offline EVOLUTION exception class permitted by the storage contract is excluded from the UI, API, exports and manual review.
