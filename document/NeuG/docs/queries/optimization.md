# NeuG queries and indexes

The `baseline`, `index`, and `optimized` directories under `queries/` correspond to the same datasets. Statements in the index directory define materialized properties, helper relationships, or graph projections. These are precomputed structures for the queries and may differ from native indexes provided by the engine.

| Dataset | Main precomputed structures |
| --- | --- |
| BI | Reply-chain root posts, message and interaction counts, country mapping, and parameter-window aggregates |
| LSQB | Multihop pattern counts and intermediate associations |
| FinBench | Relationship aggregates, counts, amounts, and risk-propagation structures within time windows |
| Hetionet | Prefix counts and shared subpatterns for multihop paths |
| TPC-H | Join attributes pushed onto orders, suppliers and parts, and per-parameter-group revenue and count aggregates |

Preserve duplicate rows, path multiplicity, filters, and null semantics when building these structures. Build shared structures once and refresh parameterized structures for each input group. Do not overwrite a materialized property while another parameter group still uses it. Prepare the complete workload in an optimized database separate from the baseline.

Report construction and query times separately. Weight calculations and graph projections inside a query belong to its query timing. The [experiment overview](../../../experiments/README.md) specifies thread settings, samples, and correctness comparisons.

## Rewritten by the engine

For NeuG the runners pass the original query text, and the engine rewrites it with the indexes built for the query.