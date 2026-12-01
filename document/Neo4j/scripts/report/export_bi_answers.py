#!/usr/bin/env python3
"""Export canonical Neo4j answers for LDBC SNB BI SF1.

The output is meant for correctness comparison, not performance benchmarking.
Each parameter row is executed once and written as one JSONL record containing
the original parameters, returned rows, row count, status, elapsed time, and a
stable hash over the returned rows.
"""

from __future__ import annotations

import argparse
import csv
import datetime as dt
import hashlib
import importlib.util
import json
import re
import sys
import time
from dataclasses import dataclass
from dataclasses import replace
from pathlib import Path
from typing import Any
import os

DATA_ROOT = os.environ.get("PATHFOLD_DATA_ROOT", "data")  # see experiments/environment.md


NEO4J_ROOT = Path(__file__).resolve().parents[2]
RUN_WORKLOAD = NEO4J_ROOT / "scripts" / "benchmark" / "run_workload.py"
QUERY_ROOT = NEO4J_ROOT / "queries" / "baseline" / "ldbc-bi"
DEFAULT_PARAM_DIR = Path(DATA_ROOT, "parameters/ldbc_snb_bi/parameters-sf1")
DEFAULT_OUT_DIR = Path(DATA_ROOT, "answers/neo4j/bi-sf1")
DEFAULT_WORK_DIR = Path("/tmp/neo4j-bi-answer-export")


EXPECTED_LABEL_COUNTS = {
    "City": 1343,
    "Comment": 1739438,
    "Company": 1575,
    "Continent": 6,
    "Country": 111,
    "Forum": 100827,
    "Message": 2860664,
    "Organisation": 7955,
    "Person": 10295,
    "Place": 1460,
    "Post": 1121226,
    "Tag": 16080,
    "TagClass": 71,
    "University": 6380,
}

EXPECTED_REL_COUNTS = {
    "CONTAINER_OF": 1121226,
    "HAS_CREATOR": 2860664,
    "HAS_INTEREST": 238052,
    "HAS_MEMBER": 2909768,
    "HAS_MODERATOR": 100827,
    "HAS_TAG": 3256648,
    "HAS_TYPE": 16080,
    "IS_LOCATED_IN": 2878914,
    "IS_PART_OF": 1454,
    "IS_SUBCLASS_OF": 70,
    "KNOWS": 173014,
    "LIKES": 1870268,
    "REPLY_OF": 1739438,
    "STUDY_AT": 8309,
    "WORK_AT": 22044,
}


@dataclass(frozen=True)
class QuerySpec:
    query_id: str
    query_file: str
    parameter_files: tuple[str, ...]
    setup_files: tuple[str, ...] = ()


QUERY_SPECS = [
    QuerySpec("bi2", "bi-2.cypher", ("bi-2a.csv", "bi-2b.csv")),
    QuerySpec("bi3", "bi-3.cypher", ("bi-3.csv",)),
    QuerySpec("bi4", "bi-4.cypher", ("bi-4.csv",)),
    QuerySpec("bi5", "bi-5.cypher", ("bi-5.csv",)),
    QuerySpec("bi6", "bi-6.cypher", ("bi-6.csv",)),
    QuerySpec("bi8", "bi-8.cypher", ("bi-8a.csv", "bi-8b.csv")),
    QuerySpec("bi9", "bi-9.cypher", ("bi-9.csv",)),
    QuerySpec("bi10", "bi-10.cypher", ("bi-10a.csv", "bi-10b.csv")),
    QuerySpec("bi11", "bi-11.cypher", ("bi-11.csv",)),
    QuerySpec("bi13", "bi-13.cypher", ("bi-13.csv",)),
    QuerySpec("bi14", "bi-14.cypher", ("bi-14a.csv", "bi-14b.csv")),
    QuerySpec("bi15", "bi-15.cypher", ("bi-15a.csv", "bi-15b.csv")),
    QuerySpec("bi16", "bi-16.cypher", ("bi-16a.csv", "bi-16b.csv")),
    QuerySpec("bi17", "bi-17.cypher", ("bi-17.csv",)),
    QuerySpec("bi19", "bi-19.cypher", ("bi-19a.csv", "bi-19b.csv")),
    QuerySpec("bi20", "bi-20.cypher", ("bi-20a.csv", "bi-20b.csv")),
]


