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

# M5-A | EVOLUTION calibration and gate admission

**All six candidate rules were retired after 33 tasks.** The Harness with candidate memory passed 4 of 33 calibration tasks (12.12%). No candidate remained for the two-round comparison. The experiment stopped before any of the 64 planned anchor executions. No version was promoted. Total measured use was 198 requests and 160,624 tokens, at an estimated USD 0.107014.

## Frozen inputs and scope

Only the M4 EVOLUTION projection was eligible. The source run was `m4-evolution-v1-harness`. The current experiment used its approved report and read-only traces. Only public steps, final status, category and an allowlisted exception type could become evidence. The judge never received a private test, blind diagnostic message or candidate code snapshot.

Within each M4 stratum, sort by SHA-256 of `veriflow-m5-anchor-v1|<task_id>` and select the first quota as anchors. Process selected IDs in the original manifest order. Historical outcome pairs for the anchors were used only for stratification. No anchor supplied a rule or a utility update.

| Last public check | Final score | Population | Sources | Anchors |
| --- | --- | --- | --- | --- |
| Pass | Pass | 9 | 6 | 3 |
| Fail | Pass | 2 | 1 | 1 |
| Pass | Fail | 24 | 16 | 8 |
| Fail | Fail | 14 | 10 | 4 |
| Total | | 49 | 33 | 16 |

- Source and anchor overlap was zero. The tables below retain the original order and use the numeric suffix of each EVOLUTION ID.
- The experiment read only the authenticated EVOLUTION prefix of the manifest and the approved EVOLUTION cache. An early offline test of the older M2 selector parsed the complete public metadata manifest before selecting its EVOLUTION rows. That selector now reads only the same bounded prefix. No real HELD_OUT task, suite or reference program was loaded or executed. Four-arm checks used synthetic fixtures only.
- The preflight made zero provider requests and opened zero test suites. Calibration used the pinned M4 Docker image, concurrency two, a maximum of four self-tests, a 16,000-token task limit including chat input, temperature zero, `qwen-plus`, Thinking off, one attempt and no fallback. Self-tests used only the public specification.
- Policy SHA-256 was `6b142ce77eefbea66c935843cc409963cdaf8f610d63b8cca8a59dd8d6e68769`. M4 report SHA-256 was `aa28e8a726eaa9cb770fc80ed072777759fb7449096a75959e3e1831f6051b30`. M4 traces SHA-256 was `3870fc551d3d7f01b5cc1096b05b2e0d34080ebcb0952f03dde8876469a8759e`.

## Distillation

Each source supplied one request to `qwen-max`. The six cases passing both public and final checks requested a positive technique. The remaining cases requested an anti-pattern. The judge could abstain. A public success followed by a failed final score provides evidence of incomplete coverage, without identifying the private cause.

| Requested pattern | Accepted | Abstained | Rejected | Total |
| --- | --- | --- | --- | --- |
| Positive | 4 | 0 | 2 | 6 |
| Anti-pattern | 2 | 19 | 6 | 27 |

All eight rejected responses hit the combined privacy, literal or instruction guard. The system retained only the reason code. No discarded text was kept. The six accepted texts had distinct normalized SHA-256 hashes. Their maximum length was 182 characters and 27 words. A single `text-embedding-v4` batch produced six 1024-dimensional vectors. The closest of the 15 pairs was 19 and 906 at cosine 0.864351, below the 0.95 rejection threshold.

Three of the six rules concern ZIP handling. Sources 443 and 1057 produced checks on plot dimensionality and combination counts. Source 928 concerns letter pairs. This concentration limits the library coverage of the experiment. A single embedding threshold did not eliminate topical overlap.

An independent `naive-v1` bank contains 33 safety-checked observations about visible operations and self-tests, with no judge, utility updates or gate. Its digest is `a62a238b0e5a45edda74932be5b8cd0fc17d9e5311788a5e602e509e2040e2a6`. Both memory modes use the same 1,200-byte low-trust block, at most three entries, and the same text validation. The public task specification takes precedence. Naive memory was not evaluated on real tasks in this stage.

## Retrieval and calibration

PostgreSQL excluded inactive, wrong-version and same-source rules before taking the top 12 English FTS matches and top 12 exact vector matches by cosine. Each channel contributed (13 minus rank) divided by 12, or zero if absent. Fusion used 35% FTS, 35% vector, 20% library-tag Jaccard and 10% utility, initially 0.5. For the top 12 fused results, the final score used 70% of the actual `qwen3-rerank` relevance score plus 30% of the first-stage score. Experience ID broke ties. SQLite used FTS5 BM25 with the same channel depths, exact cosine and fusion. Lexical ranks can differ between engines.

Calibration used a fixed initial population with digest `51d4bbe34b136a4fff60ced5728d3bbb1ecb84fe964e90efa6e9b2d16c8c193b`. A committed generation or repair registered each distinct run, task and rule once. The completed cohort settled each rule using passes divided by injections. Rules with at least five injections and utility below 0.30 became inactive. This is an association with the selected tasks. It cannot establish the effect of a particular rule.

| Run | Passed | Rate | Self-tests | Repairs | Chat calls | Chat tokens | P95 ms |
| --- | --- | --- | --- | --- | --- | --- | --- |
| calibration | 4/33 | 12.12% | 65 | 32 | 98 | 107540 | 60677.41 |

Tasks 1004, 906, 928 and 19 passed. The 29 failures comprised 17 assertion failures, 10 type or value failures and two runtime failures. Eighteen failures passed their final public self-test. Nine tasks stopped repairs on a repeated signature. There were no infrastructure errors.

Each row lists the chosen rule sources in rank order. The judge decision concerns a rule derived from that source's M4 evidence. The result concerns a new run that excluded that source's own rule. Chat calls exclude embedding and reranking.

