#!/usr/bin/env python3
"""Prepare and import Hetionet v1.0 into Kuzu 0.10."""

from __future__ import annotations

import argparse
import csv
import gzip
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
import uuid
from contextlib import ExitStack, contextmanager
from pathlib import Path
from typing import Iterator, TextIO

DATA_ROOT = os.environ.get("PATHFOLD_DATA_ROOT", "data")  # see experiments/environment.md


REPO_ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(REPO_ROOT / "experiments/_shared/scripts/import"))
from hetionet_source import load_metadata, edge_text_stream


DEFAULT_SOURCE = Path(DATA_ROOT, "datasets/hetionet")
DEFAULT_TARGET = Path(DATA_ROOT, "imported_data/kuzu/hetionet")
DEFAULT_REPORT_ROOT = Path(DATA_ROOT, "logs/kuzu/import")
EDGE_GIT_BLOB = "81f59db48939d980265de7ecb79f33c0bdd1330b"
EXPECTED_NODES = 47_031
EXPECTED_RELATIONSHIPS = 2_250_197


def prepare_csv(
    source: Path,
    output: Path,
    labels: dict[str, str],
    relationships: dict[str, tuple[str, str, str]],
) -> tuple[dict[str, int], dict[str, int]]:
    output.mkdir(parents=True, exist_ok=True)
    node_counts = {label: 0 for label in labels.values()}
    rel_counts = {spec[0]: 0 for spec in relationships.values()}
    with ExitStack() as stack:
        node_writers = {}
        for label in labels.values():
            handle = stack.enter_context(
                (output / f"node-{label}.csv").open("w", encoding="utf-8", newline="")
            )
            writer = csv.writer(handle, delimiter="|", lineterminator="\n")
            writer.writerow(["id", "identifier", "name", "kind"])
            node_writers[label] = writer
        node_path = source / "hetnet/tsv/hetionet-v1.0-nodes.tsv"
        with node_path.open(encoding="utf-8-sig", newline="") as handle:
            for row in csv.DictReader(handle, delimiter="\t"):
                label = labels[row["kind"]]
                full_id = row["id"]
                node_writers[label].writerow(
                    [full_id, full_id.split("::", 1)[1], row["name"], row["kind"]]
                )
                node_counts[label] += 1

        rel_writers = {}
        for rel_type, _source_label, _target_label in relationships.values():
            handle = stack.enter_context(
                (output / f"rel-{rel_type}.csv").open("w", encoding="utf-8", newline="")
            )
            writer = csv.writer(handle, delimiter="|", lineterminator="\n")
            writer.writerow(["from", "to", "metaedge"])
            rel_writers[rel_type] = writer
        with edge_text_stream(source) as handle:
            for row in csv.DictReader(handle, delimiter="\t"):
                abbreviation = row["metaedge"]
                rel_type = relationships[abbreviation][0]
                rel_writers[rel_type].writerow(
                    [row["source"], row["target"], abbreviation]
                )
                rel_counts[rel_type] += 1

    if sum(node_counts.values()) != EXPECTED_NODES:
        raise ValueError(f"node count mismatch: {sum(node_counts.values())}")
    if sum(rel_counts.values()) != EXPECTED_RELATIONSHIPS:
        raise ValueError(f"relationship count mismatch: {sum(rel_counts.values())}")
    return node_counts, rel_counts


def scalar_count(conn: object, query: str) -> int:
    result = conn.execute(query)
    if not result.has_next():
        raise RuntimeError(f"count query returned no rows: {query}")
    return int(result.get_next()[0])


def publish(build_target: Path, target: Path, overwrite: bool) -> None:
    if not target.exists():
        os.replace(build_target, target)
        return
    if not overwrite:
        raise FileExistsError(f"target exists; pass --overwrite: {target}")
    backup = target.parent / f".{target.name}-backup-{uuid.uuid4().hex}"
    os.replace(target, backup)
    try:
        os.replace(build_target, target)
    except Exception:
        os.replace(backup, target)
        raise
    shutil.rmtree(backup)