def load_run_workload_module():
    spec = importlib.util.spec_from_file_location("neo4j_run_workload_shared", RUN_WORKLOAD)
    if spec is None or spec.loader is None:
        raise RuntimeError(f"cannot load {RUN_WORKLOAD}")
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


rw = load_run_workload_module()


def canonical_json(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def result_hash(rows: list[dict[str, Any]]) -> str:
    return hashlib.sha256(canonical_json(rows).encode("utf-8")).hexdigest()


def split_semicolon_statements(text: str) -> list[str]:
    stripped = rw.strip_shell_directives(text)
    if not stripped:
        return []
    statements: list[str] = []
    current: list[str] = []
    quote: str | None = None
    escape = False
    for char in stripped:
        current.append(char)
        if escape:
            escape = False
            continue
        if char == "\\":
            escape = True
            continue
        if quote is not None:
            if char == quote:
                quote = None
            continue
        if char in {"'", '"'}:
            quote = char
            continue
        if char == ";":
            statement = "".join(current).strip()[:-1].strip()
            if statement:
                statements.append(statement)
            current = []
    tail = "".join(current).strip()
    if tail:
        statements.append(tail)
    return statements


def data_row_count(path: Path) -> int:
    with path.open("r", encoding="utf-8-sig", newline="") as handle:
        return max(sum(1 for _line in handle) - 1, 0)


def parse_query_filter(text: str | None) -> set[str] | None:
    if text is None or text.strip() == "":
        return None
    wanted = {item.strip().lower() for item in text.split(",") if item.strip()}
    return wanted or None


def parse_parameter_file_filter(text: str | None) -> set[str] | None:
    if text is None or text.strip() == "":
        return None
    wanted = {item.strip() for item in text.split(",") if item.strip()}
    return wanted or None


def select_specs(query_filter: set[str] | None) -> list[QuerySpec]:
    if query_filter is None:
        return QUERY_SPECS
    selected = []
    for spec in QUERY_SPECS:
        if spec.query_id.lower() in query_filter:
            selected.append(spec)
    missing = sorted(query_filter - {spec.query_id.lower() for spec in selected})
    if missing:
        raise ValueError(f"unknown query id(s): {', '.join(missing)}")
    return selected


def read_completed_keys(result_path: Path) -> set[tuple[str, int]]:
    completed = set()
    if not result_path.exists():
        return completed
    with result_path.open("r", encoding="utf-8") as handle:
        for line in handle:
            if not line.strip():
                continue
            try:
                item = json.loads(line)
            except json.JSONDecodeError:
                continue
            status = item.get("status")
            if status == "OK":
                completed.add((str(item.get("parameter_file")), int(item.get("parameter_index"))))
    return completed


def run_validation(session: object) -> dict[str, Any]:
    label_counts = {
        record["label"]: record["count"]
        for record in session.run(
            """
            CALL db.labels() YIELD label
            CALL {
              WITH label
              MATCH (n)
              WHERE label IN labels(n)
              RETURN count(n) AS count
            }
            RETURN label, count
            ORDER BY label
            """
        )
    }

    rel_counts = {
        record["type"]: record["count"]
        for record in session.run(
            """
            MATCH ()-[r]->()
            RETURN type(r) AS type, count(r) AS count
            ORDER BY type
            """
        )
    }

    totals = session.run("MATCH (n) RETURN count(n) AS nodes").single().data()
    totals.update(session.run("MATCH ()-[r]->() RETURN count(r) AS relationships").single().data())

    label_mismatches = {
        key: {"expected": EXPECTED_LABEL_COUNTS[key], "actual": actual}
        for key, actual in label_counts.items()
        if EXPECTED_LABEL_COUNTS[key] != actual
    }
    rel_mismatches = {
        key: {"expected": EXPECTED_REL_COUNTS[key], "actual": actual}
        for key, expected in EXPECTED_REL_COUNTS.items()
        if (actual := rel_counts.get(key)) != expected
    }
    extra_labels = sorted(set(label_counts) - set(EXPECTED_LABEL_COUNTS))
    missing_labels = sorted(set(EXPECTED_LABEL_COUNTS) - set(label_counts))
    extra_relationship_types = sorted(set(rel_counts) - set(EXPECTED_REL_COUNTS))
    missing_relationship_types = sorted(set(EXPECTED_REL_COUNTS) - set(rel_counts))
    return {
        "checked_at": dt.datetime.now(dt.timezone.utc).isoformat(),
        "status": "OK"
        if not label_mismatches
        and not rel_mismatches
        and not extra_labels
        and not missing_labels
        and not extra_relationship_types
        and not missing_relationship_types
        else "FAIL",
        "totals": totals,
        "labels": label_counts,
        "relationships": rel_counts,
        "label_mismatches": label_mismatches,
        "relationship_mismatches": rel_mismatches,
        "extra_labels": extra_labels,
        "missing_labels": missing_labels,
        "extra_relationship_types": extra_relationship_types,
        "missing_relationship_types": missing_relationship_types,
    }


def run_setup(session: object, setup_file: Path) -> dict[str, Any]:
    statements = split_semicolon_statements(setup_file.read_text(encoding="utf-8"))
    started = time.monotonic()
    details = []
    try:
        for idx, statement in enumerate(statements, start=1):
            statement_started = time.monotonic()
            result = session.run(statement, {})
            rows = [rw.json_safe(record.data()) for record in result]
            summary = result.consume()
            details.append(
                {
                    "statement": idx,
                    "seconds": round(time.monotonic() - statement_started, 6),
                    "row_count": len(rows),
                    "rows": rows,
                    "neo4j_result_available_after_ms": summary.result_available_after,
                    "neo4j_result_consumed_after_ms": summary.result_consumed_after,
                }
            )
        return {
            "setup_file": str(setup_file.relative_to(QUERY_ROOT)),
            "status": "OK",
            "seconds": round(time.monotonic() - started, 6),
            "statement_count": len(statements),
            "details": details,
        }
    except Exception as exc:
        return {
            "setup_file": str(setup_file.relative_to(QUERY_ROOT)),
            "status": "FAIL",
            "seconds": round(time.monotonic() - started, 6),
            "error": f"{type(exc).__name__}: {exc}",
            "statement_count": len(statements),
            "completed_statements": len(details),
        }


def write_manifest(out_dir: Path, specs: list[QuerySpec], param_dir: Path, args: argparse.Namespace) -> None:
    manifest = {
        "generated_at": dt.datetime.now(dt.timezone.utc).isoformat(),
        "system": "neo4j",
        "workload": "ldbc_snb_bi",
        "scale_factor": "sf1",
        "database_dir": str(args.db_dir),
        "query_root": str(QUERY_ROOT),
        "parameter_dir": str(param_dir),
        "format_version": 1,
        "canonical_hash": "sha256(json.dumps(rows, sort_keys=True, separators=(',', ':')))",
        "query_specs": [
            {
                "query_id": spec.query_id,
                "query_file": spec.query_file,
                "parameter_files": list(spec.parameter_files),
                "setup_files": list(spec.setup_files),
            }
            for spec in specs
        ],
        "excluded_query_files": [],
    }
    (out_dir / "manifest.json").write_text(json.dumps(manifest, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def write_readme(out_dir: Path) -> None:
    text = """# Neo4j BI SF1 Canonical Answers

This directory stores correctness answers, not benchmark timings.

Files:

- `manifest.json`: workload, query files, parameter files, and format metadata.
- `validation.json`: online Neo4j label/type counts checked before export.
- `setup.jsonl`: GDS graph setup records for BI19 and BI20.
- `results.csv`: TigerGraph-style full answer file with `query|variant|parameters|results`.
- `results/<query>/<parameter-file>.jsonl`: one JSON object per parameter row.
- `index.csv`: one summary row per parameter row, including `result_hash`.

Each result JSON object contains `query_id`, `query_file`, `parameter_file`,
`parameter_index`, `parameters`, `columns`, `rows`, `row_count`, `status`,
`seconds`, and `result_hash`. Other systems can compare either the full `rows`
array or the `result_hash` for the same `(query_id, parameter_file,
parameter_index)`.
"""
    (out_dir / "README.md").write_text(text, encoding="utf-8")


def clear_selected_outputs(out_dir: Path, specs: list[QuerySpec]) -> None:
    for spec in specs:
        query_out_dir = out_dir / "results" / spec.query_id
        for parameter_file in spec.parameter_files:
            result_path = query_out_dir / f"{Path(parameter_file).stem}.jsonl"
            if result_path.exists():
                result_path.unlink()


def query_number(query_id: str) -> str:
    match = re.fullmatch(r"bi(\d+)", query_id)
    return match.group(1) if match else query_id


def parameter_variant(parameter_file: str) -> str:
    stem = Path(parameter_file).stem
    match = re.fullmatch(r"bi-(\d+[ab]?)", stem)
    return match.group(1) if match else stem


def write_flat_results(out_dir: Path) -> None:
    records = []
    for path in sorted((out_dir / "results").glob("*/*.jsonl")):
        with path.open("r", encoding="utf-8") as handle:
            for line in handle:
                if not line.strip():
                    continue
                item = json.loads(line)
                records.append(item)
    records.sort(
        key=lambda item: (
            natural_key(str(item.get("query_id", ""))),
            str(item.get("parameter_file", "")),
            int(item.get("parameter_index") or 0),
        )
    )
    with (out_dir / "results.csv").open("w", encoding="utf-8", newline="") as handle:
        for item in records:
            if item.get("status") == "OK":
                result_value = item.get("rows", [])
            else:
                result_value = [{"status": item.get("status"), "message": item.get("error", "")}]
            fields = [
                query_number(str(item.get("query_id", ""))),
                parameter_variant(str(item.get("parameter_file", ""))),
                json.dumps(item.get("parameters", {}), ensure_ascii=False, sort_keys=True),
                json.dumps(result_value, ensure_ascii=False),
            ]
            handle.write("|".join(fields) + "\n")


def rewrite_flat_results(out_dir: Path) -> None:
    rebuild_index(out_dir)


def rebuild_index(out_dir: Path) -> None:
    rows = []
    for path in sorted((out_dir / "results").glob("*/*.jsonl")):
        with path.open("r", encoding="utf-8") as handle:
            for line in handle:
                if not line.strip():
                    continue
                item = json.loads(line)
                rows.append(
                    {
                        "query_id": item.get("query_id", ""),
                        "query_file": item.get("query_file", ""),
                        "parameter_file": item.get("parameter_file", ""),
                        "parameter_index": item.get("parameter_index", ""),
                        "status": item.get("status", ""),
                        "row_count": item.get("row_count", ""),
                        "result_hash": item.get("result_hash", ""),
                        "seconds": item.get("seconds", ""),
                        "result_path": str(path.relative_to(out_dir)),
                    }
                )
    rows.sort(key=lambda row: (natural_key(str(row["query_id"])), str(row["parameter_file"]), int(row["parameter_index"] or 0)))
    with (out_dir / "index.csv").open("w", encoding="utf-8", newline="") as handle:
        fieldnames = ["query_id", "query_file", "parameter_file", "parameter_index", "status", "row_count", "result_hash", "seconds", "result_path"]
        writer = csv.DictWriter(handle, fieldnames=fieldnames)
        writer.writeheader()
        writer.writerows(rows)
    write_flat_results(out_dir)


def cleanup_root_post(session: object) -> dict[str, Any]:
    before = session.run("MATCH ()-[r:ROOT_POST]->() RETURN count(r) AS count").single()["count"]
    started = time.monotonic()
    if before:
        session.run(
            """
            CALL {
              MATCH ()-[r:ROOT_POST]->()
              DELETE r
            } IN TRANSACTIONS OF 10000 ROWS
            """
        ).consume()
    after = session.run("MATCH ()-[r:ROOT_POST]->() RETURN count(r) AS count").single()["count"]
    return {
        "checked_at": dt.datetime.now(dt.timezone.utc).isoformat(),
        "relationship_type": "ROOT_POST",
        "before": before,
        "after": after,
        "deleted": before - after,
        "seconds": round(time.monotonic() - started, 6),
    }


def natural_key(text: str) -> tuple[str, int]:
    match = re.fullmatch(r"([a-zA-Z]+)(\d+)", text)
    if match:
        return match.group(1), int(match.group(2))
    return text, -1


def export_answers(session: object, workload: object, plugin_dir: Path, specs: list[QuerySpec], args: argparse.Namespace) -> int:
    out_dir = args.out_dir
    param_dir = args.param_dir
    results_root = out_dir / "results"
    results_root.mkdir(parents=True, exist_ok=True)
    setup_log = out_dir / "setup.jsonl"
    failures = 0

    for spec in specs:
        query_path = QUERY_ROOT / spec.query_file
        query_out_dir = results_root / spec.query_id
        query_out_dir.mkdir(parents=True, exist_ok=True)

        for setup in spec.setup_files:
            setup_path = QUERY_ROOT / setup
            setup_result = run_setup(session, setup_path)
            with setup_log.open("a", encoding="utf-8") as handle:
                handle.write(json.dumps({"query_id": spec.query_id, **setup_result}, ensure_ascii=False, sort_keys=True) + "\n")
            print(f"setup {setup} {setup_result['status']} {setup_result.get('seconds', '')}", flush=True)
            if setup_result["status"] != "OK":
                failures += 1
                break
        else:
            for parameter_file in spec.parameter_files:
                if args.parameter_files is not None and parameter_file not in args.parameter_files:
                    continue
                param_path = param_dir / parameter_file
                total_rows = data_row_count(param_path)
                first_row = args.param_row
                last_row = total_rows if args.param_count is None else min(total_rows, first_row + args.param_count - 1)
                result_path = query_out_dir / f"{Path(parameter_file).stem}.jsonl"
                completed = read_completed_keys(result_path) if args.resume else set()
                print(f"{spec.query_id} {parameter_file}: rows {first_row}-{last_row} of {total_rows}", flush=True)
                with result_path.open("a", encoding="utf-8") as handle:
                    for parameter_index in range(first_row, last_row + 1):
                        key = (parameter_file, parameter_index)
                        if key in completed:
                            continue
                        result = rw.run_query_persistent(
                            session,
                            workload,
                            query_path,
                            "execute",
                            False,
                            plugin_dir,
                            args.fetch_rows,
                            param_path,
                            None,
                            None,
                            1,
                            parameter_index,
                            args.query_timeout_seconds,
                        )
                        rows = result.get("rows", []) if result.get("status") == "OK" else []
                        record = {
                            "query_id": spec.query_id,
                            "query_file": spec.query_file,
                            "parameter_file": parameter_file,
                            "parameter_index": parameter_index,
                            "parameters": result.get("display_params", {}),
                            "columns": list(rows[0].keys()) if rows else [],
                            "rows": rows,
                            "row_count": len(rows),
                            "status": result.get("status"),
                            "seconds": result.get("seconds"),
                            "result_hash": result_hash(rows) if result.get("status") == "OK" else "",
                            "error": result.get("stderr") or result.get("reason") or "",
                        }
                        if record["status"] != "OK":
                            failures += 1
                        handle.write(json.dumps(record, ensure_ascii=False, sort_keys=True) + "\n")
                        handle.flush()
                        print(
                            f"  {spec.query_id} {parameter_file} row={parameter_index} "
                            f"{record['status']} rows={record['row_count']} seconds={record['seconds']}",
                            flush=True,
                        )
    rebuild_index(out_dir)
    return failures


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--out-dir", type=Path, default=DEFAULT_OUT_DIR)
    parser.add_argument("--param-dir", type=Path, default=DEFAULT_PARAM_DIR)
    parser.add_argument("--db-dir", type=Path, default=rw.WORKLOADS["bi-sf1"].db_dir)
    parser.add_argument("--neo4j-home", type=Path, default=rw.DEFAULT_NEO4J_HOME)
    parser.add_argument("--java-home", type=Path, default=rw.DEFAULT_JAVA_HOME)
    parser.add_argument("--work-dir", type=Path, default=DEFAULT_WORK_DIR)
    parser.add_argument("--queries", default=None, help="comma-separated query ids, for example bi1,bi2")
    parser.add_argument("--parameter-files", type=parse_parameter_file_filter, default=None, help="comma-separated parameter file names to include, for example bi-19b.csv")
    parser.add_argument("--param-row", type=int, default=1)
    parser.add_argument("--param-count", type=int, default=None)
    parser.add_argument("--fetch-rows", type=int, default=0, help="0 means fetch all rows")
    parser.add_argument("--query-timeout-seconds", type=int, default=None, help="optional per-query timeout for smoke/export runs")
    parser.add_argument("--validate-only", action="store_true")
    parser.add_argument("--skip-validation", action="store_true")
    parser.add_argument("--cleanup-root-post", action="store_true", help="delete leftover ROOT_POST materialization relationships before validation/export")
    parser.add_argument("--overwrite-query-results", action="store_true", help="delete selected query result JSONL files before export")
    parser.add_argument("--no-resume", dest="resume", action="store_false")
    parser.set_defaults(resume=True)
    args = parser.parse_args()

    if args.param_row < 1:
        raise SystemExit("--param-row must be >= 1")
    if args.param_count is not None and args.param_count < 1:
        raise SystemExit("--param-count must be >= 1")
    if not args.param_dir.exists():
        raise SystemExit(f"parameter directory does not exist: {args.param_dir}")
    if not args.db_dir.exists():
        raise SystemExit(f"database directory does not exist: {args.db_dir}")

    specs = select_specs(parse_query_filter(args.queries))
    args.out_dir.mkdir(parents=True, exist_ok=True)
    args.work_dir.mkdir(parents=True, exist_ok=True)
    write_manifest(args.out_dir, specs, args.param_dir, args)
    write_readme(args.out_dir)
    if args.overwrite_query_results:
        clear_selected_outputs(args.out_dir, specs)

    workload = rw.WORKLOADS["bi-sf1"]
    workload = replace(workload, db_dir=args.db_dir, query_dir=QUERY_ROOT)
    plugin_dir = rw.prepare_plugins(workload, args.work_dir, args.neo4j_home, [])

    process = None
    driver = None
    session = None
    try:
        print(f"starting Neo4j on bolt {workload.bolt_port}", flush=True)
        process, _conf_dir = rw.start_neo4j(workload, args.work_dir, args.neo4j_home, args.java_home, plugin_dir)
        from neo4j import GraphDatabase

        driver = GraphDatabase.driver(f"bolt://127.0.0.1:{workload.bolt_port}", auth=None)
        session = driver.session(database="neo4j")

        if args.cleanup_root_post:
            cleanup = cleanup_root_post(session)
            (args.out_dir / "cleanup-root-post.json").write_text(json.dumps(cleanup, ensure_ascii=False, indent=2, sort_keys=True) + "\n", encoding="utf-8")
            print(f"cleanup ROOT_POST deleted={cleanup['deleted']} before={cleanup['before']} after={cleanup['after']}", flush=True)
        if not args.skip_validation:
            validation = run_validation(session)
            (args.out_dir / "validation.json").write_text(json.dumps(validation, ensure_ascii=False, indent=2, sort_keys=True) + "\n", encoding="utf-8")
            print(f"validation {validation['status']} totals={validation['totals']}", flush=True)
            if validation["status"] != "OK":
                return 1
        if args.validate_only:
            return 0
        failures = export_answers(session, workload, plugin_dir, specs, args)
        return 1 if failures else 0
    finally:
        if session is not None:
            session.close()
        if driver is not None:
            driver.close()
        if process is not None:
            rw.stop_process(process)


if __name__ == "__main__":
    raise SystemExit(main())
