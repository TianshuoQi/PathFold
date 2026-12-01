# Neo4j workload mapping

Scale selects data and parameters without changing the query directory. Pass the database path with `--db-dir`.

| Dataset | Query directory | Parameters |
| --- | --- | --- |
| LDBC SNB BI | `ldbc-bi` | `parameters/bi-<scale>/` |
| LSQB | `lsqb` | None |
| FinBench | `finbench` | `parameters/finbench-<scale>/` |
| Hetionet | `hetionet` | None |
| TPC-H | `tpch` | `parameters/tpch-<scale>/` |

Paths are relative to the repository root. Baseline and optimized query files sit directly in their dataset directories.

| Dataset | Compared queries |
| --- | --- |
| BI | 2–6, 8–17, 19–20 (17 queries) |
| LSQB | 1, 2, 4–8 |
| FinBench | TCR6, TCR7, TCR9, TCR10, TCR11, TCR13 |
| TPC-H | 2–5, 7, 8, 10–15, 18–20 |
| Hetionet | All 26 metapath queries |

`queries/index/` groups setup by query number. See the [TPC-H index guide](../../queries/index/tpch/README.md) for shared and parameterized setup. Graph projections, shared setup, and schema statements are helpers rather than separate compared queries. Run BI variants in `queries/variants/` only according to their manifests. See [running queries](run-queries.md).

In Exp1 Part1, BI10's index writes only `Person.countryName`, which the optimized query reads during APOC distance search. BI15, BI19, and BI20 materialize only `KNOWS` edge weights. Their timed optimized queries reproject the GDS graph, run shortest-path search, and retrieve all results. BI15 builds weights once per parameter group, while BI19 can reuse BI14 interaction counts. The corresponding baseline queries calculate weights and project the graph inside query timing.
