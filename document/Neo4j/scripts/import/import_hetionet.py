#!/usr/bin/env python3
"""Prepare Hetionet v1.0 TSV data and import it into Neo4j 5."""

from __future__ import annotations

import argparse
import csv
import gzip
import json
import os
import shutil
import subprocess
import sys
from collections import Counter
from contextlib import contextmanager
from dataclasses import replace
from pathlib import Path
from typing import Iterator, TextIO

DATA_ROOT = os.environ.get("PATHFOLD_DATA_ROOT", "data")  # see experiments/environment.md


SCRIPT_DIR = Path(__file__).resolve().parent
NEO4J_ROOT = SCRIPT_DIR.parents[1]
REPO_ROOT = NEO4J_ROOT.parent
BENCHMARK_RUNNER = NEO4J_ROOT / "scripts" / "benchmark" / "run_workload.py"
sys.path.insert(0, str(REPO_ROOT / "experiments/_shared/scripts/import"))
from hetionet_source import load_metadata, edge_text_stream
from neo4j_admin import run_neo4j_admin

DEFAULT_SOURCE = Path(DATA_ROOT, "datasets/hetionet")
DEFAULT_TARGET = Path(DATA_ROOT, "imported_data/neo4j/neo4j-5.26.28/hetionet")
DEFAULT_NEO4J_HOME = Path(
    DATA_ROOT, "imported_data/neo4j/neo4j-5.26.28/tools/neo4j-community-5.26.28"
)
DEFAULT_JAVA_HOME = Path(
    DATA_ROOT, "imported_data/neo4j/neo4j-5.26.28/tools/jdk-21.0.12+8-jre"
)

# Compatibility constant; shared source handling verifies any LFS recovery.
EDGE_GIT_BLOB = "81f59db48939d980265de7ecb79f33c0bdd1330b"
EXPECTED_NODES = 47_031
EXPECTED_RELATIONSHIPS = 2_250_197


def load_benchmark_runner():
    import importlib.util

    spec = importlib.util.spec_from_file_location("neo4j_hetionet_runner", BENCHMARK_RUNNER)
    if spec is None or spec.loader is None:
        raise RuntimeError(f"cannot load {BENCHMARK_RUNNER}")
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


def load_label_mapping(source: Path) -> dict[str, str]:
    return load_metadata(source)[0]


def load_relationship_mapping(source: Path) -> dict[str, str]:
    return {abbreviation: value[0] for abbreviation, value in load_metadata(source)[1].items()}


def prepare(source: Path, prepared: Path, edge_limit: int) -> dict[str, object]:
    prepared.mkdir(parents=True, exist_ok=True)
    labels = load_label_mapping(source)
    rel_types = load_relationship_mapping(source)
    node_counts: Counter[str] = Counter()
    rel_counts: Counter[str] = Counter()

    source_nodes = source / "hetnet" / "tsv" / "hetionet-v1.0-nodes.tsv"
    target_nodes = prepared / "nodes.csv"
    with source_nodes.open(encoding="utf-8-sig", newline="") as src, target_nodes.open(
        "w", encoding="utf-8", newline=""
    ) as dst:
        reader = csv.DictReader(src, delimiter="\t")
        writer = csv.writer(dst, delimiter="|", lineterminator="\n")
        writer.writerow(["id:ID(Hetionet-ID)", "identifier", "name", "kind", ":LABEL"])
        for row in reader:
            kind = row["kind"]
            full_id = row["id"]
            identifier = full_id.split("::", 1)[1]
            label = labels[kind]
            writer.writerow([full_id, identifier, row["name"], kind, label])
            node_counts[label] += 1

    target_edges = prepared / "relationships.csv"
    with edge_text_stream(source) as src, target_edges.open(
        "w", encoding="utf-8", newline=""
    ) as dst:
        reader = csv.DictReader(src, delimiter="\t")
        writer = csv.writer(dst, delimiter="|", lineterminator="\n")
        writer.writerow(
            [":START_ID(Hetionet-ID)", ":END_ID(Hetionet-ID)", "metaedge", ":TYPE"]
        )
        for index, row in enumerate(reader, start=1):
            abbreviation = row["metaedge"]
            rel_type = rel_types[abbreviation]
            writer.writerow([row["source"], row["target"], abbreviation, rel_type])
            rel_counts[rel_type] += 1
            if edge_limit and index >= edge_limit:
                break

    node_total = sum(node_counts.values())
    relationship_total = sum(rel_counts.values())
    if node_total != EXPECTED_NODES:
        raise ValueError(f"node count mismatch: expected {EXPECTED_NODES}, got {node_total}")
    expected_rels = edge_limit or EXPECTED_RELATIONSHIPS
    if relationship_total != expected_rels:
        raise ValueError(
            f"relationship count mismatch: expected {expected_rels}, got {relationship_total}"
        )
    report = {
        "nodes": node_total,
        "relationships": relationship_total,
        "node_labels": dict(sorted(node_counts.items())),
        "relationship_types": dict(sorted(rel_counts.items())),
        "edge_limit": edge_limit,
    }
    (prepared / "prepare-report.json").write_text(
        json.dumps(report, indent=2, sort_keys=True) + "\n", encoding="utf-8"
    )
    print(json.dumps(report, indent=2, sort_keys=True), flush=True)
    return report


