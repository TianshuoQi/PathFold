# NeuG workload mapping

Scale selects the data and parameters without changing the query directory. Pass the database path through `--db-dir`.

| Dataset | Query directory | Parameter directory |
| --- | --- | --- |
| LDBC SNB BI | `ldbc-bi` | `parameters/bi-<scale>/` |
| LSQB | `lsqb` | No parameters |
| FinBench | `finbench` | `parameters/finbench-<scale>/` |
| Hetionet | `hetionet` | No parameters |
| TPC-H | `tpch` | `parameters/tpch-<scale>/` |

Paths are relative to the repository root. Experiment configuration determines the executed query set. The presence of a query file does not mean that query belongs to the formal results. See [running queries](run-queries.md).
