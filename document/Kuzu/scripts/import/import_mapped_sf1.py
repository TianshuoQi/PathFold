#!/usr/bin/env python3
"""Import LSQB or FinBench SF1 into Kuzu from repository YAML mappings."""

from __future__ import annotations

import argparse
import csv
import datetime as dt
import json
import os
import shutil
import tempfile
import time
import uuid
from pathlib import Path
from typing import Any, TextIO

import yaml

DATA_ROOT = os.environ.get("PATHFOLD_DATA_ROOT", "data")  # see experiments/environment.md


REPO_ROOT = Path(__file__).resolve().parents[3]
DEFAULTS = {
    "lsqb": {
        "source": Path(DATA_ROOT, "datasets/lsqb/social-network-sf1-projected-fk"),
        "target": Path(DATA_ROOT, "imported_data/kuzu/lsqb/sf1"),
        "graph": REPO_ROOT / "NeuG/scripts/import/configs/lsqb/graph-lsqb.yaml",
        "mapping": REPO_ROOT / "NeuG/scripts/import/configs/lsqb/import-lsqb.yaml",
    },
    "finbench": {
        "source": Path(DATA_ROOT, "datasets/finbench/sf1/snapshot"),
        "target": Path(DATA_ROOT, "imported_data/kuzu/finbench"),
        "graph": REPO_ROOT / "NeuG/scripts/import/configs/finbench/graph-finbench.yaml",
        "mapping": REPO_ROOT / "NeuG/scripts/import/configs/finbench/import-finbench-sf1.yaml",
    },
}

EXPECTED_COUNTS = {
    "lsqb": {
        "Company": 1575,
        "University": 6380,
        "Continent": 6,
        "Country": 111,
        "City": 1343,
        "Tag": 16080,
        "TagClass": 71,
        "Forum": 109617,
        "Comment": 2580332,
        "Post": 1229275,
        "Person": 11000,
        "City_isPartOf_Country": 1343,
        "Comment_hasCreator_Person": 2580332,
        "Comment_hasTag_Tag": 3148317,
        "Comment_isLocatedIn_Country": 2580332,
        "Comment_replyOf_Comment": 1305740,
        "Comment_replyOf_Post": 1274592,
        "Company_isLocatedIn_Country": 1575,
        "Country_isPartOf_Continent": 111,
        "Forum_containerOf_Post": 1229275,
        "Forum_hasMember_Person": 3268415,
        "Forum_hasModerator_Person": 109617,
        "Forum_hasTag_Tag": 354213,
        "Person_hasInterest_Tag": 255596,
        "Person_isLocatedIn_City": 11000,
        "Person_knows_Person": 226293,
        "Person_likes_Comment": 1668015,
        "Person_likes_Post": 853145,
        "Person_studyAt_University": 8880,
        "Person_workAt_Company": 23600,
        "Post_hasCreator_Person": 1229275,
        "Post_hasTag_Tag": 815205,
        "Post_isLocatedIn_Country": 1229275,
        "TagClass_isSubclassOf_TagClass": 70,
        "Tag_hasType_TagClass": 16080,
        "University_isLocatedIn_City": 6380,
    },
    "finbench": {
        "Person": 77671,
        "Company": 38857,
        "Account": 204771,
        "Loan": 137811,
        "Medium": 96972,
        "PersonOwnAccount": 136526,
        "CompanyOwnAccount": 68245,
        "PersonApplyLoan": 92078,
        "CompanyApplyLoan": 45733,
        "PersonGuaranteePerson": 37883,
        "CompanyGuaranteeCompany": 18839,
        "PersonInvestCompany": 137839,
        "CompanyInvestCompany": 68041,
        "AccountTransferAccount": 794180,
        "AccountWithdrawAccount": 907482,
        "AccountRepayLoan": 263972,
        "LoanDepositAccount": 272417,
        "MediumSignInAccount": 258056,
    },
}


def load_yaml(path: Path) -> dict[str, Any]:
    with path.open("r", encoding="utf-8") as handle:
        value = yaml.safe_load(handle)
    if not isinstance(value, dict):
        raise ValueError(f"expected YAML mapping: {path}")
    return value


