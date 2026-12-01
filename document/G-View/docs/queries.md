# Query and view catalogs

| Workload | Queries | View definitions |
| --- | --- | --- |
| BI (17) | [Cypher](../queries/optimized/ldbc-bi/) | [Catalog](../queries/index/ldbc-bi/views.json) |
| LSQB (8) | [Cypher](../queries/optimized/lsqb/) | [Catalog](../queries/index/lsqb/views.json) |
| FinBench TCR (6) | [Cypher](../queries/optimized/finbench/) | [Catalog](../queries/index/finbench/views.json) |
| Hetionet (26) | [Cypher](../queries/optimized/hetionet/) | [Catalog](../queries/index/hetionet/views.json) |
| TPC-H (15) | [Cypher](../queries/optimized/tpch/) | [Catalog](../queries/index/tpch/views.json) |

Each catalog maps query names to required views in `query_views`. Integer record views store entity IDs and counts. Numeric table views preserve floating-point values such as revenue and edge weights. The query reads these rows through JVM-bound parameters. BI15 also uses the shared root-post lookup during view construction.

Static views are built once before the first query. Dynamic definitions are rendered and rebuilt once per parameter group. BI and FinBench use the [Exp1 manifest](../../experiments/exp-1/manifest.json). LSQB and Hetionet use empty bindings. TPC-H uses the selected scale’s parameter CSV. The [catalog generator](../scripts/benchmark/gen_catalog.py) regenerates the four non-BI catalogs and Hetionet query files from the packaged definitions.

For TPC-H, [run_gview_by_query.py](../scripts/benchmark/run_gview_by_query.py) can release large views between queries by starting a separate JVM for each. Supply ten groups per query, the TPC-H parameter CSV, software paths and a common output directory. The workload runner supports measuring a single group. See the [build and run commands](../README.md).
