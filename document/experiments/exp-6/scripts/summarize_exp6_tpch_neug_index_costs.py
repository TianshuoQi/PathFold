#!/usr/bin/env python3
"""Summarize accepted NeuG TPC-H build calls and persistent index files.

The build duration is the sum of logged conn.execute calls.  For a
parameterized index, it is the mean of ten complete drop/FILL groups.  Database
open, close, checkpoint, import and timed queries are outside this boundary.
Persistent size is the st_size of the final checkpoint files for one parameter
group (sample 10).  Every parameterized property is fixed width.
"""

from __future__ import annotations

import argparse
import hashlib
import json
from pathlib import Path

import yaml

from summarize_exp6_tpch_neug import QUERIES, accepted_run, merge_csv

REPO = Path(__file__).resolve().parents[3]
STATIC_STEPS = {
    2: (1, 2, 3),
    3: (4,),
    4: (5, 6),
    5: (9, 10),
    7: (7, 8),
    8: (11, 12),
    10: (13, 14, 15),
    11: (16, 17),
    12: (18, 19),
    13: (20,),
    14: (21,),
    15: (22,),
    18: (23, 24),
    19: (25, 26, 27),
    20: (28,),
}
PROPERTY_FILES = {
    2: (("Supplier", "tpchNationR"), ("Supplier", "tpchRegion")),
    3: (("Orders", "tpchRevShippedAfter"),),
    4: (("Orders", "tpchLateCnt"),),
    7: (("Orders", "tpchCustNation"),),
    8: (("Orders", "tpchCustRegion"),),
    10: (("Orders", "tpchRetRevenue"), ("Orders", "tpchRetCnt")),
    11: (("Nation", "tpchStockValue"),),
    12: (("Orders", "tpchQ12Mode1"), ("Orders", "tpchQ12Mode2")),
    13: (("Customer", "tpchOrderCntFiltered"),),
    14: (("Part", "tpchMonthRev"),),
    15: (("Supplier", "tpchQuarterRev"),),
    18: (("Orders", "tpchQtySum"),),
    19: (("Part", "tpchQ19Rev1"), ("Part", "tpchQ19Rev2"),
         ("Part", "tpchQ19Rev3")),
    20: (("PartSupp", "tpchShipQty"),),
}
PARAMETERIZED = frozenset((3, 12, 13, 14, 15, 19, 20))
RELATION = "TPCH_Q5_LOCAL_REV"