def kuzu_type(value: dict[str, Any]) -> str:
    primitive = value.get("primitive_type")
    if primitive:
        try:
            return {
                "DT_SIGNED_INT32": "INT32",
                "DT_SIGNED_INT64": "INT64",
                "DT_DOUBLE": "DOUBLE",
                "DT_BOOL": "BOOL",
            }[primitive]
        except KeyError as exc:
            raise ValueError(f"unsupported primitive type: {primitive}") from exc
    if "string" in value:
        return "STRING"
    temporal = value.get("temporal", {})
    if "datetime" in temporal:
        return "TIMESTAMP"
    if "date" in temporal:
        return "DATE"
    raise ValueError(f"unsupported property type: {value}")


def schema_specs(graph: dict[str, Any]) -> tuple[dict[str, Any], dict[str, Any]]:
    schema = graph["schema"]
    nodes: dict[str, Any] = {}
    for item in schema["vertex_types"]:
        properties = [
            (prop["property_name"], kuzu_type(prop["property_type"]))
            for prop in item["properties"]
        ]
        nodes[item["type_name"]] = {
            "properties": properties,
            "primary_keys": item["primary_keys"],
        }
    edges: dict[str, Any] = {}
    for item in schema["edge_types"]:
        properties = [
            (prop["property_name"], kuzu_type(prop["property_type"]))
            for prop in item.get("properties", [])
        ]
        pairs = [
            (pair["source_vertex"], pair["destination_vertex"])
            for pair in item["vertex_type_pair_relations"]
        ]
        edges[item["type_name"]] = {"properties": properties, "pairs": pairs}
    return nodes, edges


def create_schema(
    conn: object, nodes: dict[str, Any], edges: dict[str, Any]
) -> None:
    for name, spec in nodes.items():
        columns = ", ".join(f"{prop} {kind}" for prop, kind in spec["properties"])
        primary = ", ".join(spec["primary_keys"])
        conn.execute(f"CREATE NODE TABLE {name} ({columns}, PRIMARY KEY({primary}))")
    for name, spec in edges.items():
        pairs = ", ".join(f"FROM {source} TO {target}" for source, target in spec["pairs"])
        properties = "".join(
            f", {prop} {kind}" for prop, kind in spec["properties"]
        )
        conn.execute(f"CREATE REL TABLE {name} ({pairs}{properties})")


def normalized_value(value: str, kind: str) -> str:
    if not value:
        return value
    if kind in {"INT32", "INT64"}:
        return str(int(value))
    return value


def input_rows(path: Path) -> tuple[list[str], TextIO, Any]:
    handle = path.open("r", encoding="utf-8", newline="")
    reader = csv.reader(handle, delimiter="|", quoting=csv.QUOTE_NONE)
    try:
        header = next(reader)
    except Exception:
        handle.close()
        raise
    return header, handle, reader


def check_column(path: Path, header: list[str], mapping: dict[str, Any]) -> int:
    column = mapping["column"]
    index = int(column["index"])
    expected = str(column["name"])
    if index >= len(header) or header[index] != expected:
        actual = header[index] if index < len(header) else "<missing>"
        raise ValueError(
            f"{path}: column {index} expected {expected!r}, found {actual!r}"
        )
    return index


def normalize_node(
    source: Path,
    output: Path,
    mapping: dict[str, Any],
    property_types: dict[str, str],
) -> int:
    columns = mapping["column_mappings"]
    count = 0
    with output.open("w", encoding="utf-8", newline="") as target:
        writer = csv.writer(
            target, delimiter="|", quoting=csv.QUOTE_NONE, lineterminator="\n"
        )
        writer.writerow([column["property"] for column in columns])
        for input_name in mapping["inputs"]:
            path = source / input_name
            header, handle, reader = input_rows(path)
            try:
                indexes = [check_column(path, header, column) for column in columns]
                for row in reader:
                    writer.writerow(
                        normalized_value(row[index], property_types[column["property"]])
                        for index, column in zip(indexes, columns, strict=True)
                    )
                    count += 1
            finally:
                handle.close()
    return count


