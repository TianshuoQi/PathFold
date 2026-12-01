# Exp3 · NeuG query rewriting

Freeze 71 inputs across BI (17), LSQB Q1–Q7 (7), FinBench (6), Hetionet (26) and TPC-H (15). Use SF1 and the full Hetionet v1.0 graph. Prepare separate baseline and optimized databases. Install the full workload index set before opening the databases read-only. Bind identical parameters on both sides.

Build parameter-dependent FILLs with the parameter values in the frozen query. LSQB Q3 requires the [Person.countryId setup](../../NeuG/queries/index/lsqb/q3/index.cypher). To select a database prepared for a specific query, set its `case_database_overrides` entry in the configuration, for example `{"bi-bi13": {"optimized": "/path/to/bi13-indexed"}}`.

Copy the [configuration](config.example.json) outside the checkout. Set its manifest, source, build and database paths. The dry run checks inputs, hashes and expected index targets. The measurement verifies the engine revision and compares complete results.

```bash
python3 experiments/exp-3/scripts/freeze_inputs.py \
  --out /path/to/exp3-inputs/manifest.json

python3 experiments/exp-3/scripts/measure_sf1.py \
  --config /path/to/exp3-config.json --dry-run

python3 experiments/exp-3/scripts/measure_sf1.py \
  --config /path/to/exp3-config.json --run \
  --expected-commit FULL_40_CHARACTER_NEUG_COMMIT \
  --output /path/to/exp3-results
```

A fresh optimized process records a cold request, one warmup, three formal compilations and a cache hit. Trailing newlines distinguish the compilation requests. Sum the native rewrite events within each compilation. Report request latency, including result retrieval, separately. The formal mean uses only the three accepted rewrite samples. Record the engine build, query threads, affinity and maintainer settings with the output.

To isolate rewrite candidates in an existing optimized database, specify the query and allowed targets. Keep each candidate run in a separate output directory.

```bash
python3 experiments/exp-3/scripts/measure_existing_candidates.py \
  --config /path/to/exp3-config.json --case bi-bi17 \
  --allow-targets ROOT_POST \
  --expected-commit FULL_40_CHARACTER_NEUG_COMMIT \
  --output /path/to/exp3-bi17-candidates --dry-run

python3 experiments/exp-3/scripts/measure_existing_candidates.py \
  --config /path/to/exp3-config.json --case bi-bi17 \
  --allow-targets ROOT_POST \
  --expected-commit FULL_40_CHARACTER_NEUG_COMMIT \
  --output /path/to/exp3-bi17-candidates
```
