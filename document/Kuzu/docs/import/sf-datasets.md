# Import data into Kuzu

Supply input data, target database, and output paths explicitly. Keep databases and source graphs outside this repository. Use a separate target for each scale of a workload, with the corresponding parameters and counts.

| Dataset | Import entry point |
| --- | --- |
| BI | [import_ldbc.py](../../scripts/import/import_ldbc.py) |
| LSQB / FinBench | [import_mapped_sf1.py](../../scripts/import/import_mapped_sf1.py) |
| Hetionet | [import_hetionet.py](../../scripts/import/import_hetionet.py) |
| TPC-H | [import_tpch.py](../../scripts/import/import_tpch.py) |

## Input and schema

BI uses the LDBC SNB BI composite-projected-fk initial snapshot. LSQB uses the projected-fk graph, FinBench uses a snapshot, Hetionet uses v1.0 source data, and TPC-H uses the graph CSVs that `NeuG/scripts/import/prepare_tpch.py` converts from `dbgen` `.tbl` files. Decompress the CSV input and match its column order or explicit mapping to the import schema.
Create each target with the corresponding engine version. Do not open the same target concurrently for import and inspection.

## Example

Run from the repository root and replace the example paths.

```bash
python3 Kuzu/scripts/import/import_ldbc.py bi \
  --source-dir /path/to/bi/initial_snapshot --target /path/to/kuzu-bi \
  --threads 8
```

See each script's `--help` for other datasets. Import threads are independent of query threads. Use an empty or absent target directory, and use overwrite options only when rebuilding is intended.

## Completion checks

Check nodes, relationships, labels or tables, property types, primary keys, and base indexes. Counts must match the selected scale while preserving parallel edges and nulls. Close the source database before copying an independent optimized store. Materialization writes to the optimized store only. Import completion does not imply that optimization indexes have been built. See the [experiment protocols](../../../experiments/README.md) for formal measurement.