| Source | Requested | Judge + filters | Injected sources in order | Result | Repairs | Chat calls |
| --- | --- | --- | --- | --- | --- | --- |
| 1124 | Anti-pattern | Abstained | 19, 906, 963 | ASSERTION | 2 | 4 |
| 1137 | Positive | Rejected | 963, 906, 19 | ASSERTION | 1 | 3 |
| 443 | Anti-pattern | Accepted | 906, 19, 1057 | TYPE_OR_VALUE | 0 | 2 |
| 579 | Anti-pattern | Abstained | 928, 963, 19 | ASSERTION | 0 | 2 |
| 636 | Anti-pattern | Abstained | 1057, 443, 928 | TYPE_OR_VALUE | 0 | 2 |
| 532 | Anti-pattern | Abstained | 928, 1057, 443 | TYPE_OR_VALUE | 0 | 2 |
| 267 | Anti-pattern | Abstained | 443, 906, 928 | ASSERTION | 0 | 2 |
| 1004 | Positive | Rejected | 928, 906, 19 | Pass | 0 | 2 |
| 528 | Anti-pattern | Abstained | 1057, 928, 963 | ASSERTION | 2 | 4 |
| 553 | Anti-pattern | Rejected | 1057, 443, 928 | TYPE_OR_VALUE | 0 | 2 |
| 567 | Anti-pattern | Rejected | 1057, 443, 906 | TYPE_OR_VALUE | 3 | 5 |
| 477 | Anti-pattern | Rejected | 1057, 443, 19 | TYPE_OR_VALUE | 1 | 3 |
| 915 | Anti-pattern | Abstained | 1057, 443, 963 | TYPE_OR_VALUE | 2 | 4 |
| 637 | Anti-pattern | Abstained | 1057, 443, 928 | ASSERTION | 3 | 5 |
| 89 | Anti-pattern | Rejected | 443, 19, 928 | ASSERTION | 3 | 5 |
| 503 | Anti-pattern | Abstained | 1057, 443, 19 | TYPE_OR_VALUE | 0 | 2 |
| 1057 | Anti-pattern | Accepted | 928, 443, 19 | ASSERTION | 2 | 4 |
| 458 | Anti-pattern | Abstained | 1057, 906, 963 | ASSERTION | 0 | 2 |
| 123 | Anti-pattern | Abstained | 19, 1057, 963 | ASSERTION | 0 | 2 |
| 120 | Anti-pattern | Abstained | 1057, 443, 963 | ASSERTION | 2 | 4 |
| 952 | Anti-pattern | Rejected | 1057, 19, 906 | ASSERTION | 3 | 5 |
| 161 | Anti-pattern | Abstained | 906, 963, 1057 | ASSERTION | 0 | 2 |
| 857 | Anti-pattern | Abstained | 963, 906, 19 | ASSERTION | 2 | 4 |
| 906 | Positive | Accepted | 963, 19, 1057 | Pass | 0 | 2 |
| 771 | Anti-pattern | Abstained | 963, 906, 19 | ASSERTION | 0 | 2 |
| 765 | Anti-pattern | Abstained | 906, 963, 19 | TYPE_OR_VALUE | 2 | 4 |
| 454 | Anti-pattern | Abstained | 963, 906, 19 | RUNTIME | 0 | 2 |
| 928 | Positive | Accepted | 1057, 19, 906 | Pass | 0 | 2 |
| 19 | Positive | Accepted | 963, 906, 1057 | Pass | 0 | 2 |
| 594 | Anti-pattern | Rejected | 906, 963, 19 | TYPE_OR_VALUE | 0 | 2 |
| 998 | Anti-pattern | Abstained | 906, 19, 963 | ASSERTION | 2 | 4 |
| 13 | Anti-pattern | Abstained | 19, 906, 963 | RUNTIME | 2 | 4 |
| 963 | Positive | Accepted | 906, 19, 1057 | ASSERTION | 0 | 2 |

All 99 injections were distinct by run, task and rule. The records matched all 33 retrieval snapshots. No task received its own rule. The most used rule appeared on 21 tasks. All six met the retirement criteria.

| Source | Pattern | Observed theme | Passes / injections | Utility | State |
| --- | --- | --- | --- | --- | --- |
| 19 | Positive | Creating a ZIP from a source directory | 3 / 21 | 0.1429 | Retired |
| 443 | Anti-pattern | Aligning scatter coordinates with PCA dimensions | 0 / 12 | 0.0000 | Retired |
| 906 | Positive | Preparing the archive destination directory | 3 / 19 | 0.1579 | Retired |
| 928 | Positive | Counting letter pairs with a Cartesian product | 1 / 10 | 0.1000 | Retired |
| 963 | Positive | Checking the source path before creating an archive | 2 / 18 | 0.1111 | Retired |
| 1057 | Anti-pattern | Checking DataFrame cardinality for empty combinations | 3 / 19 | 0.1579 | Retired |

Of 99 injections, 58 came from rules with a zipfile source tag. Only six of those 58 went to targets tagged zipfile. A shared ancillary library can contribute to tag overlap even when the rule addresses a different operation. In total, 66 of 99 assignments shared at least one tag.

On these same 33 IDs the historical M4 Harness had seven passes. There were three historical pass-to-fail changes (1137, 637, 963) and no changes in the opposite direction. M4 is an earlier sample, so this difference does not estimate a causal effect. In particular, holding the observed rule assignments fixed and counting the archived M4 passes gives utilities between 0.0833 and 0.2632. All six values would also be below 0.30. This diagnostic uses no additional model requests or task executions. It highlights the dependence of absolute pass frequency on task difficulty.

## Admission stopped before the paired gate

The registered anchors in order were 654, 513, 560, 399, 574, 879, 763, 870, 678, 1129, 147, 990, 273, 785, 326, 1006. The plan specified two rounds of 16 Harness versus candidate pairs, alternating the leading arm and reusing candidate retrieval snapshots in round two. Admission required at least one eligible rule. Promotion would require complete identical anchor sets, zero regressions and positive net gain in each round, with at least one shared gain.

After all calibration checkpoints and charges had committed, the empty-bank guard raised a ValueError. The stage exited with code 1 before writing its receipt. An independent read-only reconstruction verified all 33 scores, 99 registrations and the six utility calculations. The separate no-provider command `scripts/close_empty_rsi.py` checked the original policy and counters and committed a rejection and its audit in one transaction. The two provider ledger files retained their original SHA-256 digests.

| Recorded field | Value |
| --- | --- |
| Admission audit | `retired-a989c0f72ce92e98a1b7` |
| Reason | `empty_candidate_after_calibration` |
| Candidate state | Rejected before paired evaluation |
| Real anchor executions | 0 of 64 |
| Round 1 and round 2 pass rates, gains and regressions | N/A |
| Repeated gains and A/A and B/B disagreement | N/A |
| Version v1 | Absent |

Legacy integer counters record zero observations. The structured evidence records `measured=false`, empty rounds and null rates. With no active treatment, repeated Harness runs would measure sampling variation only. The approved disposition was to retain the rejection audit and skip all 64 executions. The entire USD 1.00 gate allowance remained unused. No replacement, reactivation, second candidate or real four-arm evaluation was attempted. The synthetic gate tests exercise acceptance, rejection and transaction rollback independently of these results.

## Provider ledger and engineering checks

