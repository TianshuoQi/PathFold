#!/usr/bin/env python3
"""Reopen and independently verify the four imported Kuzu SF1 databases."""

from __future__ import annotations

import argparse
import datetime as dt
import importlib.util
import json
import sys
from pathlib import Path
from typing import Any
import os

DATA_ROOT = os.environ.get("PATHFOLD_DATA_ROOT", "data")  # see experiments/environment.md


THIS_DIR = Path(__file__).resolve().parent


def load_module(name: str, path: Path):
    spec = importlib.util.spec_from_file_location(name, path)
    if spec is None or spec.loader is None:
        raise RuntimeError(f"cannot load {path}")
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


mapped = load_module("kuzu_mapped_import_verifier", THIS_DIR / "import_mapped_sf1.py")
ldbc = load_module("kuzu_ldbc_import_verifier", THIS_DIR / "import_ldbc.py")


DATABASES = {
    "lsqb": Path(DATA_ROOT, "imported_data/kuzu/lsqb/sf1"),
    "finbench": Path(DATA_ROOT, "imported_data/kuzu/finbench"),
    "bi": Path(DATA_ROOT, "imported_data/kuzu/bi-sf1"),
    "ic": Path(DATA_ROOT, "imported_data/kuzu/ic-sf1"),
}


def scalar_count(conn: object, query: str) -> int:
    result = conn.execute(query)
    if not result.has_next():
        raise RuntimeError(f"query returned no row: {query}")
    return int(result.get_next()[0])


def result_rows(result: object) -> list[dict[str, Any]]:
    columns = result.get_column_names()
    rows = []
    while result.has_next():
        rows.append(dict(zip(columns, result.get_next(), strict=True)))
    return rows


def json_safe(value: Any) -> Any:
    if isinstance(value, dict):
        return {key: json_safe(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [json_safe(item) for item in value]
    if isinstance(value, (dt.date, dt.datetime)):
        return value.isoformat()
    return value


def directory_size(path: Path) -> int:
    return sum(item.stat().st_size for item in path.rglob("*") if item.is_file())


def expected_schema(dataset: str) -> tuple[dict[str, list[tuple[str, str]]], dict[str, list[tuple[str, str]]]]:
    if dataset in {"lsqb", "finbench"}:
        defaults = mapped.DEFAULTS[dataset]
        graph = mapped.load_yaml(defaults["graph"])
        nodes, edges = mapped.schema_specs(graph)
        return (
            {name: spec["properties"] for name, spec in nodes.items()},
            {name: spec["properties"] for name, spec in edges.items()},
        )
    rel_specs = ldbc.IC_REL_SOURCES if dataset == "ic" else ldbc.BI_REL_SOURCES
    edges: dict[str, list[tuple[str, str]]] = {}
    for spec in rel_specs:
        edges.setdefault(spec.table, list(spec.properties))
    return ldbc.NODE_COLUMNS, edges


def sample_query(dataset: str) -> str:
    return {
        "lsqb": "MATCH (p:Person) RETURN p.PersonId AS id LIMIT 1",
        "finbench": (
            "MATCH (a:Account)-[r:AccountTransferAccount]->() "
            "RETURN a.createTime AS nodeTimestamp, a.isBlocked AS blocked, "
            "a.lastLoginTime AS epochMillis, r.timestamp AS relTimestamp, "
            "r.orderNum AS orderNum LIMIT 1"
        ),
        "bi": (
            "MATCH (p:PERSON) RETURN p.birthday AS birthday, "
            "p.creationDate AS creationDate LIMIT 1"
        ),
        "ic": (
            "MATCH (p:PERSON) RETURN p.birthday AS birthday, "
            "p.creationDate AS creationDate LIMIT 1"
        ),
    }[dataset]


def verify_dataset(dataset: str, path: Path) -> dict[str, Any]:
    import kuzu

    if not path.is_dir():
        raise FileNotFoundError(f"database directory does not exist: {path}")
    expected_counts = (
        mapped.EXPECTED_COUNTS[dataset]
        if dataset in mapped.EXPECTED_COUNTS
        else ldbc.EXPECTED_COUNTS[dataset]
    )
    expected_nodes, expected_edges = expected_schema(dataset)
    db = kuzu.Database(str(path), read_only=True)
    conn = kuzu.Connection(db, num_threads=1)
    tables = result_rows(conn.execute("CALL show_tables() RETURN *"))
    actual_tables = {row["name"]: row["type"] for row in tables}
    expected_tables = {
        **{name: "NODE" for name in expected_nodes},
        **{name: "REL" for name in expected_edges},
    }
    if actual_tables != expected_tables:
        raise RuntimeError(
            f"{dataset}: table schema mismatch; expected={expected_tables}, actual={actual_tables}"
        )

    counts: dict[str, int] = {}
    properties: dict[str, list[dict[str, Any]]] = {}
    for table, table_type in expected_tables.items():
        query = (
            f"MATCH (n:{table}) RETURN count(n)"
            if table_type == "NODE"
            else f"MATCH ()-[r:{table}]->() RETURN count(r)"
        )
        actual = scalar_count(conn, query)
        expected = expected_counts[table]
        if actual != expected:
            raise RuntimeError(
                f"{dataset}.{table}: expected {expected} rows, found {actual}"
            )
        counts[table] = actual
        info = result_rows(conn.execute(f'CALL table_info("{table}") RETURN *'))
        properties[table] = info
        actual_property_types = [(row["name"], row["type"]) for row in info]
        expected_property_types = (
            expected_nodes[table] if table_type == "NODE" else expected_edges[table]
        )
        if actual_property_types != expected_property_types:
            raise RuntimeError(
                f"{dataset}.{table}: property schema mismatch; "
                f"expected={expected_property_types}, actual={actual_property_types}"
            )

    sample_result = conn.execute(sample_query(dataset))
    sample_columns = sample_result.get_column_names()
    sample_values = sample_result.get_next() if sample_result.has_next() else []
    sample = {
        column: {
            "value": json_safe(value),
            "python_type": type(value).__name__,
        }
        for column, value in zip(sample_columns, sample_values, strict=True)
    }
    del conn
    del db
    return {
        "path": str(path),
        "size_bytes": directory_size(path),
        "table_count": len(tables),
        "node_table_count": len(expected_nodes),
        "rel_table_count": len(expected_edges),
        "counts": counts,
        "properties": properties,
        "sample": sample,
    }


def write_report(path: Path, report: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(".json.tmp")
    temporary.write_text(
        json.dumps(report, ensure_ascii=False, indent=2, sort_keys=True) + "\n",
        encoding="utf-8",
    )
    temporary.replace(path)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--report", type=Path)
    args = parser.parse_args()
    timestamp = dt.datetime.now().strftime("%Y%m%d-%H%M%S")
    report_path = args.report or (
        Path(DATA_ROOT, "logs/kuzu/import")
        / dt.date.today().isoformat()
        / f"sf1-verification-{timestamp}.json"
    )
    import kuzu

    report: dict[str, Any] = {
        "status": "running",
        "kuzu_version": kuzu.__version__,
        "databases": {},
    }
    write_report(report_path, report)
    try:
        for dataset, path in DATABASES.items():
            report["databases"][dataset] = verify_dataset(dataset, path)
            print(f"verified {dataset}: {path}", flush=True)
        report["status"] = "completed"
    except Exception as exc:
        report["status"] = "failed"
        report["error"] = f"{type(exc).__name__}: {exc}"
        raise
    finally:
        write_report(report_path, report)
    print(f"wrote {report_path}", flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
