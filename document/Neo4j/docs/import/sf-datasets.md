# Import data into Neo4j

Supply input data, target database, and output paths explicitly. Keep databases and source graphs outside this repository. Use a separate target for each scale of a workload, with the corresponding parameters and counts.

| Dataset | Import entry point |
| --- | --- |
| BI | [import_bi.py](../../scripts/import/import_bi.py) |
| LSQB | [import_lsqb.py](../../scripts/import/import_lsqb.py) |
| FinBench | [import_finbench.py](../../scripts/import/import_finbench.py) |
| Hetionet | [import_hetionet.py](../../scripts/import/import_hetionet.py) |
| TPC-H | [import_tpch.py](../../scripts/import/import_tpch.py) |

## Input and schema

BI uses the LDBC SNB BI composite-projected-fk initial snapshot. LSQB uses the projected-fk graph, FinBench uses a snapshot, Hetionet uses v1.0 source data, and TPC-H uses the graph CSVs that `NeuG/scripts/import/prepare_tpch.py` converts from `dbgen` `.tbl` files. Decompress the CSV input and match its column order or explicit mapping to the import schema.
Neo4j uses prepared CSV files and `neo4j-admin`. Stop the target service during offline import.

## Example

Run from the repository root and replace the example paths.

```bash
python3 Neo4j/scripts/import/import_finbench.py \
  --data-dir /path/to/finbench/snapshot --target-dir /path/to/neo4j-finbench \
  --neo4j-home /path/to/neo4j --java-home /path/to/jdk
```

See each script's `--help` for other datasets. Import threads are independent of query threads. Use an empty or absent target directory, and use overwrite options only when rebuilding is intended.

## Completion checks

Check nodes, relationships, labels or tables, property types, primary keys, and base indexes. Counts must match the selected scale while preserving parallel edges and nulls. Close the source database before copying an independent optimized store. Materialization writes to the optimized store only. Import completion does not imply that optimization indexes have been built. See the [experiment protocols](../../../experiments/README.md) for formal measurement.