| Stage | Protected requests | Protected USD | Requests / cap | Estimated USD / cap |
| --- | --- | --- | --- | --- |
| distill | 37 | 0.173706 | 34 / 37 | 0.031915 / 0.35 |
| calibration | 132 | 0.268220 | 164 / 231 | 0.075099 / 0.55 |
| gate | 160 | 0.439318 | 0 / 352 | 0.000000 / 1.00 |

| Model | Calls | Input | Output | Estimated USD |
| --- | --- | --- | --- | --- |
| qwen-plus | 98 | 72054 | 35486 | 0.071402 |
| qwen-max | 33 | 14644 | 409 | 0.031902 |
| text-embedding-v4 | 34 | 4618 | 0 | 0.000367 |
| qwen3-rerank | 33 | 33413 | 0 | 0.003343 |
| Total | 198 | 124729 | 35895 | 0.107014 |

All 198 requests settled with API usage. The total was 160,624 tokens. Each stage used its own ledger and could not borrow quota. Protected amounts are conservative preflight holds for the planned mandatory work. They do not predict final spend.

These are planning costs in USD using the same per-request rounding as the ledger. Per million input and output tokens the rates are 0.40 and 1.20 for qwen-plus and 2.00 and 6.40 for qwen-max. Embedding uses 0.08 and reranking 0.10 per million input tokens. Provider invoices can differ.

The isolated PostgreSQL schema contained only EVOLUTION runs. Verification matched generated step usage, retrieval keys, stored decisions and task scores to the ledgers. The project public tables remained empty. Managed Docker containers remaining after each stage, including stopped containers, totaled zero.

| Check | Result |
| --- | --- |
| Offline make check | 280 passed, 19 environment-dependent tests skipped |
| Full make check with Docker, PostgreSQL and Redis | 323 passed |
| make test-infra | 40 passed |
| make test-chaos | 7 passed, including 5 real SIGKILL points |
| make test-rsi | 116 passed, including the two complete synthetic database cycles |

These suites overlap. The full run used Ruff, formatting verification, mypy and pytest. The cycle has no blind-split CLI option. The dry plan, three disjoint ledgers, validated rule hashes, projected task results and terminal transcripts stay outside version control under `outputs/m5/`.

# M5-A v2 | A larger candidate bank failed to produce a repeated gain

**The gate rejected the candidate.** All 64 registered EVOLUTION task executions finished. The first round added one pass and the second added none. Neither round lost a pass. The only changing anchor, 763, received no memory. For all seven anchors with injected rules, A and B passed the same three tasks in both rounds. The gate published no experience version. No additional candidate or HELD_OUT run followed.

## What changed before the rerun

The first experiment ended at the empty-bank admission check. Its six rules were all inactive. The original observations, including the pre-gate rejection `retired-a989c0f72ce92e98a1b7`, remain above. The review authorized one follow-up with four changes.

1. For each of the 33 source tasks, the judge saw the public specification, observed calls, public diagnostics, up to 1,100 characters of the final generated program and up to 850 characters of the agent's own tests. The excerpts omit comments, docstrings and nonempty string values. Both sit inside one escaped untrusted block. The scoring projection carries only the outcome, category and an allowlisted exception type. No official suite code, official failure text or official assertions enter the judge prompt.
2. Validation checks the entry point and private identifiers separately from library functions and built-in exceptions. Technical names such as `reset_index`, ordinary booleans and generic dimensions are allowed. Rules still require a single line of at most 80 words and 320 characters, with safeguards against benchmark references, private tests, data literals, credentials and instructions. Each rejected judgment retains a reason code without its text.
3. A rule needs a raw reranker score of at least 0.35. Rules tagged with a third-party library require at least one shared third-party tag. ZIP rules always require a `zipfile` target. Sharing `os` cannot clear a specialized domain check. The existing 70/30 fusion orders eligible rules, with at most three selected and no padding. Empty selections are saved and replayed.
4. The calibration transaction compares each rule against M4 Harness on its exact set of distinct injected tasks. With at least five exposures, a lower pass count retires the rule. The rule also retires when neither side passes any task. The rule stays active if both counts are equal and positive. For fewer than five exposures, the rule stays active even if the available outcomes are unfavorable. A rule with zero exposures has no measured rate or lift. Its ranking prior remains 0.5.

The zero-request preflight verified the original 33/16 split, no overlap, identical source and anchor order, the frozen M4 report and trace hashes, and the sandbox image. The seed remained `veriflow-m5-anchor-v1`. The policy SHA-256 is `733d73160f8fb9148c6e72ca8ba6710ed0c9e32253744c2830a6f181523bdd15`. Chat generation settings remained fixed at `qwen-plus`, temperature zero, Thinking off, no fallback, one attempt, four self-tests at most and concurrency two. The two versions use separate experiment directories and PostgreSQL schemas. The four changes were evaluated together. The experiment cannot isolate the contribution of each change.

## Judge decisions

| Requested pattern | Accepted | Abstained | Rejected | Total |
| --- | --- | --- | --- | --- |
| Positive | 5 | 0 | 1 | 6 |
| Anti-pattern | 19 | 2 | 6 | 27 |

The two abstentions concerned sources 89 and 915. The seven rejections were `private_test` (567, 594, 637, 1124), `code_fence` (503, 906) and `specific_literal` (998). In v1, 19 of 27 proposed anti-patterns had no recommendation. In v2, two of 27 had none. The earlier rejection codes were coarse, so individual v1 decisions cannot be relabeled retrospectively.

The 24 accepted rules were at most 36 words and 222 characters. All had unique normalized hashes. Three embedding batches produced 24 vectors of 1,024 dimensions. The maximum cosine similarity among the 276 pairs was 0.815360 (sources 528 and 579), below 0.95. Among the accepted sources, ten carry a pandas tag, nine a matplotlib tag and seven a numpy tag. Tags can overlap. The initial candidate digest was `6d85f150087b9287c0dbe49b3f60884c7dd741deb59109ce1eaf1ae8abb2bfbc`. All 33 safety-screened raw observations reproduced the v1 naive bank digest `a62a238b0e5a45edda74932be5b8cd0fc17d9e5311788a5e602e509e2040e2a6`. No naive arm ran on real tasks.

## Source calibration

| Measure | m5a-v1 | m5a-v2 |
| --- | --- | --- |
| Accepted / abstained / rejected | 6 / 19 / 8 | 24 / 2 / 7 |
| Accepted positive / anti-pattern | 4 / 2 | 5 / 19 |
| Tasks receiving at least one rule | 33/33 | 20/33 |
| Distinct settled injections | 99 | 38 |
| ZIP rules sent outside the ZIP domain | 52/58 | 0/4 |
| Calibration passes | 4/33 (12.12%) | 6/33 (18.18%) |
| Historical M4 Harness on the same tasks | 7/33 (21.21%) | 7/33 (21.21%) |
| Rules with at least five exposures | 6 | 3 |
| Retired / active | 6 / 0 | 2 / 22 |
| Actual paired gate executions | 0 | 64 |

