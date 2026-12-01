# Running Exp‑5

Run these commands from the root of this repository with the matching PathFold engine checkout.

## Build and configuration

Build the helpers from the same PathFold source used for the SF1 imports. Put the four executables and their matching shared libraries in one directory. Both measurement stages use this directory.

```bash
pathfold=/path/to/PathFold
exp5="$PWD/experiments/exp-5"
build=/path/to/pathfold-build
engine=/path/to/pathfold-exp5-bin

cmake -S "$pathfold" -B "$build" -DCMAKE_BUILD_TYPE=Release -DBUILD_EXAMPLES=ON
cmake --build "$build" --target enumerate_bi_history estimate_index_queries \
  check_index_rewrites benchmark_index_queries
mkdir -p "$engine"
cp "$build/examples/cpp/"{enumerate_bi_history,estimate_index_queries,check_index_rewrites,benchmark_index_queries} "$engine/"
cp -L "$build/src/libneug.so" "$engine/"
python3 -m pip install -r "$exp5/scripts/selection/requirements.txt"
export INMEM_ENGINE="$engine" SF1_ENGINE="$engine"
```

Install the engine's other shared library dependencies in the same runtime environment. The exact OPT implementation in `optalg/` uses NumPy. OR‑Tools is used by the optional CP‑SAT comparison.

## Prepare inputs

Import independent, index-free BI and LSQB SF1 databases using the [NeuG import guide](../../../NeuG/docs/import/sf-datasets.md). Preserve the source database for copying. Keep these databases, generated metadata, and all run outputs outside the checkout.

| Environment variable | Prepared input directory |
| --- | --- |
| `INMEM_BI_INPUT` | `config.json`, `source-statistics/schema.yaml`, `source-statistics/statistics.json`, `source-statistics/input.json`, and `source-capacity/evidence.json` with its hashed capacity-probe inputs. These describe the BI SF1 source schema, cardinality statistics, semantic constraints, and physical label capacity. |
| `INMEM_LSQB_SOURCE` | `prepare/job.json` and `prepare/history.json` from the [LSQB workload inputs](../inputs/lsqb-history/), independently collected `prepare/schema.yaml` and `prepare/statistics.json`, `prepare/baseline-binding.json` with its matching metadata-only probe input and output, and the generation limits under `limits` in `plans/prepared.json`. |

The source collection and metadata contracts are described in [the selection package](selection/README.md). Keep evidence files and their referenced inputs together when preparing or transferring them. The BI pipeline reads the [bundled history](../inputs/bi-history/) unless `INMEM_BI_HISTORY` is set. The BI and LSQB generation-specific Python modules are bundled under `generators/` and share the unchanged helpers in this package. Both workflows use the same native engine build.

## Run selection and measure SF1

Use a fresh output directory for each workload. The fourth argument to `chain.sh` selects the CPU for one-core Greedy, OPT, and FRQ timing. The pipeline writes prepared deployment inputs and per-budget cost models for the measurement step.

```bash
export INMEM_BI_INPUT=/path/to/prepared-bi
export INMEM_LSQB_SOURCE=/path/to/prepared-lsqb
bash "$exp5/scripts/chain.sh" bi /path/to/exp5-run/bi-selection 16
bash "$exp5/scripts/chain.sh" lsqb /path/to/exp5-run/lsqb-selection 16

bash "$exp5/scripts/run_sf1_lab.sh" bi /path/to/exp5-run/bi-runtime \
  /path/to/bi-sf1 /path/to/exp5-run/bi-selection "$INMEM_BI_INPUT/source-statistics/input.json"
bash "$exp5/scripts/run_sf1_lab.sh" lsqb /path/to/exp5-run/lsqb-runtime \
  /path/to/lsqb-sf1 /path/to/exp5-run/lsqb-selection /path/to/lsqb-native-limits.json
```

The native limits JSON for each measurement must contain the `statistics_collection_limits` used to prepare its SF1 workload. The runtime command compares every selection's answers against a fresh baseline and puts the samples, typed answer checks, and selected indexes in the run directory.

## Summarize runtime measurements

Run the [SF1 summarizer](summarize_sf1.py) on each completed runtime directory.

```bash
python3 "$exp5/scripts/summarize_sf1.py" /path/to/exp5-run/lsqb-runtime \
  > /path/to/exp5-run/lsqb-summary.json
```

For each method and query, process the budgets in ascending order. Use the fresh index-free baseline time when a selection leaves the original query unchanged. If a selection uses the same rewritten Cypher as an earlier budget, reuse that earlier median. Each row reports the frequency-weighted mean both with reuse (`reuse_ms`) and with the timings measured at that budget (`raw_ms`).

## Test the selection package

The `selection/` package here is the Exp-5 copy. Some of its tests read engine-side inputs, such as query templates, the Hetionet enumeration archive, audited C++ sources and fixtures under `tests/unittest/`. They find these in `PathFold/` at the repository root, or in the directory named by `PATHFOLD_SOURCE`. Without an engine tree, those tests are skipped.

```bash
python3 -m pip install -r "$exp5/scripts/selection/requirements.txt" pytest
cd "$exp5/scripts" && python3 -m pytest -q selection/tests
```
