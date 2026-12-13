# M1 sandbox latency

Measured 2026-12-12 PST on the remote WSL2 host. No LLM calls, evaluation tasks or provider credentials were used. All groups used the same integer-doubling function and one passing unittest in [bench_perf.py](../scripts/bench_perf.py).

## Reproduce

```sh
make sync-eval
make sandbox-build
make test-docker
make -s bench-docker TRIALS=20
docker ps -aq --filter label=veriflow.managed=true | wc -l
```

The JSON report includes all observations in submission order, failures, error categories and the number of owned containers left after shutdown. The final command checks all managed containers, including exited containers. On a shared daemon, independent live pools can legitimately appear in that last count.

| Setting | Value |
| --- | --- |
| Host | WSL2 Linux x86_64, Python 3.12.3, Docker Desktop Engine 29.5.2, cgroup v2 |
| Docker allocation | 12 logical CPUs, 16,618,622,976 bytes memory |
| Workload | Python 3.11.16, one CPU, 512 MiB memory, 64 PIDs, 64 MiB tmpfs per container |
| Sandbox | `veriflow-sandbox:py311` with 4 slots, one use per container, 15 s acquisition and execution limits |
| Image ID | `sha256:87f2025be594738b5d82c25fdfaac5260f8121c25882c3cbcd21d2e29137a234` |
| Multi-platform base | `python:3.11-slim@sha256:da047cb8f9d1d98e5c070f5300ba9f7274e33b8fc0e5be5ed88740aed1b95ba9` |

### Timing definitions

* **Cold** runs 20 sequential requests. Each acquires a newly launched `docker run -d` container. The image is local. A separate `docker exec -i` uses exactly the same Python invocation and stdin pipeline as the warm cases. This measures just-in-time pool provisioning and excludes image pulls.
* **Warm burst** submits 20 calls together with no inter-arrival delay to a fully preheated pool. Requests beyond the four initial slots can wait for a slot, disposal and replenishment. Each observation measures one request in that burst.
* **Warm steady** submits 20 sequential calls. Before each timer starts, the pool must be back at its full idle target. This models enough think time to finish replenishment. It measures latency on a hit and does not include the resource cost of refilling.

`acquire_wait_ms` includes capacity and ready-container wait, including launch on cold requests. `exec_ms` covers the Docker execution round trip, capture and verdict, including failure inspection when needed. `total_ms` starts before program packaging and ends after synchronous disposal and slot release. Initial pool startup, teardown and subsequent asynchronous refills are outside the per-request timer. The three quantiles are measured independently. Their difference is not a percentile of cleanup time.

P50 is the median. P99 uses nearest rank, so for 20 samples it equals the observed maximum. This small run characterizes these requests and does not establish a production tail-latency guarantee.

## Final implementation, 20 requests per group

All times are milliseconds. The daemon had zero managed containers before and after the benchmark.

| Mode | Acquire P50 | Acquire P99 | Exec P50 | Exec P99 | Total P50 | Total P99 | Failures | Leaks |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| Cold | 297.909 | 327.493 | 178.034 | 198.177 | 626.613 | 653.217 | 0 | 0 |
| Warm burst | 2323.380 | 4642.817 | 231.893 | 249.493 | 2775.932 | 5130.507 | 0 | 0 |
| Warm steady | 0.016 | 0.059 | 179.060 | 190.131 | 327.309 | 342.610 | 0 | 0 |

The steady median fell by 299.304 ms (47.77%) versus cold provisioning. The median execution times were within 2 ms of each other. The steady median of the per-request time left after acquisition and execution was 146.196 ms, including synchronous disposal.

During the burst the first four acquisitions took at most 0.031 ms. The fifth waited 788.415 ms. With a four-container ceiling, the other sixteen calls depended on single-use replacements. The burst measures queuing under simultaneous arrivals. It cannot establish a cold-versus-warm speedup under equal concurrency.

### Refill comparison

The initial implementation replenished missing slots one at a time. The following original measurements predate the change to launch missing slots concurrently.

| Mode | Acquire P50 | Acquire P99 | Exec P50 | Exec P99 | Total P50 | Total P99 | Failures | Leaks |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| Cold | 186.900 | 213.460 | 177.307 | 212.702 | 436.272 | 475.939 | 0 | 0 |
| Warm burst | 1643.076 | 3514.716 | 240.288 | 252.032 | 1975.158 | 3838.196 | 0 | 0 |
| Warm steady | 0.012 | 0.039 | 176.373 | 193.202 | 250.093 | 266.248 | 0 | 0 |

Even the cold median changed between the two full runs. To evaluate replenishment separately, four additional 20-request bursts alternated the order of serial and parallel refill on the same host. The comparison substituted only the refill routine at runtime. All other settings and the burst driver were unchanged.