Of the 396 ranked calibration pairs, 145 failed the domain check and another 209 missed the score floor within their domain. Of 42 eligible pairs, 38 were selected. Thirteen tasks received zero rules, nine received one, four received two and seven received three. The stored selections matched all 38 distinct registrations with no same-source injection. There were four ZIP injections, all on ZIP tasks. A shared specialized tag does not establish that the rule addresses the right operation.

The six passes were 19, 532, 553, 906, 928 and 1004. V2 retained all four v1 passes and added 532 and 553. Relative to M4 Harness, v2 gained those two and lost 637, 963 and 1137. In v2, task 532 received no memory and task 553 received the rule from 532. The two new passes cannot both be attributed to memory. Seventeen of the 27 final failures passed the last generated self-test.

| V2 calibration exposure | Tasks | M4 Harness passes | V1 passes | V2 passes |
| --- | --- | --- | --- | --- |
| Any | 20 | 4 | 2 | 3 |
| None | 13 | 3 | 2 | 3 |

Rows below refer to two different uses of a task. A judge decision applies to the archived M4 trajectory for that ID. The calibration outcome comes from a fresh solve that excluded the ID's own rule. The source numbers in the fourth column are in injection order. A dash means no memory was delivered.

| Source | Requested | Judge + filters | Injected sources in order | Result | Repairs | Chat calls |
| --- | --- | --- | --- | --- | --- | --- |
| 1124 | Anti-pattern | Rejected (private_test) | — | ASSERTION | 0 | 2 |
| 1137 | Positive | Accepted | — | ASSERTION | 2 | 4 |
| 443 | Anti-pattern | Accepted | — | TYPE_OR_VALUE | 2 | 4 |
| 579 | Anti-pattern | Accepted | 528, 532 | TYPE_OR_VALUE | 0 | 2 |
| 636 | Anti-pattern | Accepted | 532, 1057 | TYPE_OR_VALUE | 1 | 3 |
| 532 | Anti-pattern | Accepted | — | Pass | 0 | 2 |
| 267 | Anti-pattern | Accepted | — | ASSERTION | 0 | 2 |
| 1004 | Positive | Accepted | — | Pass | 2 | 4 |
| 528 | Anti-pattern | Accepted | 532, 579, 857 | ASSERTION | 2 | 4 |
| 553 | Anti-pattern | Accepted | 532 | Pass | 1 | 3 |
| 567 | Anti-pattern | Rejected (private_test) | 532 | ASSERTION | 1 | 3 |
| 477 | Anti-pattern | Accepted | 532, 636, 1057 | ASSERTION | 2 | 4 |
| 915 | Anti-pattern | Abstained | 532 | TYPE_OR_VALUE | 0 | 2 |
| 637 | Anti-pattern | Rejected (private_test) | 532 | ASSERTION | 2 | 4 |
| 89 | Anti-pattern | Abstained | — | ASSERTION | 3 | 5 |
| 503 | Anti-pattern | Rejected (code_fence) | 1057 | TYPE_OR_VALUE | 0 | 2 |
| 1057 | Anti-pattern | Accepted | 532, 458, 765 | ASSERTION | 0 | 2 |
| 458 | Anti-pattern | Accepted | 1057 | ASSERTION | 0 | 2 |
| 123 | Anti-pattern | Accepted | 771, 765, 454 | ASSERTION | 0 | 2 |
| 120 | Anti-pattern | Accepted | — | ASSERTION | 0 | 2 |
| 952 | Anti-pattern | Accepted | 1057, 161 | ASSERTION | 3 | 5 |
| 161 | Anti-pattern | Accepted | — | ASSERTION | 0 | 2 |
| 857 | Anti-pattern | Accepted | 454 | ASSERTION | 2 | 4 |
| 906 | Positive | Rejected (code_fence) | 963, 454, 19 | Pass | 0 | 2 |
| 771 | Anti-pattern | Accepted | — | ASSERTION | 1 | 3 |
| 765 | Anti-pattern | Accepted | 454 | ASSERTION | 2 | 4 |
| 454 | Anti-pattern | Accepted | 857, 771 | RUNTIME | 0 | 2 |
| 928 | Positive | Accepted | — | Pass | 0 | 2 |
| 19 | Positive | Accepted | 454, 963, 771 | Pass | 0 | 2 |
| 594 | Anti-pattern | Rejected (private_test) | 454 | TYPE_OR_VALUE | 1 | 3 |
| 998 | Anti-pattern | Rejected (specific_literal) | — | ASSERTION | 1 | 3 |
| 13 | Anti-pattern | Accepted | — | ASSERTION | 3 | 5 |
| 963 | Positive | Accepted | 19, 454, 771 | RUNTIME | 0 | 2 |

### Lift on the actual injection subset

The table shows the state at the calibration freeze. A task can contribute to several rules. The associations below compare historical scores on exactly the same IDs. Exposure was neither randomized nor isolated to one rule.