def normalize_edge(
    source: Path,
    output: Path,
    mapping: dict[str, Any],
    edge_property_types: dict[str, str],
    node_property_types: dict[str, dict[str, str]],
) -> int:
    triplet = mapping["type_triplet"]
    source_columns = mapping["source_vertex_mappings"]
    target_columns = mapping["destination_vertex_mappings"]
    property_columns = mapping.get("column_mappings", [])
    if len(source_columns) != 1 or len(target_columns) != 1:
        raise ValueError(f"composite relationship keys are not supported: {triplet}")
    count = 0
    with output.open("w", encoding="utf-8", newline="") as target:
        writer = csv.writer(
            target, delimiter="|", quoting=csv.QUOTE_NONE, lineterminator="\n"
        )
        writer.writerow(["from", "to", *[item["property"] for item in property_columns]])
        for input_name in mapping["inputs"]:
            path = source / input_name
            header, handle, reader = input_rows(path)
            try:
                source_index = check_column(path, header, source_columns[0])
                target_index = check_column(path, header, target_columns[0])
                property_indexes = [
                    check_column(path, header, column) for column in property_columns
                ]
                source_property = source_columns[0]["property"]
                target_property = target_columns[0]["property"]
                source_kind = node_property_types[triplet["source_vertex"]][source_property]
                target_kind = node_property_types[triplet["destination_vertex"]][target_property]
                for row in reader:
                    values = [
                        normalized_value(row[source_index], source_kind),
                        normalized_value(row[target_index], target_kind),
                    ]
                    values.extend(
                        normalized_value(
                            row[index], edge_property_types[column["property"]]
                        )
                        for index, column in zip(
                            property_indexes, property_columns, strict=True
                        )
                    )
                    writer.writerow(values)
                    count += 1
            finally:
                handle.close()
    return count


def scalar_count(conn: object, query: str) -> int:
    result = conn.execute(query)
    if not result.has_next():
        raise RuntimeError(f"count query returned no rows: {query}")
    return int(result.get_next()[0])


