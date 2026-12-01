# Exp4 · Incremental index maintenance

Measure DELETE and INSERT maintenance against the initial FILL of the same index. The [manifest](manifest.json) identifies indexes, update groups, source revision and protocol. The primary workloads are BI SF10 and Hetionet v1.0. Copy the [machine configuration](machine.example.json) outside the checkout and supply the required Release build and database paths. The build identifies its source directory through `CMakeCache.txt`; no Git checkout path is needed.

The paper's run used engine revision `a092cda7`, which the manifest records as `engine_commit`, with two harness changes applied. The runner builds the later `PathFold/` tree shipped here, which already contains both. One is the benchmark thread count (`NEUG_INC_BENCHMARK_THREADS`). The other is the BI4 session: spec `bi4c` with definition [`bi4c/index.cypher`](../../../PathFold/tests/inc/index/bi/bi4c/index.cypher), run through `bench_bi_all` and `verify_bi_all`. That session fills `ROOT_POST`, `BI4_FORUM_COUNTRY_MEMBERS` and `BI4_MESSAGE_COUNT` once and times the two BI4 indexes over 8 update groups. `ROOT_POST` is timed with BI3. Exp-1 uses `bi4/index.cypher`, which defines only the forum-country index. The runner refuses any definition whose hash differs from the manifest.

At 1%, 5%, 10% and 15%, sample each physical edge table independently. For a nonempty table of size N, take min(N, max(1, floor(N × percentage / 100))) edges. Preserve parallel edges and properties. Draw a fixed 15% sample and use nested prefixes at the smaller fractions. The seed is 42 + 104729 × group ordinal + 7919 × physical-table ordinal.

Delete the sample and reinsert the same edges in each round. Verify graph restoration outside timing. Add callback and deferred refresh time for each operation and divide by that session’s initial FILL time. The four-round protocol uses one warmup and three formal rounds. Report the mean and sample standard deviation. Database lifecycle, edge sampling and fingerprint checks fall outside maintenance timing.

```bash
python3 experiments/exp-4/scripts/run_index_updates.py --config /path/to/machine.json --plan --workloads bi hetionet --performance-only
python3 experiments/exp-4/scripts/run_index_updates.py --config /path/to/machine.json --check-inputs --workloads bi hetionet --performance-only
python3 experiments/exp-4/scripts/run_index_updates.py --config /path/to/machine.json --build
python3 experiments/exp-4/scripts/run_index_updates.py --config /path/to/machine.json --check --workloads bi hetionet --performance-only
python3 experiments/exp-4/scripts/run_index_updates.py --config /path/to/machine.json --run --workloads bi hetionet --performance-only --output /path/to/work/exp4-run
python3 experiments/exp-4/scripts/run_index_updates.py --config /path/to/machine.json --verify --output /path/to/work/exp4-run
```

The performance-only mode skips the independent correctness and boundary tests. Omit that flag for a run requiring those checks.