| Mode | Acquire P50 | Acquire P99 | Exec P50 | Exec P99 | Total P50 | Total P99 | Failures | Leaks |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| 1. Serial | 2606.262 | 5657.470 | 213.738 | 229.130 | 2997.077 | 6069.867 | 0 | 0 |
| 2. Parallel | 2428.368 | 4739.959 | 233.292 | 260.795 | 2904.835 | 5240.952 | 0 | 0 |
| 3. Parallel | 2426.619 | 4832.019 | 235.358 | 253.974 | 2903.154 | 5235.258 | 0 | 0 |
| 4. Serial | 2756.073 | 5910.681 | 222.379 | 254.620 | 3165.599 | 6302.906 | 0 | 0 |

Both parallel runs had lower end-to-end P99 than both serial runs in this comparison. Their execution medians were slightly higher. This supports parallel replenishment on this host while showing that the backlog still dominates burst latency. All 200 observations across the two full runs and the refill comparison passed, with no owned containers left at any teardown.

### Lifecycle and isolation verification

The development-only check with the Docker socket disabled passed 65 tests and skipped the six live tests. With Docker required, `make check` passed all 71 tests. The live suite covered non-root execution, file system and network isolation, CPU and memory settings, PID enforcement, actual OOM detection versus ordinary exit 137 and infrastructure exit 125, capped streams, timeout, concurrent single use, sibling pools and idle replacement.

Three additional live cancellation probes interrupted prewarming, cold acquisition and shutdown with six requests in flight. Each propagated cancellation, restarted successfully and left zero owned containers. The daemon-wide managed count was also zero.

### Architecture checks

Both platforms built from an empty context. The amd64 image passed the live integration suite. A separate `linux/arm64` image was built on the same host against the ARM64 base digest `sha256:8b29ec24b5f3c929a79b55772b95c93311b7133f1cf7fa0a6141ef621f8e3c57`. Emulated execution reported `aarch64`, Python 3.11.16 and UID 10001. All ten core dependencies imported and Matplotlib produced a PNG under `/tmp` with a read-only root and no network. Native Apple Silicon performance was not measured.

<details>
<summary>Final run observations in submission order, milliseconds</summary>

Each entry lists acquire wait / execution / total.

| # | Cold | Warm burst | Warm steady |
| ---: | ---: | ---: | ---: |
| 1 | 283.011 / 166.191 / 593.363 | 0.016 / 239.489 / 510.234 | 0.010 / 183.177 / 330.096 |
| 2 | 281.448 / 182.058 / 609.662 | 0.031 / 240.299 / 569.820 | 0.016 / 183.030 / 330.049 |
| 3 | 287.199 / 176.759 / 607.660 | 0.018 / 220.749 / 459.947 | 0.016 / 182.468 / 325.089 |
| 4 | 303.489 / 176.361 / 627.532 | 0.020 / 240.727 / 559.390 | 0.016 / 172.567 / 316.952 |
| 5 | 287.658 / 180.720 / 615.922 | 788.415 / 203.177 / 1241.857 | 0.018 / 170.363 / 314.301 |
| 6 | 292.270 / 178.017 / 618.057 | 1279.189 / 205.383 / 1731.109 | 0.017 / 184.356 / 329.856 |
| 7 | 308.822 / 174.863 / 635.966 | 1329.148 / 225.359 / 1849.810 | 0.017 / 178.688 / 325.804 |
| 8 | 302.776 / 179.905 / 632.483 | 1329.488 / 229.836 / 1806.239 | 0.016 / 171.926 / 328.814 |
| 9 | 306.834 / 198.177 / 653.217 | 1700.840 / 233.949 / 2141.392 | 0.016 / 185.163 / 342.422 |
| 10 | 302.542 / 176.367 / 627.379 | 2100.564 / 212.299 / 2531.685 | 0.016 / 173.564 / 330.059 |
| 11 | 310.510 / 184.443 / 639.220 | 2546.196 / 235.242 / 3058.854 | 0.016 / 176.194 / 330.934 |
| 12 | 296.921 / 176.118 / 625.847 | 2547.184 / 217.271 / 3020.179 | 0.017 / 177.197 / 332.436 |
| 13 | 314.556 / 176.429 / 639.392 | 2980.797 / 241.090 / 3462.987 | 0.059 / 187.352 / 342.610 |
| 14 | 295.501 / 178.050 / 620.429 | 3021.580 / 240.089 / 3507.780 | 0.023 / 171.064 / 316.058 |
| 15 | 279.322 / 181.961 / 606.908 | 3385.341 / 237.102 / 3808.595 | 0.017 / 169.492 / 311.853 |
| 16 | 299.467 / 185.363 / 637.252 | 3752.962 / 211.491 / 4175.255 | 0.017 / 190.131 / 331.889 |
| 17 | 327.493 / 169.299 / 647.753 | 4182.280 / 208.618 / 4649.171 | 0.016 / 179.432 / 321.688 |
| 18 | 292.305 / 184.114 / 622.463 | 4183.177 / 218.973 / 4688.713 | 0.017 / 168.917 / 319.429 |
| 19 | 298.898 / 182.444 / 632.958 | 4642.143 / 249.416 / 5130.507 | 0.016 / 180.094 / 323.010 |
| 20 | 290.450 / 177.054 / 608.291 | 4642.817 / 249.493 / 5121.576 | 0.016 / 180.756 / 325.008 |

</details>
