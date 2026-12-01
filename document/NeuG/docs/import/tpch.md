# Import TPC-H for NeuG

`NeuG/scripts/import/prepare_tpch.py` converts the eight TPC-H `dbgen` `.tbl` files into eight vertex CSVs and ten edge CSVs. Each foreign key becomes a MANY_TO_ONE edge. All three systems read the same CSV files. Composite Lineitem and PartSupp keys use `l_orderkey * 8 + l_linenumber` and `ps_partkey * 1000000000 + ps_suppkey`, respectively. The graph schema is in `NeuG/scripts/import/configs/tpch/graph-tpch.yaml`.

```bash
python3 NeuG/scripts/import/prepare_tpch.py \
  --tbl-dir /path/to/tpch-tbl --out-dir /path/to/tpch-csv
python3 experiments/exp-1/part1/scripts/run_exp1_tpch.py --root-dir /path/to/root \
  --dataset tpch-sf10 --purpose formal --stage import \
  --source-csv /path/to/tpch-csv \
  --neo4j-home /path/to/neo4j --java-home /path/to/jre \
  --bulk-loader /path/to/neug-build/tools/utils/bulk_loader
```

The importer stores the pristine NeuG graph as baseline and makes an offline optimized copy. Optimized indexes are built during measurement without changing baseline. See [Exp1 Part1](../../../experiments/exp-1/part1/README.md) for output locations and measurement commands.
