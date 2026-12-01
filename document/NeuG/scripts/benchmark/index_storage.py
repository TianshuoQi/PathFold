#!/usr/bin/env python3
"""Attribute checkpoint files to NeuG index columns and materialized relations.

Manifest format: {"indexes": {"name": {"columns": [["table", "property"]],
"relations": ["derived_relation"]}}}. Columns on existing tables count only
their own files. Derived relations count both CSR directions, embedded values,
separate columns and their statistics. File sizes are st_size, not RSS or the
size difference between two whole databases. Shared files are deduplicated.
"""
from __future__ import annotations

import argparse
import json
from pathlib import Path

import yaml


def measure(database: Path, manifest: dict) -> dict:
    schema = yaml.safe_load((database / "graph.yaml").read_text())["schema"]
    vertices = {t["type_name"]: t for t in schema["vertex_types"]}
    edges = {t["type_name"]: t for t in schema["edge_types"]}
    checkpoint = database / "checkpoint"
    files = {p.name: p for p in checkpoint.iterdir() if p.is_file()}

    def prefix_files(prefix):
        # The dot boundary matters: col_1 must not include col_10.
        return {n for n in files if n == prefix or n.startswith(prefix + ".")}

    def column_files(table, prop):
        if table in vertices:
            t = vertices[table]
            properties = sorted(t["properties"], key=lambda p: int(p["property_id"]))
            names = [p["property_name"] for p in properties
                     if p["property_name"] not in t["primary_keys"]]
            selected = prefix_files(f"vertex_table_{table}.col_{names.index(prop)}")
        elif table in edges:
            t = edges[table]
            properties = sorted(t["properties"], key=lambda p: int(p["property_id"]))
            names = [p["property_name"] for p in properties]
            index = names.index(prop)
            selected = set()
            for pair in t["vertex_type_pair_relations"]:
                src, dst = pair["source_vertex"], pair["destination_vertex"]
                part = prefix_files(f"e_{src}_{table}_{dst}_data.col_{index}")
                if not part:
                    raise ValueError(f"{table}.{prop}: no separate column files for "
                                     f"{src}->{dst}; bundled properties must be "
                                     "accounted for as a complete derived relation")
                selected.update(part)
        else:
            raise ValueError(f"missing table: {table}")
        if not selected:
            raise ValueError(f"no checkpoint files for {table}.{prop}")
        return selected

    def relation_files(table):
        t = edges[table]
        selected = set()
        for pair in t["vertex_type_pair_relations"]:
            src, dst = pair["source_vertex"], pair["destination_vertex"]
            triplet = f"{src}_{table}_{dst}"
            part = set()
            for prefix in (f"ie_{triplet}", f"oe_{triplet}",
                           f"e_{triplet}_data", f"statistics_{triplet}"):
                part.update(prefix_files(prefix))
            if not part:
                raise ValueError(f"no checkpoint files for derived relation {triplet}")
            selected.update(part)
        return selected

    result = {"database": str(database.resolve()), "metric": "checkpoint st_size bytes",
              "indexes": {}, "files": {}}
    union = set()
    for name, spec in manifest["indexes"].items():
        columns, relations = set(), set()
        for table, prop in spec.get("columns", []):
            columns.update(column_files(table, prop))
        for table in spec.get("relations", []):
            relations.update(relation_files(table))
        columns -= relations
        selected = columns | relations
        union.update(selected)
        result["indexes"][name] = {
            "column_bytes": sum(files[n].stat().st_size for n in columns),
            "materialized_relation_bytes": sum(files[n].stat().st_size for n in relations),
            "total_bytes": sum(files[n].stat().st_size for n in selected),
            "files": sorted(selected),
        }
    for name in sorted(union):
        stat = files[name].stat()
        result["files"][name] = {"bytes": stat.st_size,
                                 "allocated_bytes": stat.st_blocks * 512}
    result["unique_total_bytes"] = sum(v["bytes"] for v in result["files"].values())
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--database", required=True, type=Path)
    parser.add_argument("--manifest", required=True, type=Path)
    parser.add_argument("--output", required=True, type=Path)
    args = parser.parse_args()
    result = measure(args.database, json.loads(args.manifest.read_text()))
    args.output.write_text(json.dumps(result, indent=2) + "\n")


if __name__ == "__main__":
    main()