| Source | Type | Source tags | Exposures | M4 passes | V2 passes | M4 rate | V2 rate | Lift (pp) | State |
| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |
| 13 | Anti-pattern | ftplib, os, subprocess | 0 | — | — | N/A | N/A | N/A | Active |
| 19 | Positive | glob, os, zipfile | 2 | 2 | 1 | 100.00% | 50.00% | -50.00 | Active |
| 120 | Anti-pattern | datetime, pandas, random | 0 | — | — | N/A | N/A | N/A | Active |
| 123 | Anti-pattern | glob, os, pandas | 0 | — | — | N/A | N/A | N/A | Active |
| 161 | Anti-pattern | datetime, pandas, re | 1 | 0 | 0 | 0.00% | 0.00% | 0.00 | Active |
| 267 | Anti-pattern | matplotlib, numpy, scipy | 0 | — | — | N/A | N/A | N/A | Active |
| 443 | Anti-pattern | matplotlib, numpy, sklearn | 0 | — | — | N/A | N/A | N/A | Active |
| 454 | Anti-pattern | glob, os, shutil | 7 | 3 | 2 | 42.86% | 28.57% | -14.29 | Retired |
| 458 | Anti-pattern | json, pandas, re | 1 | 0 | 0 | 0.00% | 0.00% | 0.00 | Active |
| 477 | Anti-pattern | matplotlib, numpy, pandas | 0 | — | — | N/A | N/A | N/A | Active |
| 528 | Anti-pattern | collections, csv, matplotlib, pandas | 1 | 0 | 0 | 0.00% | 0.00% | 0.00 | Active |
| 532 | Anti-pattern | collections, matplotlib, numpy, scipy | 9 | 1 | 1 | 11.11% | 11.11% | 0.00 | Active |
| 553 | Anti-pattern | matplotlib, numpy, pandas | 0 | — | — | N/A | N/A | N/A | Active |
| 579 | Anti-pattern | collections, csv, matplotlib, unicodedata | 1 | 0 | 0 | 0.00% | 0.00% | 0.00 | Active |
| 636 | Anti-pattern | matplotlib, numpy, pandas | 1 | 0 | 0 | 0.00% | 0.00% | 0.00 | Active |
| 765 | Anti-pattern | os, pathlib, shutil | 2 | 0 | 0 | 0.00% | 0.00% | 0.00 | Active |
| 771 | Anti-pattern | csv, os, pathlib, re | 4 | 2 | 1 | 50.00% | 25.00% | -25.00 | Active |
| 857 | Anti-pattern | glob, os, shutil, time, warnings | 2 | 0 | 0 | 0.00% | 0.00% | 0.00 | Active |
| 928 | Positive | collections, itertools, string | 0 | — | — | N/A | N/A | N/A | Active |
| 952 | Anti-pattern | datetime, pandas, random | 0 | — | — | N/A | N/A | N/A | Active |
| 963 | Positive | glob, os, pathlib, zipfile | 2 | 2 | 2 | 100.00% | 100.00% | 0.00 | Active |
| 1004 | Positive | collections, matplotlib, re, urllib | 0 | — | — | N/A | N/A | N/A | Active |
| 1057 | Anti-pattern | itertools, numpy, pandas | 5 | 0 | 0 | 0.00% | 0.00% | 0.00 | Retired |
| 1137 | Positive | bs4, json, re, requests | 0 | — | — | N/A | N/A | N/A | Active |

Only three rules reached five observations. Rule 454 fell from 3/7 to 2/7. Rule 1057 had 0/5 in both samples and triggered the zero-baseline guard. Rule 532 stayed at 1/9 and remained active. None of the three improved. Of 22 active rules, 11 had no observations and 10 had one to four. The latter ten include 19 and 771, whose small samples had lower rates than M4. The minimum exposure requirement prevented retiring them. The 22 active rules formed the single frozen candidate `036b25ad92b9a85a8f4b20ea5e6a6222bf97d9d0b557e5a3c3b221b269f0915a`. Eligibility to enter the paired gate is distinct from evidence of a benefit.

## Paired gate on 16 registered EVOLUTION anchors

Each round paired Harness (A) with the same frozen candidate (B). The schedule alternated the leading arm across tasks and reversed the order in round two. Both rounds used all 16 IDs. The registered rule requires zero regressions and a strictly positive net gain in each round, plus at least one gain on the same ID in both rounds.

| Round | A | B | Gains | Regressions | Net |
| --- | --- | --- | --- | --- | --- |
| 1 | 4/16 | 5/16 | 763 | none | 1 |
| 2 | 4/16 | 4/16 | none | none | 0 |

No gain repeated. A/A disagreement was 0/16 (0.00%). B/B disagreed only on 763, or 1/16 (6.25%).

| Anchor | A1 | B1 | A2 | B2 | B sources in both rounds |
| --- | --- | --- | --- | --- | --- |
| 654 | F | F | F | F | — |
| 513 | F | F | F | F | 553, 532 |
| 560 | F | F | F | F | 532, 120 |
| 399 | F | F | F | F | — |
| 574 | F | F | F | F | — |
| 879 | P | P | P | P | 477, 161 |
| 763 | F | P | F | F | — |
| 870 | P | P | P | P | 553, 765 |
| 678 | P | P | P | P | 123 |
| 1129 | F | F | F | F | — |
| 147 | F | F | F | F | — |
| 990 | P | P | P | P | — |
| 273 | F | F | F | F | — |
| 785 | F | F | F | F | 771 |
| 326 | F | F | F | F | — |
| 1006 | F | F | F | F | 19, 1137 |

P and F denote final EVOLUTION pass and fail. The B sources column lists one saved selection used in both rounds. All 16 B2 snapshots matched B1, including nine empty selections. B2 used zero new retrieval requests. Each A run used no memory.

| Memory delivered to B | Round | Tasks | A passes | B passes | Gained IDs | Lost IDs |
| --- | --- | --- | --- | --- | --- | --- |
| Yes | 1 | 7 | 3 | 3 | — | — |
| Yes | 2 | 7 | 3 | 3 | — | — |
| No | 1 | 9 | 1 | 2 | 763 | — |
| No | 2 | 9 | 1 | 1 | — | — |

The seven exposed anchors received 12 rule assignments per round. Six assignments came from rules with zero prior exposures, four from rules with one to four, and two from the single retained rule with at least five observations. A domain match checks the source libraries. It cannot guarantee that a particular exception, empty-input behavior or return type transfers to the target contract.

Anchor 763 received no memory in either round. Across its four executions, the four initial candidate snapshots were all distinct and the four agent-authored self-tests were also all distinct, despite temperature zero. Only B1 passed. This is consistent with sampling variability. The exposure breakdown is descriptive and does not change the registered 16-pair decision.

The transaction for audit `gate-839c24e800f34fc70337` recorded `approved=false` and `nonpositive_gain,no_repeated_gain`. Its summary counts 0 repeated gains and 0 distinct anchor regressions across the rounds, with a net of 0. These counts differ in definition from the per-round changes above. The candidate was marked rejected. No `v1` was published.

### Retrieval and task accounting

| Cohort | Scored pairs | Domain rejected | Below floor in domain | Eligible | Selected | Exposed tasks | Empty snapshots | ZIP outside domain |
| --- | --- | --- | --- | --- | --- | --- | --- | --- |
| calibration | 396 | 145 | 209 | 42 | 38 | 20 | 13 | 0 |
| gate | 192 | 85 | 95 | 12 | 12 | 7 | 9 | 0 |

Domain rejections are counted first, with the score threshold applied to the remainder. The gate row is for B1. The database recorded 38 settled calibration injections and 24 observation-only gate injections. The 16 archived queries were embedded in two batches for B1. A read-only check reconstructed the two initial top-12 lists and compared all 588 fused scores and the final selections against the saved vectors and rankings. No extra provider calls were used.

