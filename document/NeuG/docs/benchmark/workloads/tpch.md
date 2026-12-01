# NeuG TPC-H queries

Exp1 Part1 compares baseline and optimized execution of 15 TPC-H queries across NeuG, Neo4j, and Kuzu at SF10. See [Exp1 Part1](../../../../experiments/exp-1/part1/README.md) for the protocol and three-system entry point. Exp6 runs the same 15 optimized queries at SF1, SF3, SF10, and SF30. See [Exp6](../../../../experiments/exp-6/README.md). Exp6 records repeated-result consistency and the absence of a baseline comparison.

The 15 NeuG queries are in `NeuG/queries/baseline/tpch/q<N>.cypher` and `NeuG/queries/optimized/tpch/q<N>.cypher`. Q2, Q3, Q4, Q5, Q7, Q8, Q10, Q11, Q12, Q13, Q14, Q15, Q18, Q19, and Q20 use the shared FILL set in `NeuG/queries/index/tpch/index.cypher`. Q3, Q12, Q13, Q14, Q15, Q19, and Q20 also run their own `parameter.cypher` for each parameter group.

NeuG uses the same query text for baseline and optimized execution. Baseline sets `NEUG_DISABLE_INDEX_REWRITE=1`; optimized sets it to `0` and uses an independent indexed store. Finish static FILL before timed optimized queries. Build parameter FILL once before the warmup and three timed executions for each group. `run_tpch.py` exits nonzero if FILL or query execution fails; exclude such samples from results.

See [TPC-H import](../../import/tpch.md) for graph schema and CSV conversion. The engine must support DATE expressions, string predicates, SUM after CAST in FILL, and filtering keys without source rows in aggregate rewriting. Parameters come from `parameters/tpch-sf<scale>/experiment-benchmark.csv`.
