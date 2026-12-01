#!/usr/bin/env python3
"""Measure the Exp6 BI SF30 index space with the published Exp2 boundary."""

from __future__ import annotations

import argparse
import csv
import datetime as dt
import hashlib
import json
from pathlib import Path
import subprocess
import sys

import numpy as np

ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(ROOT / "NeuG/scripts/benchmark"))

import index_storage


QUERY_BY_INDEX = {
    "TAG.bi2Window1MessageCount": "BI2",
    "TAG.bi2Window2MessageCount": "BI2",
    "PERSON.countryName": "BI3;BI4;BI9;BI10;BI12",
    "ROOT_POST": "BI3;BI4;BI9;BI10;BI12",
    "BI4_FORUM_COUNTRY_MEMBERS": "BI4",
    "BI4_MESSAGE_COUNT": "BI4",
    "COMMENT.likeCount": "BI5",
    "POST.likeCount": "BI5",
    "COMMENT.replyCount": "BI5",
    "POST.replyCount": "BI5",
    "PERSON.likeCount": "BI6",
    "PERSON.bi8MessageCount": "BI8",
    "POST.creatorId": "BI9",
    "POST.creatorFirstName": "BI9",
    "POST.creatorLastName": "BI9",
    "BI_PERSON_COUNTRY": "BI11",
    "BI11_SAME_COUNTRY_KNOWS": "BI11",
    "PERSON.bi13MessageCount": "BI13",
    "KNOWS.bi14_case1_fwd": "BI14",
    "KNOWS.bi14_case1_rev": "BI14",
    "KNOWS.bi14_case2_fwd": "BI14",
    "KNOWS.bi14_case2_rev": "BI14",
    "KNOWS.bi14_case3_fwd": "BI14",
    "KNOWS.bi14_case3_rev": "BI14",
    "KNOWS.bi14_case4_fwd": "BI14",
    "KNOWS.bi14_case4_rev": "BI14",
    "KNOWS.windowInteractionSum": "BI15",
    "PERSON.bi16MessageCountA": "BI16",
    "PERSON.bi16MessageCountB": "BI16",
    "ROOT_FORUM": "BI17",
    "KNOWS.biWeightedReplyForward": "BI19",
    "KNOWS.biWeightedPostReplyForward": "BI19",
    "KNOWS.biWeightedReplyReverse": "BI19",
    "KNOWS.biWeightedPostReplyReverse": "BI19",
    "KNOWS.bi20StudyPairCount": "BI20",
    "KNOWS.bi20MinYearGap": "BI20",
}
RELATION_DIRECTIONS = {
    "ROOT_POST": "IN",
    "BI4_FORUM_COUNTRY_MEMBERS": "OUT",
    "BI4_MESSAGE_COUNT": "OUT",
    "BI_PERSON_COUNTRY": "IN",
    "BI11_SAME_COUNTRY_KNOWS": "BOTH",
    "ROOT_FORUM": "OUT",
}
PADDED_RELATIONS = {"ROOT_POST", "ROOT_FORUM"}
QUERY_INDEXES = {
    "BI2": ["TAG.bi2Window1MessageCount", "TAG.bi2Window2MessageCount"],
    "BI3": ["PERSON.countryName", "ROOT_POST"],
    "BI4": ["PERSON.countryName", "ROOT_POST", "BI4_FORUM_COUNTRY_MEMBERS",
            "BI4_MESSAGE_COUNT"],
    "BI5": ["COMMENT.likeCount", "POST.likeCount", "COMMENT.replyCount",
            "POST.replyCount"],
    "BI6": ["PERSON.likeCount"],
    "BI8": ["PERSON.bi8MessageCount"],
    "BI9": ["PERSON.countryName", "ROOT_POST", "POST.creatorId",
            "POST.creatorFirstName", "POST.creatorLastName"],
    "BI10": ["PERSON.countryName", "ROOT_POST"],
    "BI11": ["BI_PERSON_COUNTRY", "BI11_SAME_COUNTRY_KNOWS"],
    "BI12": ["PERSON.countryName", "ROOT_POST"],
    "BI13": ["PERSON.bi13MessageCount"],
    "BI14": [f"KNOWS.bi14_case{number}_{direction}"
             for number in range(1, 5) for direction in ("fwd", "rev")],
    "BI15": ["KNOWS.windowInteractionSum"],
    "BI16": ["PERSON.bi16MessageCountA", "PERSON.bi16MessageCountB"],
    "BI17": ["ROOT_FORUM"],
    "BI19": ["KNOWS.biWeightedReplyForward", "KNOWS.biWeightedPostReplyForward",
             "KNOWS.biWeightedReplyReverse", "KNOWS.biWeightedPostReplyReverse"],
    "BI20": ["KNOWS.bi20StudyPairCount", "KNOWS.bi20MinYearGap"],
}


def sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def write_json(path: Path, value: object) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(value, indent=2, ensure_ascii=False) + "\n",
                    encoding="utf-8")


def write_csv(path: Path, fieldnames: list[str], rows: list[dict],
              line_terminator: str = "\n") -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", newline="", encoding="utf-8") as handle:
        writer = csv.DictWriter(
            handle, fieldnames=fieldnames, lineterminator=line_terminator
        )
        writer.writeheader()
        writer.writerows(rows)


def replace_rows(path: Path, fieldnames: list[str], new_rows: list[dict],
                 predicate) -> None:
    with path.open(newline="", encoding="utf-8") as handle:
        rows = [
            row for row in csv.DictReader(handle)
            if not predicate(row)
        ]
    # Published experiment results CSVs use CRLF; preserving it keeps diffs row-local.
    write_csv(path, fieldnames, rows + new_rows, line_terminator="\r\n")


def measure(database: Path, manifest_path: Path) -> tuple[dict, list[dict], dict]:
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    raw = index_storage.measure(database, manifest)
    if set(raw["indexes"]) != set(QUERY_BY_INDEX):
        missing = sorted(set(QUERY_BY_INDEX) - set(raw["indexes"]))
        extra = sorted(set(raw["indexes"]) - set(QUERY_BY_INDEX))
        raise ValueError(f"BI SF30 manifest mismatch: missing={missing}, extra={extra}")

    rows = []
    normalization = {}
    seen_files: set[str] = set()
    for name in manifest["indexes"]:
        spec = raw["indexes"][name]
        files = set(spec["files"])
        direction = RELATION_DIRECTIONS.get(name, "BOTH")
        if direction == "IN":
            files = {value for value in files if not value.startswith("oe_")}
        elif direction == "OUT":
            files = {value for value in files if not value.startswith("ie_")}
        elif direction != "BOTH":
            raise ValueError(f"unknown relation direction: {direction}")
        stored_allocated = sum(
            raw["files"][value]["allocated_bytes"] for value in files
        )
        allocated = stored_allocated
        normalization_note = ""
        if name in PADDED_RELATIONS:
            cap_files = {value for value in files if value.endswith(".cap")}
            nbr_files = {value for value in files if value.endswith(".nbr")}
            deg_files = {value for value in files if value.endswith(".deg")}
            if not cap_files:
                raise ValueError(f"{name}: expected padded capacity files")
            edge_count = 0
            compact_nbr_bytes = 0
            for value in sorted(deg_files):
                degree = np.fromfile(database / "checkpoint" / value, dtype="<u4")
                file_edges = int(degree.sum())
                edge_count += file_edges
                # Each source-label CSR writes its own .nbr file.
                compact_nbr_bytes += ((file_edges * 8 + 4095) // 4096) * 4096
            files = files - cap_files
            allocated = (
                sum(raw["files"][value]["allocated_bytes"]
                    for value in files - nbr_files)
                + compact_nbr_bytes
            )
            normalization[name] = {
                "stored_allocated_bytes": stored_allocated,
                "normalized_allocated_bytes": allocated,
                "edge_count": edge_count,
                "compact_nbr_bytes": compact_nbr_bytes,
                "padded_nbr_bytes": sum(
                    raw["files"][value]["allocated_bytes"] for value in nbr_files
                ),
                "removed_cap_bytes": sum(
                    raw["files"][value]["allocated_bytes"] for value in cap_files
                ),
                "stored_nbr_to_edge_bytes_ratio": (
                    sum(raw["files"][value]["allocated_bytes"] for value in nbr_files)
                    / (edge_count * 8)
                ),
                "method": "compact .nbr from .deg edge counts; omit .cap",
            }
            normalization_note = "compact .nbr from .deg; .cap omitted"
        if files & seen_files:
            raise ValueError(f"checkpoint file attributed twice: {sorted(files & seen_files)}")
        seen_files.update(files)
        kind = "relation" if name in RELATION_DIRECTIONS else "column"
        rows.append({
            "dataset": "bi-sf30",
            "workload": "bi",
            "scale": "SF30",
            "index_type": kind,
            "index_name": name,
            "used_by_queries": QUERY_BY_INDEX[name],
            "read_direction": direction if kind == "relation" else "",
            "allocated_bytes": allocated,
            "stored_allocated_bytes": stored_allocated,
            "normalization": normalization_note,
            "allocated_mib": f"{allocated / 2**20:.3f}",
            "checkpoint_file_count": len(files),
            "files": sorted(files),
        })
    return raw, rows, normalization


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--database", type=Path, required=True)
    parser.add_argument("--run-dir", type=Path, required=True)
    parser.add_argument("--manifest", type=Path,
                        default=ROOT / "experiments/exp-2/sources/storage/bi-sf10-manifest.json")
    parser.add_argument("--output-dir", type=Path, required=True)
    parser.add_argument("--experiment-dir", type=Path,
                        help="directory for index-size-bi-sf30.csv (default: output directory)")
    parser.add_argument("--engine-src", type=Path, required=True)
    parser.add_argument("--engine-build-dir", type=Path, required=True)
    parser.add_argument("--engine-commit",
                        help="source commit used by the measured database build")
    args = parser.parse_args()

    database = args.database.resolve()
    if (database / "neugdb.lock").exists():
        raise ValueError(f"database must be closed: {database / 'neugdb.lock'}")
    raw, rows, normalization = measure(database, args.manifest.resolve())
    total = sum(int(row["allocated_bytes"]) for row in rows)
    stored_total = sum(int(row["stored_allocated_bytes"]) for row in rows)

    detail_rows = [{
        "dataset": row["dataset"],
        "index_type": row["index_type"],
        "index_name": row["index_name"],
        "used_by_queries": row["used_by_queries"],
        "read_direction": row["read_direction"],
        "allocated_bytes": row["allocated_bytes"],
        "stored_allocated_bytes": row["stored_allocated_bytes"],
        "normalization": row["normalization"],
        "allocated_mib": row["allocated_mib"],
        "checkpoint_file_count": row["checkpoint_file_count"],
    } for row in rows]
    detail_rows.append({
        "dataset": "bi-sf30",
        "index_type": "TOTAL",
        "index_name": "__unique_total__",
        "used_by_queries": "",
        "read_direction": "",
        "allocated_bytes": total,
        "stored_allocated_bytes": stored_total,
        "normalization": "normalized total",
        "allocated_mib": f"{total / 2**20:.3f}",
        "checkpoint_file_count": len({name for row in rows for name in row["files"]}),
    })
    detail_fields = [
        "dataset", "index_type", "index_name", "used_by_queries",
        "read_direction", "allocated_bytes", "stored_allocated_bytes",
        "normalization", "allocated_mib", "checkpoint_file_count",
    ]
    write_csv((args.experiment_dir or args.output_dir) / "index-size-bi-sf30.csv", detail_fields, detail_rows)

    exp6_rows = [{
        "system": "NeuG",
        "workload": "bi",
        "scale": "SF30",
        "index_type": row["index_type"],
        "index_name": row["index_name"],
        "allocated_bytes": row["allocated_bytes"],
        "allocated_mib": row["allocated_mib"],
        "used_by_queries": row["used_by_queries"],
        "checkpoint_file_count": row["checkpoint_file_count"],
        "measurement_json": "storage/bi-sf30-normalized.json",
    } for row in rows]
    exp6_fields = [
        "system", "workload", "scale", "index_type", "index_name",
        "allocated_bytes", "allocated_mib", "used_by_queries",
        "checkpoint_file_count", "measurement_json",
    ]
    replace_rows(
        args.output_dir / "index-size.csv",
        exp6_fields,
        exp6_rows,
        lambda row: (row.get("system") == "NeuG" and row.get("workload") == "bi"
                     and row.get("scale") == "SF30"),
    )

    queries = []
    for query, names in QUERY_INDEXES.items():
        value = sum(int(row["allocated_bytes"]) for row in rows
                    if row["index_name"] in names)
        queries.append({"query": query, "allocated_bytes": value,
                        "allocated_mib": f"{value / 2**20:.3f}"})
    write_json(args.output_dir / "storage/bi-sf30-per-query.json", {
        "dataset": "bi-sf30", "metric": "unique allocated checkpoint bytes",
        "queries": queries,
    })

    engine_commit = args.engine_commit or subprocess.check_output(
        ["git", "-C", str(args.engine_src), "rev-parse", "HEAD"], text=True
    ).strip()
    current_engine_commit = subprocess.check_output(
        ["git", "-C", str(args.engine_src), "rev-parse", "HEAD"], text=True
    ).strip()
    library = args.engine_build_dir / "src/libneug.so"
    acceptance = json.loads((args.run_dir / "results/acceptance.json").read_text())
    events = [
        json.loads(line) for line in
        (args.run_dir / "results/events.jsonl").read_text().splitlines() if line
    ]
    checkpoints = [
        event["after_fill"] for event in events
        if event.get("event") == "checkpoint-complete" and event.get("status") == "PASS"
    ]
    write_json(args.output_dir / "storage/bi-sf30-storage.json", raw)
    write_json(args.output_dir / "storage/bi-sf30-normalized.json", {
        "dataset": "bi-sf30",
        "metric": "allocated checkpoint bytes after compacting padded .nbr lists",
        "stored_total_bytes": stored_total,
        "normalized_total_bytes": total,
        "relations": normalization,
        "indexes": rows,
    })
    write_json(args.output_dir / "storage/bi-sf30-provenance.json", {
        "experiment": "Exp6 index storage",
        "dataset": "bi-sf30",
        "workload": "bi",
        "scale": 30,
        "method": "checkpoint allocated-byte measurement; ROOT_POST and ROOT_FORUM "
                  "normalized from .deg edge counts with .cap omitted; materialized "
                  "relations counted only in the query-read CSR direction",
        "source_database": str(database),
        "measurement_manifest": str(args.manifest.resolve().relative_to(ROOT)),
        "measurement_manifest_sha256": sha256(args.manifest.resolve()),
        "engine_library_sha256": sha256(library),
        "engine_source_commit": engine_commit,
        "engine_source_commit_at_measurement": current_engine_commit,
        "fill_threads": acceptance["threads"],
        "query_threads": 1,
        "build": {
            "schema_statements": acceptance["schema_statements"],
            "fill_statements": acceptance["fill_statements"],
            "checkpoints_after_fills": checkpoints,
            "fill_maintainers": acceptance["fill_maintainers"],
            "sample_index": acceptance["sample_index"],
        },
        "objects": len(rows),
        "stored_total_bytes": stored_total,
        "unique_total_bytes": total,
        "unique_total_mib": total / 2**20,
        "normalization": normalization,
        "measured_at": dt.datetime.now(dt.timezone.utc).isoformat(),
    })

    summary = {
        "dataset": "bi-sf30",
        "workload": "bi",
        "scale": 30,
        "objects": len(rows),
        "unique_allocated_bytes": total,
        "unique_allocated_mib": f"{total / 2**20:.3f}",
        "fill_threads": acceptance["threads"],
        "query_threads": 1,
        "engine_source_commit": engine_commit,
        "engine_library_sha256": sha256(library),
        "measurement_manifest": "experiments/exp-2/sources/storage/bi-sf10-manifest.json",
    }
    replace_rows(
        args.output_dir / "index-size-summary.csv",
        list(summary),
        [summary],
        lambda row: row.get("dataset") == "bi-sf30",
    )
    print(f"objects={len(rows)}")
    print(f"unique_allocated_bytes={total}")
    print(f"stored_allocated_bytes={stored_total}")
    print(f"unique_allocated_mib={total / 2**20:.3f}")


if __name__ == "__main__":
    main()