| Run | Passed | Rate | Self-tests | Repairs | Chat calls | Chat tokens | P95 ms |
| --- | --- | --- | --- | --- | --- | --- | --- |
| calibration | 6/33 | 18.18% | 64 | 31 | 97 | 107831 | 65340.48 |
| a1 | 4/16 | 25.00% | 31 | 15 | 47 | 48607 | 59751.7 |
| b1 | 5/16 | 31.25% | 37 | 21 | 53 | 61575 | 67185.1 |
| a2 | 4/16 | 25.00% | 33 | 17 | 49 | 52693 | 70421.62 |
| b2 | 4/16 | 25.00% | 39 | 23 | 55 | 68951 | 76423.02 |

| Cohort | Failure counts | Failed after a passing self-test | Circuit counts |
| --- | --- | --- | --- |
| calibration | ASSERTION 19, TYPE_OR_VALUE 6, RUNTIME 2 | 17 | repeated_error_signature 10, noop_code_diff_detected 1 |
| a1 | ASSERTION 6, TYPE_OR_VALUE 6 | 8 | repeated_error_signature 4 |
| b1 | ASSERTION 6, TYPE_OR_VALUE 5 | 7 | repeated_error_signature 6 |
| a2 | ASSERTION 6, TYPE_OR_VALUE 6 | 7 | repeated_error_signature 2 |
| b2 | ASSERTION 6, TYPE_OR_VALUE 6 | 6 | repeated_error_signature 5 |

Self-tests count executed checks. Chat calls and tokens exclude judge, embedding and reranking usage. Circuit reasons are reported separately from terminal score categories.

Across the two rounds, A used 32 repairs, 96 chat calls and 101,300 chat tokens (USD 0.069000). B used 44 repairs, 108 chat calls and 130,526 chat tokens (USD 0.086804), plus 36,831 retrieval input tokens (USD 0.003638). For the seven exposed anchors alone, repairs totaled 13 for A and 22 for B. The higher observed resource use came with identical outcomes on those anchors. Different samples also consumed different numbers of tokens on unexposed anchors, so the full cost difference cannot be assigned to memory.

## V2 accounting and verification

The original M5-A ceiling of 620 requests and USD 1.90 covers both experimental versions. V1 left 422 requests and USD 1.792986. Before dispatch, the dry run protected 286 requests across the three stages. The initial request allocations were 37, 202 and 183. The gate inherited one unused request from distillation and 68 from calibration. Its effective limit was 252. Dollar ceilings stayed separate.

| Stage | Protected requests | Protected USD | Requests / cap | Estimated USD / cap |
| --- | --- | --- | --- | --- |
| distill | 37 | 0.266756 | 36 / 37 | 0.056719 / 0.318085 |
| calibration | 103 | 0.267923 | 134 / 202 | 0.081642 / 0.474901 |
| gate | 146 | 0.439171 | 222 / 252 | 0.159442 / 1.000000 |

The following model totals cover v2 only. Every charge has provider usage. Costs use the same per-request pricing estimates as v1.

| Model | Calls | Input | Output | Estimated USD |
| --- | --- | --- | --- | --- |
| qwen-plus | 301 | 221646 | 118011 | 0.230280 |
| qwen-max | 33 | 25934 | 751 | 0.056672 |
| text-embedding-v4 | 9 | 7332 | 0 | 0.000587 |
| qwen3-rerank | 49 | 102628 | 0 | 0.010264 |
| Total | 392 | 357540 | 118762 | 0.297803 |

| Experiment | Calls | Input | Output | Tokens | Estimated USD |
| --- | --- | --- | --- | --- | --- |
| m5a-v1 | 198 | 124729 | 35895 | 160624 | 0.107014 |
| m5a-v2 | 392 | 357540 | 118762 | 476302 | 0.297803 |
| Combined | 590 | 482269 | 154657 | 636926 | 0.404817 |

All 590 requests were settled. The combined allowance left 30 requests and USD 1.495183 unused. No fallback, Thinking, duplicate trace keys, unresolved reservations or infrastructure failures occurred. Cross-checks linked all 301 v2 solver and self-test requests to recorded steps. Official scoring opened 33 EVOLUTION suites for calibration and 64 for the paired gate. Blind scoring steps retained no code or stderr. Distillation and the preflight opened no suites. No real HELD_OUT data was read or executed.

| Check | V2 result |
| --- | --- |
| Offline `make check` | 334 passed, 19 environment-dependent checks skipped |
| Full `make check` with Docker, PostgreSQL and Redis | 383 passed |
| `make test-infra` | 40 passed |
| `make test-chaos` | 7 passed, including five SIGKILL cases |
| `make test-rsi` | 176 passed |

These test sets overlap. The suites include synthetic injection, empty-selection replay, historical baseline validation, positive-tie and zero-baseline boundaries, idempotent settlement, ledger carry-over and read-only four-arm tests. The v1 evidence checksums and logical fingerprint of its eight PostgreSQL tables matched the pre-run snapshot. The two experiment roots are `outputs/m5/m5a-v1/` and `outputs/m5/m5a-v2/`. The corresponding schemas are `vf_m5a_v1` and `vf_m5a_v2`. The independent verification scripts and full sanitized terminal record are under `outputs/m5/review-v2/`. The project public tables stayed empty and the managed sandbox count returned to zero.

# M5-B | The rejected bank and production v0 agreed on all 49 blind outcomes

**Zero-shot passed 12/49. Production v0, Naive Memory and the rejected shadow bank each passed 11/49.** Against production, the shadow arm added no passes and lost none. It cost an estimated USD 0.011983 more (+11.92%) and used 114,329 more tokens across services. Production remains at `v0`. The rejected candidate remains ineligible for promotion.

## One sealed cohort, four complete workflows

| Arm | Passed | Pass@1 | Calls incl. retrieval | All tokens | Est. USD | Solver P95 (ms) |
| --- | --- | --- | --- | --- | --- | --- |
| Zero-shot | 12/49 | 24.49% | 49 | 33,646 | 0.028153 | 16163.77 |
| Harness v0 | 11/49 | 22.45% | 145 | 146,893 | 0.100523 | 64227.22 |
| Naive | 11/49 | 22.45% | 140 | 148,218 | 0.098702 | 51230.20 |
| Shadow | 11/49 | 22.45% | 199 | 261,222 | 0.112506 | 59595.99 |