def import_hetionet(source: Path, target: Path, overwrite: bool, report_path: Path,
                    threads: int = 1, buffer_pool_size: int = 0) -> None:
    import kuzu

    if target.exists() and not overwrite:
        raise FileExistsError(f"target exists; pass --overwrite: {target}")
    started = time.monotonic()
    labels, relationships = load_metadata(source)
    target.parent.mkdir(parents=True, exist_ok=True)
    report_path.parent.mkdir(parents=True, exist_ok=True)
    build_target = target.parent / f".{target.name}-import-{uuid.uuid4().hex}"
    report: dict[str, object] = {
        "status": "running",
        "source": str(source),
        "target": str(target),
        "kuzu_version": kuzu.__version__,
        "threads": threads,
        "buffer_pool_size": buffer_pool_size,
    }
    try:
        with tempfile.TemporaryDirectory(prefix="kuzu_hetionet_prepare_") as tmp:
            prepared = Path(tmp)
            node_counts, rel_counts = prepare_csv(
                source, prepared, labels, relationships
            )
            report["source_node_counts"] = node_counts
            report["source_relationship_counts"] = rel_counts
            db = kuzu.Database(str(build_target), max_num_threads=threads, buffer_pool_size=buffer_pool_size)
            conn = kuzu.Connection(db, num_threads=threads)
            for label in labels.values():
                conn.execute(
                    f"CREATE NODE TABLE {label} ("
                    "id STRING, identifier STRING, name STRING, kind STRING, "
                    "PRIMARY KEY(id))"
                )
            for rel_type, source_label, target_label in relationships.values():
                conn.execute(
                    f"CREATE REL TABLE {rel_type} (FROM {source_label} TO "
                    f"{target_label}, metaedge STRING)"
                )
            for label in labels.values():
                path = prepared / f"node-{label}.csv"
                conn.execute(
                    f"COPY {label} FROM '{path}' (HEADER=true, DELIM='|')"
                )
                actual = scalar_count(conn, f"MATCH (node:{label}) RETURN count(node)")
                if actual != node_counts[label]:
                    raise RuntimeError(f"{label}: expected {node_counts[label]}, got {actual}")
                print(f"imported node {label}: {node_counts[label]}", flush=True)
            for rel_type, source_label, target_label in relationships.values():
                path = prepared / f"rel-{rel_type}.csv"
                conn.execute(
                    f"COPY {rel_type} FROM '{path}' (HEADER=true, DELIM='|', "
                    f"FROM='{source_label}', TO='{target_label}')"
                )
                actual = scalar_count(conn, f"MATCH ()-[rel:{rel_type}]->() RETURN count(rel)")
                if actual != rel_counts[rel_type]:
                    raise RuntimeError(f"{rel_type}: expected {rel_counts[rel_type]}, got {actual}")
                print(f"imported relationship {rel_type}: {rel_counts[rel_type]}", flush=True)
            database_nodes = sum(
                scalar_count(conn, f"MATCH (node:{label}) RETURN count(node)")
                for label in labels.values()
            )
            database_relationships = sum(
                scalar_count(conn, f"MATCH ()-[rel:{spec[0]}]->() RETURN count(rel)")
                for spec in relationships.values()
            )
            if database_nodes != EXPECTED_NODES:
                raise RuntimeError(f"database node count mismatch: {database_nodes}")
            if database_relationships != EXPECTED_RELATIONSHIPS:
                raise RuntimeError(
                    f"database relationship count mismatch: {database_relationships}"
                )
            report["database_nodes"] = database_nodes
            report["database_relationships"] = database_relationships
            conn.close()
            db.close()
        publish(build_target, target, overwrite)
        report["status"] = "completed"
    except Exception as exc:
        report["status"] = "failed"
        report["error"] = f"{type(exc).__name__}: {exc}"
        if build_target.exists():
            report["partial_database"] = str(build_target)
        raise
    finally:
        report["elapsed_seconds"] = round(time.monotonic() - started, 6)
        report_path.write_text(
            json.dumps(report, indent=2, sort_keys=True) + "\n", encoding="utf-8"
        )
    print(f"import complete: {target}", flush=True)
    print(f"wrote {report_path}", flush=True)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--source", type=Path, default=DEFAULT_SOURCE)
    parser.add_argument("--target", type=Path, default=DEFAULT_TARGET)
    parser.add_argument("--report", type=Path)
    parser.add_argument("--overwrite", action="store_true")
    parser.add_argument("--threads", type=int, default=1)
    parser.add_argument("--buffer-pool-size", type=int, default=0)
    args = parser.parse_args()
    if args.threads < 1 or args.buffer_pool_size < 0:
        parser.error("threads must be positive and buffer-pool-size must be nonnegative")
    if not args.source.is_dir():
        parser.error(f"source repository does not exist: {args.source}")
    timestamp = __import__("datetime").datetime.now().strftime("%Y%m%d-%H%M%S")
    report = args.report or (
        DEFAULT_REPORT_ROOT
        / __import__("datetime").date.today().isoformat()
        / f"hetionet-import-{timestamp}.json"
    )
    import_hetionet(args.source, args.target, args.overwrite, report, args.threads, args.buffer_pool_size)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
