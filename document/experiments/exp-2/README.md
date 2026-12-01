# Exp2 · NeuG index construction

The [setup plan](setup-plan.json) freezes the source hashes and build order of 55 distinct setups. BI SF10 uses 18, LSQB SF10 uses 7, FinBench SF10 uses 7 and Hetionet v1.0 uses 23. The [query mapping](query-index-map.json) identifies shared structures. The [storage manifests](sources/storage/) describe checkpoint files.

Supply a NeuG Release build, Python bindings and four closed, index-free baseline stores. The runner copies each baseline into an independent optimized database. Provide a JSON configuration with the following paths.

```json
{
  "baselines": {
    "bi": "/path/to/databases/bi-sf10/baseline",
    "lsqb": "/path/to/databases/lsqb-sf10/baseline",
    "finbench": "/path/to/databases/finbench-sf10/baseline",
    "hetionet": "/path/to/databases/hetionet/baseline"
  }
}
```

Inspect the plan, then run each workload in a fresh external output directory.

```bash
python3 experiments/exp-2/scripts/run_index_builds_neug.py --plan
python3 experiments/exp-2/scripts/run_index_builds_neug.py \
  --config /path/to/machine.json --workload bi \
  --output /path/to/results/exp2/bi \
  --engine-src /path/to/neug --build-dir /path/to/neug/build
```

Repeat for `lsqb`, `finbench` and `hetionet`. Build each setup once in dependency order using 64 threads by default. For a small-graph check, use `--threads 1` and keep those runs separate from formal measurements. Parameterized BI setups use group 1. Construction time includes DDL, property initialization, FILL and result consumption. Database copying, opening, closing, graph checks and checkpointing take place outside this interval.

The summarizer reads the four accepted run directories, their common `query-index-map.json` and the parameter hash in the parent directory’s `inputs/hashes.json`.

```bash
python3 experiments/exp-2/scripts/summarize_neug_index_build_run.py \
  --root /path/to/results/exp2 --output-dir /path/to/published/exp2
```