Each arm produced one final candidate per task. Pass@1 counts the final blind result after the allowed online work. Each workflow generated its own initial candidate. No workflow used a blind result to select or repair an answer. All tokens and costs include the shadow arm's embedding and reranking requests. Solver P95 is the 47th of 49 ordered elapsed times from task start through scoring, in milliseconds. It excludes scheduling delays and the separately measured retrieval stage. The single process ran for 36 min 21 s from 15:20:36 to 15:56:57 UTC on 2026-12-13.

| Run ID | Treatment | Experience source |
| --- | --- | --- |
| `m5b-zero` | Zero-shot | No self-test or memory |
| `m5b-production` | Harness / Production Gated RSI = v0 | Self-test and repair with no memory after rejection |
| `m5b-naive` | Naive Memory | 33 raw EVOLUTION observations in `naive-v1`, ranked by library and lexical overlap without distillation or a quality gate |
| `m5b-shadow` | Shadow Counterfactual: Gate-Rejected m5a-v2 | 22 frozen rules, exposed only as `SHADOW_REJECTED_NOT_PROMOTED` |

Both memory arms applied the same safety checks and 1,200-byte low-trust context limit. Agent-authored self-tests used only the public specification. The shadow path used read-only PostgreSQL transactions with rejection checks. The normal production lookup continued to deny the rejected version.

## Paired outcomes and the gate decision

A gain means the destination arm passed where the starting arm failed. A regression reverses that outcome.

| From | To | Gains | Regressions | Net | Both pass | Both fail |
| --- | --- | --- | --- | --- | --- | --- |
| Zero-shot | Harness v0 | 0 | 1 | -1 | 11 | 37 |
| Zero-shot | Naive | 0 | 1 | -1 | 11 | 37 |
| Zero-shot | Shadow | 0 | 1 | -1 | 11 | 37 |
| Harness v0 | Naive | 1 | 1 | 0 | 10 | 37 |
| Harness v0 | Shadow | 0 | 0 | 0 | 11 | 38 |
| Naive | Shadow | 1 | 1 | 0 | 10 | 37 |

All 11 tasks passed by production also passed in Zero-shot. Naive Memory and production tied on the total but exchanged one pass in each direction. Production and shadow agreed on 11 passes and 38 failures.

| Shadow exposure | Pairs | Production passes | Shadow passes | Gains | Regressions |
| --- | --- | --- | --- | --- | --- |
| At least one rule | 23 | 6 | 6 | 0 | 0 |
| Empty selection | 26 | 5 | 5 | 0 | 0 |

The EVOLUTION gate required positive net gain with zero regressions in each round and at least one repeated gain. Audit `gate-839c24e800f34fc70337` rejected the candidate for `nonpositive_gain,no_repeated_gain`. The blind comparison supports withholding promotion because it found no incremental passes, even among the 23 exposed pairs. There is no evidence here of a regression prevented by the gate. With one rejected bank and one blind run we cannot estimate the gate's general classification accuracy or prove equivalence. Temperature zero permits sampling variation, and exposure depends on retrieval. These comparisons describe complete workflows. They cannot isolate a causal effect of memory or repair. No blind result changes the recorded decision.

## Retrieval coverage and overhead

The shadow arm embedded 49 queries in five batches with `text-embedding-v4`. PostgreSQL considered up to 12 full-text matches and the best 12 exact cosine matches in 1,024 dimensions. The initial score weights were 35% FTS, 35% vector, 20% library Jaccard and 10% utility. The top 12 candidates per query went to `qwen3-rerank`. Final ordering used 70% rerank and 30% initial score with stable `exp_id` ties. The library domain check included the special ZIP requirement. The minimum rerank score was 0.35.

Across 588 scored pairs, 228 failed the domain check and another 306 fell below the score floor. Of the 54 eligible pairs, 48 survived the three-rule cap. Those assignments used 15 distinct rules. The counts for zero, one, two and three rules were 26, 6, 9 and 8 tasks respectively. Naive Memory supplied three observations on all 49 tasks, using 32 distinct observations in 147 assignments. These counts describe selected prompt context. Neither arm wrote utility or injection events to the experience database.

| Retrieval operation | Measurements | Total ms | P95 ms |
| --- | --- | --- | --- |
| Naive selection | 49 | 277.58 | 7.24 |
| Embedding batches | 5 | 1934.50 | 460.17 |
| Shadow selection excluding embedding | 49 | 14660.60 | 337.38 |
| Of which PG recall and checks | 49 | 821.35 | 19.55 |
| Of which reranker request | 49 | 12493.20 | 293.53 |

Shadow selection includes the two component rows and local work. Adding the separate embedding batches gives 16,595.10 ms of total shadow retrieval work, with 112,046 input tokens and USD 0.011068 estimated cost. The PG component includes the frozen bank checks. Timings are complete for all requests. Component percentiles cannot be added to estimate an end-to-end P95.

## Repair, circuit breaking and diagnosis

| Arm | Chat in | Chat out | Chat calls | Chat USD | Self-tests | Repairs | Circuits |
| --- | --- | --- | --- | --- | --- | --- | --- |
| Zero-shot | 15,280 | 18,366 | 49 | 0.028153 | 0 | 0 | 0 |
| Harness v0 | 94,688 | 52,205 | 145 | 0.100523 | 96 | 47 | 16 |
| Naive | 98,950 | 49,268 | 140 | 0.098702 | 91 | 42 | 12 |
| Shadow | 96,967 | 52,209 | 145 | 0.101438 | 96 | 47 | 15 |

All 43 circuit stops were for repeated error signatures. Counts of self-tests refer to actual sandbox executions and exclude generation of the test suite. There were 147 self-test generation calls, 283 test executions and 136 repair calls. The following terminal categories come from score summaries.

| Arm | Assertion | Type or value | Runtime | Syntax | Last self-test passed | Of those, blind failures | Blind passes after last self-test failed |
| --- | --- | --- | --- | --- | --- | --- | --- |
| Zero-shot | 24 | 11 | 2 | 0 | N/A | N/A | N/A |
| Harness v0 | 22 | 13 | 3 | 0 | 31 | 23 | 3 |
| Naive | 19 | 15 | 3 | 1 | 35 | 26 | 2 |
| Shadow | 21 | 13 | 4 | 0 | 32 | 25 | 4 |

For production, 23 of 31 passing final self-tests still ended in a blind failure. Three of the 11 blind passes followed a failing self-test. The last online check was an imperfect proxy in both directions. No private assertion or example was inspected to explain a discrepancy.

### Character-weighted compression