def digest(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as handle:
        for block in iter(lambda: handle.read(1024 * 1024), b""):
            h.update(block)
    return h.hexdigest()


def rows(path: Path) -> list[dict]:
    with path.open() as handle:
        return [json.loads(line) for line in handle]


def time_samples(run: Path, sf: int) -> tuple[dict[int, tuple[float, float]], dict[int, list[tuple[float, float]]]]:
    static_path = run / "optimized/static.jsonl"
    paired_path = run / "optimized/paired-batch.jsonl"
    static = rows(static_path)
    paired = rows(paired_path)
    if (len(static) != 28 or
            [row["file"] for row in static] != [f"index.cypher#{i}" for i in range(1, 29)] or
            any(row["status"] != "OK" for row in static) or
            sorted(step for steps in STATIC_STEPS.values() for step in steps) != list(range(1, 29))):
        raise ValueError(f"SF{sf}: static build calls are incomplete or mapping is duplicated")
    sources = json.loads((run / "sources.json").read_text())
    for source in ("NeuG/queries/index/tpch/index.cypher",) + tuple(
            f"NeuG/queries/index/tpch/q{q}/parameter.cypher" for q in sorted(PARAMETERIZED)):
        if sources.get(source) != digest(REPO / source):
            raise ValueError(f"SF{sf}: delivered build source differs from recorded {source}")
    static_by_query = {}
    for q, steps in STATIC_STEPS.items():
        selected = [static[i - 1] for i in steps]
        static_by_query[q] = (
            sum(float(row["seconds"]) for row in selected),
            sum(float(row["seconds"]) for row in selected
                if row["sql"].lstrip().upper().startswith("FILL ")),
        )
    groups: dict[int, list[tuple[float, float]]] = {q: [] for q in PARAMETERIZED}
    samples: dict[int, list[int]] = {q: [] for q in QUERIES}
    pending: list[dict] = []
    for record in paired:
        if "file" in record:
            if record["status"] != "OK" or "seconds" not in record:
                raise ValueError(f"SF{sf}: failed or unmeasured parameter build")
            pending.append(record)
            continue
        if "q" not in record or record["status"] != "OK":
            raise ValueError(f"SF{sf}: invalid paired batch record")
        q = int(record["q"])
        samples[q].append(int(record["sample"]))
        if q in PARAMETERIZED:
            if not pending or any(not row["file"].startswith(f"q{q}/parameter.cypher") for row in pending):
                raise ValueError(f"SF{sf}/Q{q}: setup does not precede its query")
            groups[q].append((
                sum(float(row["seconds"]) for row in pending),
                sum(float(row["seconds"]) for row in pending
                    if row["sql"].lstrip().upper().startswith("FILL ")),
            ))
        elif pending:
            raise ValueError(f"SF{sf}/Q{q}: unexpected parameter setup")
        pending = []
    if pending or any(samples[q] != list(range(1, 11)) for q in QUERIES):
        raise ValueError(f"SF{sf}: missing, duplicate, or reordered parameter groups")
    if any(len(groups[q]) != 10 for q in PARAMETERIZED):
        raise ValueError(f"SF{sf}: incomplete parameter build groups")
    return static_by_query, groups


def checkpoint_files(database: Path, sf: int) -> dict[int, list[Path]]:
    schema_path = database / "graph.yaml"
    schema = yaml.safe_load(schema_path.read_text())["schema"]
    vertices = {vertex["type_name"]: vertex for vertex in schema["vertex_types"]}
    if not any(edge["type_name"] == RELATION for edge in schema["edge_types"]):
        raise ValueError(f"SF{sf}: materialized Q5 relation is missing")
    checkpoint = database / "checkpoint"
    files: dict[int, list[Path]] = {}
    for q in QUERIES:
        if q == 5:
            selected = sorted(p for p in checkpoint.iterdir() if p.is_file() and RELATION in p.name)
        else:
            selected = []
            for table, name in PROPERTY_FILES[q]:
                vertex = vertices[table]
                properties = sorted(vertex["properties"], key=lambda prop: int(prop["property_id"]))
                property_info = next(prop for prop in properties if prop["property_name"] == name)
                if q in PARAMETERIZED and "primitive_type" not in property_info["property_type"]:
                    raise ValueError(f"SF{sf}/Q{q}: parameterized property {name} is not fixed width")
                stored_names = [prop["property_name"] for prop in properties
                                if prop["property_name"] not in vertex["primary_keys"]]
                index = stored_names.index(name)
                prefix = f"vertex_table_{table}.col_{index}"
                selected.extend(p for p in checkpoint.iterdir() if p.is_file() and
                                (p.name == prefix or p.name.startswith(prefix + ".")))
            selected.sort()
        if not selected or any(p.stat().st_size <= 0 for p in selected):
            raise ValueError(f"SF{sf}/Q{q}: checkpoint index files are absent or empty")
        files[q] = selected
    flattened = [p for group in files.values() for p in group]
    if len(flattened) != len(set(flattened)):
        raise ValueError(f"SF{sf}: shared checkpoint file was counted for multiple queries")
    return files


def summarize(root: Path, sf: int, run_id: str) -> tuple[list[dict], dict]:
    _, provenance = accepted_run(root, sf, run_id)
    base = root / f"experiments/exp6/neug/tpch-sf{sf}"
    run = base / "runs" / run_id
    database = base / "optimized"
    static, groups = time_samples(run, sf)
    files = checkpoint_files(database, sf)
    output = []
    manifest = {"sf": sf, "run": str(run), "database": str(database),
                "library_sha256": provenance["library_sha256"],
                "graph_yaml_sha256": digest(database / "graph.yaml"),
                "static_jsonl_sha256": digest(run / "optimized/static.jsonl"),
                "paired_jsonl_sha256": digest(run / "optimized/paired-batch.jsonl"),
                "timing_boundary": "logged conn.execute calls; import/open/close/checkpoint/query excluded",
                "space_boundary": "checkpoint file st_size; graph/WAL/shared metadata excluded",
                "parameter_space_group": "sample 10 retained after the accepted paired run",
                "queries": {}}
    for q in QUERIES:
        static_seconds, static_fill = static[q]
        parameter_seconds = sum(item[0] for item in groups[q]) / 10 if q in PARAMETERIZED else 0.0
        parameter_fill = sum(item[1] for item in groups[q]) / 10 if q in PARAMETERIZED else 0.0
        size = sum(p.stat().st_size for p in files[q])
        output.append({"sf": sf, "query": f"Q{q}", "build_seconds": static_seconds + parameter_seconds,
                       "fill_seconds": static_fill + parameter_fill,
                       "static_seconds": static_seconds,
                       "parameter_mean_seconds": parameter_seconds if q in PARAMETERIZED else "",
                       "parameter_groups": 10 if q in PARAMETERIZED else "",
                       "index_bytes": size, "index_mib": size / (1024 * 1024),
                       "fill_threads": 64, "library_sha256": provenance["library_sha256"],
                       "run_id": run_id})
        manifest["queries"][f"Q{q}"] = [
            {"name": p.name, "st_size": p.stat().st_size} for p in files[q]]
    return output, manifest


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", required=True, type=Path)
    parser.add_argument("--scale-run", action="append", required=True,
                        help="SF:RUN_ID, for example 1:tpch-sf1-opt-only-frozen-10p3")
    parser.add_argument("--output-dir", required=True, type=Path)
    args = parser.parse_args()
    scale_runs = {}
    for pair in args.scale_run:
        scale, sep, run_id = pair.partition(":")
        if not sep or not run_id or scale not in {"1", "3", "10", "30"} or int(scale) in scale_runs:
            parser.error(f"invalid or duplicate --scale-run: {pair}")
        scale_runs[int(scale)] = run_id
    values = []
    for sf, run_id in sorted(scale_runs.items()):
        cost_rows, _ = summarize(args.root, sf, run_id)
        values.extend(cost_rows)
    if set(scale_runs) != {1, 3, 10, 30}:
        raise ValueError("all four accepted scales are required for unified Exp6 costs")
    output = [{"scale": f"sf{row['sf']}", "query": row["query"],
               **{key: value for key, value in row.items() if key != "sf"}}
              for row in values]
    merge_csv(args.output_dir / "costs.csv", output, 68,
              ("build_seconds", "fill_seconds", "static_seconds", "parameter_mean_seconds",
               "parameter_groups", "index_bytes", "index_mib", "fill_threads",
               "library_sha256", "run_id"))
    print(args.output_dir / "costs.csv")


if __name__ == "__main__":
    main()
