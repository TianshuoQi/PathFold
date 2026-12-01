#!/usr/bin/env python3
"""Import the shared TPC-H graph CSV layout into a fresh Kuzu database."""
from __future__ import annotations

import argparse
import json
from pathlib import Path
import sys

import kuzu
import yaml

REPO = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(REPO / "Kuzu/scripts/import"))
from import_mapped_sf1 import schema_specs  # noqa: E402


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--csv-dir", type=Path, required=True)
    parser.add_argument("--database", type=Path, required=True)
    parser.add_argument("--threads", type=int, default=8)
    parser.add_argument("--buffer-pool-gib", type=int, default=0)
    args = parser.parse_args()
    if args.database.exists():
        parser.error(f"database already exists: {args.database}")
    if args.threads < 1:
        parser.error("--threads must be positive")
    if args.buffer_pool_gib < 0:
        parser.error("--buffer-pool-gib must be nonnegative")
    graph = yaml.safe_load((REPO / "NeuG/scripts/import/configs/tpch/graph-tpch.yaml").read_text())
    nodes, edges = schema_specs(graph)
    input_files = {
        "Region": "region.csv", "Nation": "nation.csv", "Supplier": "supplier.csv",
        "Customer": "customer.csv", "Part": "part.csv", "PartSupp": "partsupp.csv",
        "Orders": "orders.csv", "Lineitem": "lineitem.csv",
        "N_REGION": "nation_region.csv", "S_NATION": "supplier_nation.csv",
        "C_NATION": "customer_nation.csv", "PS_PART": "partsupp_part.csv",
        "PS_SUPP": "partsupp_supplier.csv", "O_CUST": "orders_customer.csv",
        "L_ORDER": "lineitem_order.csv", "L_PART": "lineitem_part.csv",
        "L_SUPP": "lineitem_supplier.csv", "L_PS": "lineitem_partsupp.csv",
    }
    missing = [name for name in input_files.values() if not (args.csv_dir / name).is_file()]
    if missing:
        parser.error(f"missing CSV files: {missing}")
    args.database.parent.mkdir(parents=True, exist_ok=True)
    db = kuzu.Database(str(args.database), max_num_threads=args.threads,
                       buffer_pool_size=args.buffer_pool_gib * 1024**3)
    conn = kuzu.Connection(db, num_threads=args.threads)
    counts = {}
    for name, spec in nodes.items():
        columns = ", ".join(f"{column} {kind}" for column, kind in spec["properties"])
        conn.execute(f"CREATE NODE TABLE {name} ({columns}, PRIMARY KEY(id))")
    for name, spec in edges.items():
        source, target = spec["pairs"][0]
        conn.execute(f"CREATE REL TABLE {name} (FROM {source} TO {target})")
    for name in [*nodes, *edges]:
        path = (args.csv_dir / input_files[name]).resolve()
        conn.execute(f"COPY {name} FROM '{path}' (HEADER=true, DELIM='|')")
        count_query = (f"MATCH (n:{name}) RETURN count(*)" if name in nodes
                       else f"MATCH ()-[r:{name}]->() RETURN count(*)")
        counts[name] = conn.execute(count_query).get_next()[0]
        print(f"{name}: {counts[name]}", flush=True)
    print(json.dumps({"database": str(args.database), "counts": counts}, indent=2))


if __name__ == "__main__":
    main()
