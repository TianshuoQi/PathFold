# Exp6 · NeuG scalability

Run BI and TPC-H at SF1, SF3, SF10 and SF30 with a separate database and output directory for each scale. Use ten fixed groups, one warmup and three formal executions per group. Build all shared structures before timing and refresh parameter-dependent structures once per group. Record engine and resource settings for every scale.

## TPC-H

Prepare the eight dbgen tables and convert them to graph CSVs. The runner measures 15 queries in the optimized store. Query, setup and import default to 1, 64 and 64 threads, respectively. Repeat the example with each scale’s own files and run ID.

```bash
python3 NeuG/scripts/import/generate_tpch_tbl.py \
  --sf 30 --out-dir /path/to/tpch/sf30/tbl --duckdb /path/to/tpch/sf30/reference.duckdb
python3 NeuG/scripts/import/prepare_tpch.py \
  --tbl-dir /path/to/tpch/sf30/tbl --out-dir /path/to/tpch/sf30/graph-csv
python3 experiments/exp-6/scripts/prepare_exp6_tpch_parameters.py --check
python3 experiments/exp-6/scripts/run_exp6_tpch_neug.py \
  --scale sf1 --stage plan --root-dir /path/to/work --run-id sf1-formal
python3 experiments/exp-6/scripts/run_exp6_tpch_neug.py \
  --scale sf1 --stage import --root-dir /path/to/work --run-id sf1-formal \
  --source-csv /path/to/tpch/sf1/graph-csv \
  --bulk-loader /path/to/neug/build/tools/utils/bulk_loader
python3 experiments/exp-6/scripts/run_exp6_tpch_neug.py \
  --scale sf1 --stage run --root-dir /path/to/work --run-id sf1-formal \
  --neug-root /path/to/neug --neug-build-dir /path/to/neug/build
```

After the four runs pass acceptance, summarize measurements and construction costs in an external directory.

```bash
python3 experiments/exp-6/scripts/summarize_exp6_tpch_neug.py \
  --root /path/to/work --sf1-run-id sf1-formal --sf3-run-id sf3-formal \
  --sf10-run-id sf10-formal --sf30-run-id sf30-formal \
  --output-dir /path/to/results/exp6
python3 experiments/exp-6/scripts/summarize_exp6_tpch_neug_index_costs.py \
  --root /path/to/work --scale-run 1:sf1-formal --scale-run 3:sf3-formal \
  --scale-run 10:sf10-formal --scale-run 30:sf30-formal \
  --output-dir /path/to/results/exp6
```

## BI

The [protocol](query-protocol.json) fixes 17 queries, one query thread and 64 FILL threads. Use `--stage plan` to inspect inputs before measurement. The [three-group baseline selections](bi-3param/) use one warmup and one formal execution. Pair baseline and optimized groups when reporting speedups.

```bash
python3 experiments/exp-6/scripts/run_exp6_neug_optimized.py \
  --scale sf3 --stage optimized --root-dir /path/to/work \
  --source-db /path/to/sf3/bi-clean \
  --engine-src /path/to/neug --build-dir /path/to/neug/build \
  --threads 1 --setup-threads 64 --profile-index-costs \
  --skip-fill-maintainers --single-connection --run-id formal
python3 experiments/exp-6/scripts/summarize_exp6_neug_run.py \
  --root /path/to/work/experiments/exp6/neug --run-id formal \
  --output-dir /path/to/results/exp6 --require-complete
```

For BI SF30 checkpoint allocation, use the [storage mapping](../exp-2/sources/storage/bi-sf10-manifest.json) and a closed optimized database.

```bash
python3 experiments/exp-6/scripts/measure_exp6_bi_sf30_index_size.py \
  --database /path/to/bi-sf30/optimized --run-dir /path/to/bi-sf30/run \
  --engine-src /path/to/neug --engine-build-dir /path/to/neug/build \
  --engine-commit "$(git -C /path/to/neug rev-parse HEAD)" \
  --experiment-dir /path/to/results/exp6 --output-dir /path/to/results/exp6/index-size
```
