# Exp1 Part 2 · View comparison

Measure 17 BI SF10 queries on independent raw baseline, PathFold and native G-View store copies. Use the same ten parameter groups across methods. The [query inventory](all-queries.md) links each implementation and its setup.

Use [run_baseline.py](scripts/run_baseline.py) with a source database, external root, run ID and Neo4j/JDK/plugin paths. Pass the completed baseline run to [run_pathfold.py](scripts/run_pathfold.py) for the `prepare`, `validate-all`, `measure` and `verify` stages as applicable. Follow the [native G-View instructions](../../../G-View/README.md) with `--workload bi --check-baseline` for the third method.

Build shared structures before timing and refresh parameterized views once per group. Include complete result retrieval and any query-side GDS projection in latency. Keep construction records, correctness comparisons and timed samples separately in the external output directory.