def write_config(target: Path) -> Path:
    conf = target / "conf"
    conf.mkdir(parents=True, exist_ok=True)
    (target / "data").mkdir(parents=True, exist_ok=True)
    (target / "logs").mkdir(parents=True, exist_ok=True)
    (conf / "neo4j.conf").write_text(
        "\n".join(
            [
                f"server.directories.data={target / 'data'}",
                f"server.directories.logs={target / 'logs'}",
                "server.jvm.additional=--add-opens=java.base/java.nio=ALL-UNNAMED",
                "",
            ]
        ),
        encoding="utf-8",
    )
    return conf


def admin_env(conf: Path, java_home: Path, heap: str) -> dict[str, str]:
    return {
        **os.environ,
        "JAVA_HOME": str(java_home),
        "NEO4J_CONF": str(conf),
        "HEAP_SIZE": heap,
    }


def run_import(target: Path, prepared: Path, neo4j_home: Path, java_home: Path, heap: str) -> None:
    conf = write_config(target)
    command = [
        str(neo4j_home / "bin" / "neo4j-admin"),
        "database",
        "import",
        "full",
        "--overwrite-destination=true",
        "--id-type=STRING",
        "--delimiter=|",
        "--ignore-empty-strings=true",
        "--bad-tolerance=0",
        f"--report-file={target / 'import.report'}",
        f"--nodes={prepared / 'nodes.csv'}",
        f"--relationships={prepared / 'relationships.csv'}",
    ]
    run_neo4j_admin(command[1:], conf_dir=conf, neo4j_home=neo4j_home, java_home=java_home, heap_size=heap, docker_image=None)


def run_check(target: Path, neo4j_home: Path, java_home: Path, heap: str) -> None:
    env = admin_env(target / "conf", java_home, heap)
    for arguments in (["database", "info", "neo4j"], ["database", "check", "neo4j"]):
        run_neo4j_admin(arguments, conf_dir=target / "conf", neo4j_home=neo4j_home, java_home=java_home, heap_size=heap, docker_image=None)