| Subset | Arm | Events | Raw | Compact | Wrapped | Compact saved | Wrapped saved | Flags |
| --- | --- | --- | --- | --- | --- | --- | --- | --- |
| All failed | Harness v0 | 65 | 84,335 | 23,589 | 27,271 | 72.03% | 67.66% | 1 |
| All failed | Naive | 56 | 72,908 | 18,183 | 21,494 | 75.06% | 70.52% | 3 |
| All failed | Shadow | 64 | 110,132 | 22,583 | 26,222 | 79.49% | 76.19% | 1 |
| All failed | Total | 185 | 267,375 | 64,355 | 74,987 | 75.93% | 71.95% | 5 |
| Sent to repair | Harness v0 | 47 | 61,681 | 16,960 | 19,642 | 72.50% | 68.16% | 1 |
| Sent to repair | Naive | 42 | 57,310 | 13,966 | 16,432 | 75.63% | 71.33% | 2 |
| Sent to repair | Shadow | 47 | 77,228 | 16,508 | 19,200 | 78.62% | 75.14% | 1 |
| Sent to repair | Total | 136 | 196,219 | 47,434 | 55,274 | 75.83% | 71.83% | 4 |

Savings use one minus the ratio of summed output characters to summed raw characters. Wrapped sizes include the safety boundary. The repair subset is contained in all failed self-tests. Zero-shot has no denominator and its savings are N/A. Flags record sanitizer detections on public self-test diagnostics. They do not establish that an injection succeeded. These character ratios cannot be interpreted as billed token savings.

## Requests, usage and spending

| Model | Requests | Input tokens | Output tokens | Total tokens | Est. USD |
| --- | --- | --- | --- | --- | --- |
| qwen-plus | 479 | 305,885 | 172,048 | 477,933 | 0.328816 |
| text-embedding-v4 | 5 | 6,927 | 0 | 6,927 | 0.000554 |
| qwen3-rerank | 49 | 105,119 | 0 | 105,119 | 0.010514 |
| Total | 533 | 417,931 | 172,048 | 589,979 | 0.339884 |

The zero-request preflight protected 397 mandatory calls with a USD 1.186894 reservation estimate. Up to 441 optional repairs put the planned maximum at 838 calls. The ledger enforced 882 calls and USD 2.60 for the batch. All 533 requests settled using provider usage. The remaining allowance was 349 calls and USD 2.260116. At the frozen planning rates, 1,000 chat input/output tokens cost USD 0.0004/0.0012. The embedding and rerank input rates were USD 0.00008 and USD 0.0001 per 1,000 tokens. Costs are estimates rounded per request to six decimals. Actual invoice amounts may differ. There were zero fallback, Thinking, judge or distillation calls.

## Pre-registration and verification

The [M5-A commit](https://github.com/Wahuwahuuu/veriflow-agent/commit/01831a7bfa8b7d1155b2a5f09d58fd6a2b429158) passed [VeriFlow CI #6](https://github.com/Wahuwahuuu/veriflow-agent/actions/runs/49124651794) on the first attempt before registration. That commit anchors the accepted production code. The separate runtime digest binds the additional M5-B driver and runtime sources used in this experiment. The pre-registration was written before the HELD_OUT projection existed.

| Frozen input or receipt | Identifier or SHA-256 |
| --- | --- |
| M5-A Git commit | `01831a7bfa8b7d1155b2a5f09d58fd6a2b429158` |
| Runtime bundle | `8a9e9b84852ef572eac6eacf0886e158dcf0a9d14a2be2b72965ff56fd72a69b` |
| Manifest | `befa8fea23f7351cd1f3f86d0671bd22e37cb7a32fc3755821b01166c60120db` |
| Dataset revision | `298d2cc7b96612e15e47313c3603ee124cee0c1f` |
| Source Parquet | `4249a9c44eeac49d7fca73aa97c5ecf1f3561b99596399646b376bc127e3a34e` |
| Sandbox image | `sha256:87f2025be594738b5d82c25fdfaac5260f8121c25882c3cbcd21d2e29137a234` |
| Model settings | `9b3df13c93b3a433f7c74f741cdef47d218638d7b34fd7bc93230468528e81f2` |
| Prompt module | `883c54ab717686c5bb48556e2f144eb8ad54271d5c82753693a089ce8b2332a7` |
| Rejection receipt | `adcbeced3152f1ee38738971d1308d6aaaa9c348ab0c73cfffebe93dbcf06d8c` |
| Naive bank | `a62a238b0e5a45edda74932be5b8cd0fc17d9e5311788a5e602e509e2040e2a6` |
| Rejected bank | `036b25ad92b9a85a8f4b20ea5e6a6222bf97d9d0b557e5a3c3b221b269f0915a` |
| Canonical registration | `f301e41d05d391daff3e0cb0d85f7d70d91d0538b370ac34d7ea2e717e063076` |
| Bound policy including projection and budget | `9a2d75483d3cd1768d6411d242621c89c7fc447ef52ce67121ca7ef95c32f78a` |
| Final aggregate file | `ef99079f663678bb7034635ced770e1d4b41696a390b9dea12222c1b254a2698` |

All four arms used `qwen-plus`, temperature 0, Thinking off, no fallback, zero SDK retries and one application attempt. Online generation was limited to 2,048 output tokens per request. Each task had up to four steps, 16,000 tokens and USD 0.10. The scheduler rotated the first arm at each manifest position with two concurrent solves across the entire cohort. The sandbox used a four-container warm pool with one CPU, 512 MiB, 64 PIDs and a 15-second timeout per execution.

The first official data download timed out before any shard or model request. A runtime-only alternate endpoint delivered the pinned bytes. The projected set had 49 unique tasks and zero overlap with EVOLUTION, reserve or memory sources. It excluded reference solutions. Official test payloads were decoded only at scoring. No task text, candidate, test, assertion or intermediate score was displayed during the run. The run log contained one start, 196 contiguous completion records and one successful close. No restart was needed.

| Verification | Result |
| --- | --- |
| Offline `make check` | 340 passed, 20 environment-dependent skips |
| Full `make check` with Docker, PostgreSQL and Redis | 390 passed |
| `make test-infra` | 40 passed |
| `make test-chaos` | 7 passed |
| `make test-rsi` | 183 passed |

These suites overlap. Tests used synthetic blind fixtures. The sealed experiment lived under `outputs/m5/m5b-blind/`, separate from the API, UI and shared tables. On successful release the same transaction stored the aggregate and cleared candidate code, diffs, error text, signatures and circuit details from the private checkpoint database. All 196 blind checkpoints passed the score-only check. Independent read-only verification reconciled every model call, six pair tables, 98 selection snapshots and 588 ranking records. Both M5-A database fingerprints were unchanged. The final count of managed sandbox containers, including exited containers, was zero. Review logs and checksums are under `outputs/m5/review-b/`.