def write_report(path: Path, report: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(".json.tmp")
    temporary.write_text(
        json.dumps(report, ensure_ascii=False, indent=2, sort_keys=True) + "\n",
        encoding="utf-8",
    )
    temporary.replace(path)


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


def import_dataset(
    dataset: str,
    source: Path,
    target: Path,
    graph_path: Path,
    mapping_path: Path,
    overwrite: bool,
    report_path: Path,
    threads: int,
    buffer_pool_size: int = 0,
) -> None:
    started = time.monotonic()
    report: dict[str, Any] = {
        "status": "running",
        "dataset": dataset,
        "source": str(source),
        "target": str(target),
        "graph_config": str(graph_path),
        "mapping_config": str(mapping_path),
        "threads": threads,
        "buffer_pool_size": buffer_pool_size,
        "normalized_counts": {},
        "database_counts": {},
    }
    if not source.is_dir():
        raise FileNotFoundError(f"source directory does not exist: {source}")
    if target.exists() and not overwrite:
        raise FileExistsError(f"target exists; pass --overwrite: {target}")
    write_report(report_path, report)
    graph = load_yaml(graph_path)
    mapping = load_yaml(mapping_path)
    nodes, edges = schema_specs(graph)
    node_properties = {
        name: dict(spec["properties"]) for name, spec in nodes.items()
    }
    edge_properties = {
        name: dict(spec["properties"]) for name, spec in edges.items()
    }
    target.parent.mkdir(parents=True, exist_ok=True)
    build_target = target.parent / f".{target.name}-import-{uuid.uuid4().hex}"

    import kuzu

    report["kuzu_version"] = kuzu.__version__
    try:
        with tempfile.TemporaryDirectory(prefix=f"kuzu_{dataset}_normalize_") as tmp:
            normalized = Path(tmp)
            normalized_nodes: list[tuple[str, Path]] = []
            for node_mapping in mapping["vertex_mappings"]:
                table = node_mapping["type_name"]
                output = normalized / f"node-{table}.csv"
                count = normalize_node(
                    source, output, node_mapping, node_properties[table]
                )
                report["normalized_counts"][table] = count
                normalized_nodes.append((table, output))
                print(f"normalized node {table}: {count}", flush=True)

            normalized_edges: list[tuple[str, str, str, Path]] = []
            for edge_mapping in mapping["edge_mappings"]:
                triplet = edge_mapping["type_triplet"]
                table = triplet["edge"]
                source_table = triplet["source_vertex"]
                target_table = triplet["destination_vertex"]
                output = normalized / f"edge-{table}.csv"
                count = normalize_edge(
                    source,
                    output,
                    edge_mapping,
                    edge_properties[table],
                    node_properties,
                )
                report["normalized_counts"][table] = count
                normalized_edges.append((table, source_table, target_table, output))
                print(f"normalized edge {table}: {count}", flush=True)
            write_report(report_path, report)

            db = kuzu.Database(str(build_target), buffer_pool_size=buffer_pool_size, max_num_threads=threads)
            conn = kuzu.Connection(db, num_threads=threads)
            create_schema(conn, nodes, edges)
            for table, path in normalized_nodes:
                conn.execute(f"COPY {table} FROM '{path}' (HEADER=true, DELIM='|')")
                print(f"imported node {table}", flush=True)
            for table, source_table, target_table, path in normalized_edges:
                conn.execute(
                    f"COPY {table} FROM '{path}' "
                    f"(HEADER=true, DELIM='|', FROM='{source_table}', TO='{target_table}')"
                )
                print(f"imported edge {table}", flush=True)

            for table in [*nodes, *edges]:
                expected = int(report["normalized_counts"][table])
                query = (
                    f"MATCH (n:{table}) RETURN count(n)"
                    if table in nodes
                    else f"MATCH ()-[r:{table}]->() RETURN count(r)"
                )
                actual = scalar_count(conn, query)
                report["database_counts"][table] = actual
                print(
                    f"validated {table}: expected={expected} actual={actual}",
                    flush=True,
                )
                if actual != expected:
                    raise RuntimeError(
                        f"{table} database count mismatch: expected {expected}, got {actual}"
                    )
            del conn
            del db

        publish(build_target, target, overwrite)
        report["status"] = "completed"
        print(f"import complete: {target}", flush=True)
    except Exception as exc:
        report["status"] = "failed"
        report["error"] = f"{type(exc).__name__}: {exc}"
        if build_target.exists():
            report["partial_database"] = str(build_target)
            print(f"partial database retained: {build_target}", flush=True)
        raise
    finally:
        report["elapsed_seconds"] = round(time.monotonic() - started, 6)
        write_report(report_path, report)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("dataset", choices=sorted(DEFAULTS))
    parser.add_argument("--source", type=Path)
    parser.add_argument("--target", type=Path)
    parser.add_argument("--graph-config", type=Path)
    parser.add_argument("--mapping-config", type=Path)
    parser.add_argument("--report", type=Path)
    parser.add_argument("--threads", type=int, default=os.cpu_count() or 1)
    parser.add_argument("--buffer-pool-size", type=int, default=0, help="Buffer pool bytes; 0 uses Kuzu's default.")
    parser.add_argument("--overwrite", action="store_true")
    args = parser.parse_args()
    if args.threads < 1:
        parser.error("--threads must be at least 1")
    if args.buffer_pool_size < 0:
        parser.error("--buffer-pool-size must be nonnegative")
    defaults = DEFAULTS[args.dataset]
    timestamp = dt.datetime.now().strftime("%Y%m%d-%H%M%S")
    report = args.report or (
        Path(DATA_ROOT, "logs/kuzu/import")
        / dt.date.today().isoformat()
        / f"{args.dataset}-sf1-import-{timestamp}.json"
    )
    import_dataset(
        args.dataset,
        args.source or defaults["source"],
        args.target or defaults["target"],
        args.graph_config or defaults["graph"],
        args.mapping_config or defaults["mapping"],
        args.overwrite,
        report,
        args.threads,
        args.buffer_pool_size,
    )
    print(f"wrote {report}", flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
