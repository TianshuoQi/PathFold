#!/usr/bin/env python3
"""Prepare and import Hetionet v1.0 into a local NeuG build."""

from __future__ import annotations

import argparse
import csv
import gzip
import io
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

import yaml

DATA_ROOT = os.environ.get("PATHFOLD_DATA_ROOT", "data")  # see experiments/environment.md


REPO_ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(REPO_ROOT / "experiments/_shared/scripts/import"))
from hetionet_source import load_metadata, edge_text_stream


DEFAULT_SOURCE = Path(DATA_ROOT, "datasets/hetionet")
DEFAULT_TARGET = Path(DATA_ROOT, "imported_data/pathfold/hetionet")
DEFAULT_REPORT_ROOT = Path(DATA_ROOT, "logs/neug/import")
LOCAL_NEUG_ROOT = Path(
    os.environ.get("NEUG_ROOT", str(Path.home() / "workspace" / "neug"))
).expanduser().resolve()
DEFAULT_BULK_LOADER = LOCAL_NEUG_ROOT / "build/tools/utils/bulk_loader"
EDGE_GIT_BLOB = "81f59db48939d980265de7ecb79f33c0bdd1330b"
EXPECTED_NODES = 47_031
EXPECTED_RELATIONSHIPS = 2_250_197


def prepare_csv(
    source: Path,
    output: Path,
    labels: dict[str, str],
    relationships: dict[str, tuple[str, str, str]],
) -> tuple[dict[str, int], dict[str, int]]:
    node_counts = {label: 0 for label in labels.values()}
    relationship_counts = {spec[0]: 0 for spec in relationships.values()}
    with ExitStack() as stack:
        node_writers: dict[str, csv.writer] = {}
        for label in labels.values():
            handle = stack.enter_context(
                (output / f"node-{label}.csv").open(
                    "w", encoding="utf-8", newline=""
                )
            )
            writer = csv.writer(handle, delimiter="|", lineterminator="\n")
            writer.writerow(["id", "identifier", "name", "kind"])
            node_writers[label] = writer

        with (source / "hetnet/tsv/hetionet-v1.0-nodes.tsv").open(
            encoding="utf-8-sig", newline=""
        ) as handle:
            for row in csv.DictReader(handle, delimiter="\t"):
                label = labels[row["kind"]]
                full_id = row["id"]
                node_writers[label].writerow(
                    [full_id, full_id.split("::", 1)[1], row["name"], row["kind"]]
                )
                node_counts[label] += 1

        relationship_writers: dict[str, csv.writer] = {}
        for rel_type, _source_label, _target_label in relationships.values():
            handle = stack.enter_context(
                (output / f"rel-{rel_type}.csv").open(
                    "w", encoding="utf-8", newline=""
                )
            )
            writer = csv.writer(handle, delimiter="|", lineterminator="\n")
            writer.writerow(["from", "to", "metaedge"])
            relationship_writers[rel_type] = writer

        with edge_text_stream(source) as handle:
            for row in csv.DictReader(handle, delimiter="\t"):
                abbreviation = row["metaedge"]
                rel_type = relationships[abbreviation][0]
                relationship_writers[rel_type].writerow(
                    [row["source"], row["target"], abbreviation]
                )
                relationship_counts[rel_type] += 1

    if sum(node_counts.values()) != EXPECTED_NODES:
        raise ValueError(f"node count mismatch: {sum(node_counts.values())}")
    if sum(relationship_counts.values()) != EXPECTED_RELATIONSHIPS:
        raise ValueError(
            f"relationship count mismatch: {sum(relationship_counts.values())}"
        )
    return node_counts, relationship_counts


def varchar(max_length: int) -> dict[str, object]:
    return {"string": {"varchar": {"max_length": max_length}}}


