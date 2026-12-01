# Run Neo4j queries

This guide describes the single-system tools. The [experiment protocols](../../../experiments/README.md) specify the query selection, build order, and timing rules for paper experiments. Run commands from the repository root and replace `/path/to/` with paths on your machine.

## Inputs

Select the query set with `--workload` and an imported database with `--db-dir`. See the [workload mapping](workloads.md) for query directories and scales. Pass parameters explicitly with `--experiment-params`, using the same values and group order for baseline and optimized runs. FinBench parameter groups share one time window (1627020616747 to 1669690342640), one truncation (500 by `TIMESTAMP_DESCENDING`) and the thresholds the indexes read (0 for TCR6 `threshold1`, TCR7 and TCR9); they differ only in the vertex IDs. Each index of TCR6, TCR7, TCR9, TCR10, TCR11 and TCR13 is therefore built once and serves all parameter groups of its query. The runner rejects parameters outside this contract for these queries and for TCR12, which shares its parameter rows with TCR13, because a different window or threshold needs a rebuild.

## Baseline

```bash
python3 Neo4j/scripts/benchmark/run_baseline.py \
  --workload bi-sf1 --queries bi3 \
  --db-dir /path/to/bi-baseline \
  --neo4j-home /path/to/neo4j \
  --java-home /path/to/jdk \
  --experiment-params parameters/bi-sf1/experiment-benchmark.csv \
  --param-count 10 --warmup-count 1 --performance-count 3 \
  --work-dir /path/to/results/baseline
```

## Optimized

Use an independent copy of the baseline database. Setup statements modify that copy.

```bash
python3 Neo4j/scripts/benchmark/run_optimization.py \
  --workload bi-sf1 --queries bi3 \
  --db-dir /path/to/bi-optimized \
  --neo4j-home /path/to/neo4j \
  --java-home /path/to/jdk \
  --experiment-params parameters/bi-sf1/experiment-benchmark.csv \
  --param-count 10 --warmup-count 1 --performance-count 3 \
  --work-dir /path/to/results/optimized
```

The tool finds each query's setup in `queries/index/`. The experiment runner manages shared indexes, parameter-group builds, full-workload preparation, and measurement order across queries. See the Exp1 and Exp6 protocols for formal runs.

## Results and resources

Timing covers query execution and complete result retrieval. Database opening, setup, and output writing are recorded separately. Calculate means only after all formal samples finish, excluding failed or incomplete groups. See the [runtime configuration](../../../experiments/environment.md) for resource settings and timing boundaries, and each script's `--help` for supported options.
