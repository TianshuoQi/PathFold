#!/usr/bin/env python3
"""Prepare TPC-H graph CSVs and import a fresh Neo4j offline store."""
from __future__ import annotations

import argparse
import csv
import json
from pathlib import Path

import yaml

from neo4j_admin import run_neo4j_admin

REPO = Path(__file__).resolve().parents[3]
NODE_FILES = {
    "Region": "region.csv", "Nation": "nation.csv", "Supplier": "supplier.csv",
    "Customer": "customer.csv", "Part": "part.csv", "PartSupp": "partsupp.csv",
    "Orders": "orders.csv", "Lineitem": "lineitem.csv",
}
EDGE_FILES = {
    "N_REGION": "nation_region.csv", "S_NATION": "supplier_nation.csv",
    "C_NATION": "customer_nation.csv", "PS_PART": "partsupp_part.csv",
    "PS_SUPP": "partsupp_supplier.csv", "O_CUST": "orders_customer.csv",
    "L_ORDER": "lineitem_order.csv", "L_PART": "lineitem_part.csv",
    "L_SUPP": "lineitem_supplier.csv", "L_PS": "lineitem_partsupp.csv",
}


def neo_type(value: dict) -> str:
    primitive = value.get("primitive_type")
    if primitive:
        return {"DT_SIGNED_INT64": "long", "DT_DOUBLE": "double"}[primitive]
    if "temporal" in value:
        return "date"
    return "string"


def prepare(csv_dir: Path, target: Path) -> tuple[list[str], dict]:
    graph = yaml.safe_load((REPO / "NeuG/scripts/import/configs/tpch/graph-tpch.yaml").read_text())
    schema = graph["schema"]
    prepared = target / "prepared"
    prepared.mkdir(parents=True)
    args = []
    counts = {}
    for vertex in schema["vertex_types"]:
        name = vertex["type_name"]
        source = csv_dir / NODE_FILES[name]
        output = prepared / NODE_FILES[name]
        columns = vertex["properties"]
        header = [f":ID({name})"] + [f"{p['property_name']}:{neo_type(p['property_type'])}" for p in columns] + [":LABEL"]
        with source.open(newline="") as inp, output.open("w", newline="") as out:
            reader = csv.reader(inp, delimiter="|", quoting=csv.QUOTE_NONE)
            writer = csv.writer(out, delimiter="|", quoting=csv.QUOTE_MINIMAL)
            next(reader)
            writer.writerow(header)
            counts[name] = 0
            for row in reader:
                writer.writerow([row[0], *row, name])
                counts[name] += 1
        args.append(f"--nodes={output}")
    for edge in schema["edge_types"]:
        name = edge["type_name"]
        pair = edge["vertex_type_pair_relations"][0]
        source_label, target_label = pair["source_vertex"], pair["destination_vertex"]
        source = csv_dir / EDGE_FILES[name]
        output = prepared / EDGE_FILES[name]
        with source.open(newline="") as inp, output.open("w", newline="") as out:
            reader = csv.reader(inp, delimiter="|", quoting=csv.QUOTE_NONE)
            writer = csv.writer(out, delimiter="|", quoting=csv.QUOTE_MINIMAL)
            next(reader)
            writer.writerow([f":START_ID({source_label})", f":END_ID({target_label})", ":TYPE"])
            counts[name] = 0
            for row in reader:
                writer.writerow([*row, name])
                counts[name] += 1
        args.append(f"--relationships={output}")
    (target / "prepare-report.json").write_text(json.dumps(counts, indent=2) + "\n")
    return args, counts


def main() -> None:
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--csv-dir", type=Path, required=True)
    p.add_argument("--target", type=Path, required=True)
    p.add_argument("--neo4j-home", type=Path, required=True)
    p.add_argument("--java-home", type=Path, required=True)
    p.add_argument("--heap", default="4G")
    args = p.parse_args()
    if args.target.exists():
        p.error(f"target already exists: {args.target}")
    missing = [name for name in [*NODE_FILES.values(), *EDGE_FILES.values()]
               if not (args.csv_dir / name).is_file()]
    if missing:
        p.error(f"missing CSV files: {missing}")
    args.target.mkdir(parents=True)
    conf = args.target / "conf"
    conf.mkdir()
    (args.target / "data").mkdir()
    (args.target / "logs").mkdir()
    (conf / "neo4j.conf").write_text(
        f"server.directories.data={args.target.resolve() / 'data'}\n"
        f"server.directories.logs={args.target.resolve() / 'logs'}\n")
    import_args, counts = prepare(args.csv_dir, args.target)
    run_neo4j_admin(["database", "import", "full", "--id-type=STRING", "--delimiter=|",
                     "--bad-tolerance=0", f"--report-file={args.target / 'import.report'}",
                     *import_args], conf_dir=conf, neo4j_home=args.neo4j_home,
                    java_home=args.java_home, heap_size=args.heap, docker_image=None)
    print(json.dumps(counts, indent=2))


if __name__ == "__main__":
    main()