def write_configs(
    output: Path,
    labels: dict[str, str],
    relationships: dict[str, tuple[str, str, str]],
    node_counts: dict[str, int],
) -> tuple[Path, Path]:
    vertex_types = []
    for type_id, label in enumerate(labels.values()):
        vertex_types.append(
            {
                "type_id": type_id,
                "type_name": label,
                "x_csr_params": {"max_vertex_num": node_counts[label] + 16},
                "properties": [
                    {"property_id": 0, "property_name": "id", "property_type": varchar(64)},
                    {
                        "property_id": 1,
                        "property_name": "identifier",
                        "property_type": varchar(64),
                    },
                    {
                        "property_id": 2,
                        "property_name": "name",
                        "property_type": varchar(256),
                    },
                    {
                        "property_id": 3,
                        "property_name": "kind",
                        "property_type": varchar(32),
                    },
                ],
                "primary_keys": ["id"],
            }
        )

    edge_types = []
    for type_id, (rel_type, source_label, target_label) in enumerate(
        relationships.values()
    ):
        edge_types.append(
            {
                "type_id": type_id,
                "type_name": rel_type,
                "properties": [
                    {
                        "property_id": 0,
                        "property_name": "metaedge",
                        "property_type": varchar(8),
                    }
                ],
                "vertex_type_pair_relations": [
                    {
                        "source_vertex": source_label,
                        "destination_vertex": target_label,
                        "relation": "MANY_TO_MANY",
                    }
                ],
            }
        )

    graph_doc = {
        "name": "hetionet",
        "store_type": "mutable_csr",
        "schema": {"vertex_types": vertex_types, "edge_types": edge_types},
    }
    import_doc = {
        "graph": "hetionet",
        "loading_config": {
            "data_source": {"scheme": "file", "location": str(output)},
            "import_option": "init",
            "format": {
                "type": "csv",
                "metadata": {
                    "delimiter": "|",
                    "header_row": True,
                    "quoting": True,
                    "quote_char": '"',
                    "double_quote": True,
                    "escaping": False,
                    "batch_reader": False,
                    "null_values": [""],
                },
            },
        },
        "vertex_mappings": [],
        "edge_mappings": [],
    }
    for label in labels.values():
        import_doc["vertex_mappings"].append(
            {
                "type_name": label,
                "inputs": [f"node-{label}.csv"],
                "column_mappings": [
                    {"column": {"index": index, "name": name}, "property": name}
                    for index, name in enumerate(["id", "identifier", "name", "kind"])
                ],
            }
        )
    for rel_type, source_label, target_label in relationships.values():
        import_doc["edge_mappings"].append(
            {
                "type_triplet": {
                    "edge": rel_type,
                    "source_vertex": source_label,
                    "destination_vertex": target_label,
                },
                "inputs": [f"rel-{rel_type}.csv"],
                "source_vertex_mappings": [
                    {"column": {"index": 0, "name": "from"}}
                ],
                "destination_vertex_mappings": [
                    {"column": {"index": 1, "name": "to"}}
                ],
                "column_mappings": [
                    {
                        "column": {"index": 2, "name": "metaedge"},
                        "property": "metaedge",
                    }
                ],
            }
        )

    graph_path = output / "graph-hetionet.yaml"
    import_path = output / "import-hetionet.yaml"
    for path, document in ((graph_path, graph_doc), (import_path, import_doc)):
        with path.open("w", encoding="utf-8") as handle:
            yaml.safe_dump(document, handle, sort_keys=False)
    return graph_path, import_path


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


def import_hetionet(
    source: Path,
    target: Path,
    bulk_loader: Path,
    report_path: Path,
    overwrite: bool,
    parallelism: int,
) -> None:
    started = time.monotonic()
    labels, relationships = load_metadata(source)
    if not bulk_loader.is_file():
        raise FileNotFoundError(f"NeuG bulk_loader not found: {bulk_loader}")
    target.parent.mkdir(parents=True, exist_ok=True)
    report_path.parent.mkdir(parents=True, exist_ok=True)
    build_target = target.parent / f".{target.name}-import-{uuid.uuid4().hex}"
    report: dict[str, object] = {
        "status": "running",
        "source": str(source),
        "target": str(target),
        "bulk_loader": str(bulk_loader),
    }
    try:
        if target.exists() and not overwrite:
            raise FileExistsError(f"target exists; pass --overwrite: {target}")
        with tempfile.TemporaryDirectory(prefix="neug-hetionet-prepare-") as temporary:
            prepared = Path(temporary)
            node_counts, relationship_counts = prepare_csv(
                source, prepared, labels, relationships
            )
            graph_config, import_config = write_configs(
                prepared, labels, relationships, node_counts
            )
            config_archive = report_path.parent / f"{report_path.stem}-configs"
            config_archive.mkdir(parents=True, exist_ok=True)
            for config in (graph_config, import_config):
                shutil.copy2(config, config_archive / config.name)
            report["config_archive"] = str(config_archive)
            report["source_node_counts"] = node_counts
            report["source_relationship_counts"] = relationship_counts
            command = [
                str(bulk_loader),
                "-g",
                str(graph_config),
                "-l",
                str(import_config),
                "-d",
                str(build_target),
                "-p",
                str(parallelism),
                "--build-csr-in-mem",
            ]
            report["command"] = command
            print(" ".join(command), flush=True)
            subprocess.run(command, check=True)
        publish(build_target, target, overwrite)
        report["status"] = "completed"
        report["nodes"] = EXPECTED_NODES
        report["relationships"] = EXPECTED_RELATIONSHIPS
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
    parser.add_argument("--bulk-loader", type=Path, default=DEFAULT_BULK_LOADER)
    parser.add_argument("--report", type=Path)
    parser.add_argument("--overwrite", action="store_true")
    parser.add_argument("-p", "--parallelism", type=int, default=4)
    args = parser.parse_args()
    if args.parallelism < 1:
        parser.error("--parallelism must be >= 1")
    source = args.source.expanduser().resolve()
    target = args.target.expanduser().resolve()
    timestamp = time.strftime("%Y%m%d-%H%M%S")
    report = (
        args.report.expanduser().resolve()
        if args.report
        else DEFAULT_REPORT_ROOT / f"hetionet-{timestamp}.json"
    )
    import_hetionet(
        source,
        target,
        args.bulk_loader.expanduser().resolve(),
        report,
        args.overwrite,
        args.parallelism,
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