def verify_store(
    target: Path,
    source: Path,
    neo4j_home: Path,
    java_home: Path,
    work_dir: Path,
    expected_relationships: int,
) -> None:
    rw = load_benchmark_runner()
    workload = replace(
        rw.WORKLOADS["finbench-sf1"],
        name="hetionet",
        db_dir=target,
        bolt_port=17692,
        heap="4G",
        pagecache="4G",
        tx_memory="3G",
    )
    plugin_dir = rw.prepare_plugins(workload, work_dir, neo4j_home, [])
    process, _conf = rw.start_neo4j(workload, work_dir, neo4j_home, java_home, plugin_dir)
    driver = None
    try:
        from neo4j import GraphDatabase

        driver = GraphDatabase.driver("bolt://127.0.0.1:17692", auth=None)
        labels = sorted(load_label_mapping(source).values())
        with driver.session(database="neo4j") as session:
            for label in labels:
                name = f"hetionet_{label.lower()}_identifier".replace("_process", "process")
                session.run(
                    f"CREATE CONSTRAINT `{name}` IF NOT EXISTS "
                    f"FOR (node:`{label}`) REQUIRE node.identifier IS UNIQUE"
                ).consume()
            session.run("CALL db.awaitIndexes(600)").consume()
            nodes = session.run("MATCH (node) RETURN count(node) AS count").single()["count"]
            relationships = session.run(
                "MATCH ()-[relationship]->() RETURN count(relationship) AS count"
            ).single()["count"]
            label_count = session.run("CALL db.labels() YIELD label RETURN count(*) AS count").single()["count"]
            type_count = session.run(
                "CALL db.relationshipTypes() YIELD relationshipType RETURN count(*) AS count"
            ).single()["count"]
            report = {
                "nodes": nodes,
                "relationships": relationships,
                "labels": label_count,
                "relationship_types": type_count,
            }
        expected = {
            "nodes": EXPECTED_NODES,
            "relationships": expected_relationships,
            "labels": 11,
            "relationship_types": 24 if expected_relationships == EXPECTED_RELATIONSHIPS else None,
        }
        for key, value in expected.items():
            if value is not None and report[key] != value:
                raise ValueError(f"store {key} mismatch: expected {value}, got {report[key]}")
        (target / "verification-report.json").write_text(
            json.dumps(report, indent=2, sort_keys=True) + "\n", encoding="utf-8"
        )
        print(json.dumps(report, indent=2, sort_keys=True), flush=True)
    finally:
        if driver is not None:
            driver.close()
        rw.stop_process(process)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--source", type=Path, default=DEFAULT_SOURCE)
    parser.add_argument("--target-dir", type=Path, default=DEFAULT_TARGET)
    parser.add_argument("--prepared-dir", type=Path, default=None)
    parser.add_argument("--neo4j-home", type=Path, default=DEFAULT_NEO4J_HOME)
    parser.add_argument("--java-home", type=Path, default=DEFAULT_JAVA_HOME)
    parser.add_argument("--heap-size", default="8G")
    parser.add_argument("--edge-limit", type=int, default=0)
    parser.add_argument("--skip-prepare", action="store_true")
    parser.add_argument("--skip-import", action="store_true")
    parser.add_argument("--check", action="store_true")
    parser.add_argument("--verify-store-counts", action="store_true")
    parser.add_argument("--work-dir", type=Path, default=Path("/tmp/neo4j-hetionet-verify"))
    parser.add_argument("--cleanup-prepared", action="store_true")
    args = parser.parse_args()

    prepared = args.prepared_dir or args.target_dir / "prepared-csv"
    if not args.source.is_dir():
        parser.error(f"source repository does not exist: {args.source}")
    if args.edge_limit < 0:
        parser.error("--edge-limit must be >= 0")
    if not args.skip_prepare:
        prepare(args.source, prepared, args.edge_limit)
    if not args.skip_import:
        run_import(args.target_dir, prepared, args.neo4j_home, args.java_home, args.heap_size)
    if args.check:
        run_check(args.target_dir, args.neo4j_home, args.java_home, args.heap_size)
    if args.verify_store_counts:
        verify_store(
            args.target_dir,
            args.source,
            args.neo4j_home,
            args.java_home,
            args.work_dir,
            args.edge_limit or EXPECTED_RELATIONSHIPS,
        )
    if args.cleanup_prepared:
        shutil.rmtree(prepared)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
