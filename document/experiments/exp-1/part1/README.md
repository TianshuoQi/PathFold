# Exp1 Part 1 · Paired query latency

Compare baseline and optimized execution on independent Neo4j, Kuzu and NeuG databases. BI, FinBench, LSQB and TPC-H use SF10. Hetionet uses v1.0. The [manifest](../manifest.json) specifies the supported queries per engine. TPC-H has a separate 15-query entry point.

Copy the [machine template](../machine.example.toml) outside the checkout. Set absolute paths for the databases, results, engines and JDK. The template uses one query thread, 64 NeuG FILL threads, a 128 GiB Kuzu buffer pool and Neo4j heap/page-cache/transaction limits of 160G/32G/160G. To run Kuzu with another number of query threads, for example 32, set `kuzu_threads = 32` in the machine configuration and use a separate results directory; `kuzu_build_threads` sets the threads for index construction only. Install the Python 3.10 dependency and record the PathFold Release build before import or measurement.

```bash
python3 -m pip install -r experiments/requirements.txt
python3 experiments/exp-1/part1/scripts/prepare_exp1_part1_neug.py --config /path/to/machine.toml
```

Use ten fixed groups for parameterized queries, with one warmup and three formal executions per group. Build the full workload’s shared indexes before timing. Build each parameterized structure once per group. Query time includes full result retrieval. Report setup, database lifecycle operations and result comparison separately. Record a one-warmup/one-repeat LSQB Q3 run separately if using that protocol.

```bash
python experiments/_shared/scripts/benchmark/run_query_speedup.py \
  --manifest experiments/exp-1/manifest.json --config /path/to/machine.toml --plan
python experiments/_shared/scripts/benchmark/run_query_speedup.py \
  --manifest experiments/exp-1/manifest.json --config /path/to/machine.toml --run
```

## Index selection per query

The indexes of each query are selected by hand. A NeuG optimized database holds the indexes of the whole workload, so another query's index can also match a query. The manifest therefore lists the selected targets of each NeuG BI query in `rewrite_targets`, and the runner passes them to the engine in `NEUG_INDEX_REWRITE_ALLOW_TARGETS` for that query only. The query text stays the original one, and the rewriter still decides where and how each selected index applies. BI19 reads the reply counts of the BI14 index (`bi14_case1_fwd`, `bi14_case1_rev`).

Check that every selected index is applied with a prepared PathFold build and an index-free BI baseline store. The check copies the store, builds the manifest setup, and writes the applied targets of every query to the output directory. It fails if a selected target is not applied. A BI14 column counts as applied when its mirror is: `bi14_case1_fwd` holds the same counts as `bi14_case2_rev` read from the other end of the KNOWS edge, and likewise `case1_rev`/`case2_fwd`, `case3_fwd`/`case4_rev` and `case3_rev`/`case4_fwd`; the rewriter reads one column of each pair.

```bash
python3 experiments/exp-1/part1/scripts/check_neug_rewrite_targets.py \
  --manifest experiments/exp-1/manifest.json --baseline /path/to/bi/baseline \
  --engine-src /path/to/PathFold --build-dir /path/to/PathFold/build \
  --output /path/to/results/exp1-rewrite-targets
```

## TPC-H

For TPC-H, use graph CSVs derived from the same dbgen tables for both stores. Set the root three levels above `paths.database_root`. The stages below plan, import, measure and summarize the paired run.

```bash
python experiments/exp-1/part1/scripts/run_exp1_tpch.py --root-dir /path/to/root \
  --config /path/to/machine.toml --dataset tpch-sf10 --purpose formal --stage plan
python experiments/exp-1/part1/scripts/run_exp1_tpch.py --root-dir /path/to/root \
  --config /path/to/machine.toml --dataset tpch-sf10 --purpose formal --stage import \
  --source-csv /path/to/tpch-sf10-graph-csv
python experiments/exp-1/part1/scripts/run_exp1_tpch.py --root-dir /path/to/root \
  --config /path/to/machine.toml --dataset tpch-sf10 --purpose formal --stage run \
  --run-id exp1-sf10-01
python experiments/exp-1/part1/scripts/run_exp1_tpch.py --root-dir /path/to/root \
  --config /path/to/machine.toml --dataset tpch-sf10 --purpose formal --stage summary \
  --run-id exp1-sf10-01
```
