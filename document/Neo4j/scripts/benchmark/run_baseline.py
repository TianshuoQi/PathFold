#!/usr/bin/env python3
"""Run Neo4j baseline queries using experiment-benchmark.csv parameters.

This is the baseline entrypoint intended for reproducible benchmark runs.  It
starts one local Neo4j server for the selected workload, runs selected baseline
Cypher files through the Python Bolt driver, records per-execution details, and
writes per-query performance statistics plus run metadata.
"""

from __future__ import annotations

import argparse
import csv
import datetime as dt
import importlib.util
import json
import math
import os
import platform
import re
import shlex
import shutil
import statistics
import subprocess
import sys
import time
from dataclasses import replace
from pathlib import Path
from typing import Any


THIS_DIR = Path(__file__).resolve().parent
NEO4J_ROOT = THIS_DIR.parents[1]
REPO_ROOT = NEO4J_ROOT.parent
QUERY_ROOT = NEO4J_ROOT / "queries"
RUN_WORKLOAD = THIS_DIR / "run_workload.py"
RUN_TIMESTAMP_FORMAT = "%Y%m%d-%H%M%S-%f"
DEFAULT_QUERY_SET = "baseline"
DATASET_DIRS = {
    "bi-sf1": "ldbc-bi",
    "lsqb-sf1": "lsqb",
    "finbench-sf1": "finbench",
    "hetionet": "hetionet",
}
DEFAULT_EXPERIMENT_PARAMS = {
    "bi-sf1": REPO_ROOT / "parameters" / "bi-sf1" / "experiment-benchmark.csv",
    "finbench-sf1": REPO_ROOT / "parameters" / "finbench-sf1" / "experiment-benchmark.csv",
}
OUTPUT_WORKLOAD_DIRS = {
    "bi-sf1": "bi",
    "lsqb-sf1": "lsqb",
    "finbench-sf1": "finbench",
    "hetionet": "hetionet",
}
BI_REQUIRED_SCHEMA = {
    ("NODE", "City", "id"),
    ("NODE", "Comment", "id"),
    ("NODE", "Country", "id"),
    ("NODE", "Forum", "id"),
    ("NODE", "Message", "id"),
    ("NODE", "Organisation", "id"),
    ("NODE", "Person", "id"),
    ("NODE", "Post", "id"),
    ("NODE", "Tag", "id"),
    ("NODE", "Country", "name"),
    ("NODE", "Person", "firstName"),
    ("NODE", "Tag", "name"),
    ("NODE", "TagClass", "name"),
    ("NODE", "Message", "creationDate"),
    ("NODE", "Post", "creationDate"),
    ("NODE", "Forum", "creationDate"),
    ("RELATIONSHIP", "KNOWS", "creationDate"),
}
FINBENCH_REQUIRED_SCHEMA = {
    ("NODE", label, "id")
    for label in ("Account", "Company", "Loan", "Medium", "Person")
}


def load_run_workload_module():
    spec = importlib.util.spec_from_file_location("neo4j_run_workload_shared", RUN_WORKLOAD)
    if spec is None or spec.loader is None:
        raise RuntimeError(f"cannot load {RUN_WORKLOAD}")
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


rw = load_run_workload_module()


def now_iso() -> str:
    return dt.datetime.now(dt.timezone.utc).astimezone().isoformat(timespec="seconds")


class RunLogger:
    def __init__(self, path: Path):
        self.path = path
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.handle = self.path.open("w", encoding="utf-8")

    def log(self, message: str) -> None:
        line = f"[{now_iso()}] {message}"
        print(line, flush=True)
        self.handle.write(line + "\n")
        self.handle.flush()

    def close(self) -> None:
        self.handle.close()


def workload_for_query_set(workload_name: str, query_set: str):
    base = rw.WORKLOADS[workload_name]
    dataset_dir = DATASET_DIRS[workload_name]
    return replace(base, query_dir=QUERY_ROOT / query_set / dataset_dir)


def prepare_baseline_plugins(workload, work_dir: Path, neo4j_home: Path, extra_plugin_dirs: list[Path]) -> Path:
    plugin_dir = work_dir / workload.name / "plugins"
    plugin_dir.mkdir(parents=True, exist_ok=True)
    for existing in plugin_dir.glob("*.jar"):
        existing.unlink()

    # Use plugins bundled with the selected Neo4j distribution.  Do not
    # implicitly copy jars from older imported-data directories; GDS/APOC jars
    # are version-sensitive and can prevent Neo4j from starting.
    source_dirs = [neo4j_home / "plugins", neo4j_home / "labs", *extra_plugin_dirs]
    copied: set[str] = set()
    for source_dir in source_dirs:
        if not source_dir.exists():
            continue
        for jar in sorted(source_dir.glob("*.jar")):
            target = plugin_dir / jar.name
            if target.name in copied:
                continue
            shutil.copy2(jar, target)
            copied.add(target.name)
    return plugin_dir


def natural_path_key(path: Path) -> list[object]:
    text = path.name if path.is_file() else str(path)
    return [int(part) if part.isdigit() else part for part in re.split(r"(\d+)", text)]


def resolve_queries(workload, args: argparse.Namespace) -> tuple[list[Path], int]:
    if args.query and args.queries:
        raise ValueError("use either --query or --queries, not both")
    if args.queries:
        names = [item.strip() for item in args.queries.split(",") if item.strip()]
        if not names:
            raise ValueError("--queries did not contain any query name")
        return [rw.resolve_one_query(workload, name) for name in names], 1
    if args.query:
        return [rw.resolve_one_query(workload, args.query)], 1
    if args.start_at < 1:
        raise ValueError("--start-at must be >= 1")
    queries = sorted(rw.queries_for(workload, args.include_setup, False), key=natural_path_key)[args.start_at - 1 :]
    if args.limit:
        queries = queries[: args.limit]
    return queries, args.start_at


def query_number(workload_name: str, rel: str) -> int | None:
    if workload_name == "bi-sf1":
        match = re.fullmatch(r"bi-(\d+)\.cypher", Path(rel).name)
    elif workload_name == "ic-sf1":
        match = re.fullmatch(r"interactive-complex-(\d+)\.cypher", Path(rel).name)
    elif workload_name == "finbench-sf1":
        match = re.fullmatch(r"(?:tcr|tsr|tw)-(\d+)\.cypher", Path(rel).name)
    else:
        match = None
    return int(match.group(1)) if match else None


def experiment_query_matches(workload_name: str, rel: str, row_query: str) -> bool:
    number = query_number(workload_name, rel)
    if workload_name == "finbench-sf1" and Path(rel).name == "tcr-13.cypher":
        number = 12
    if number is None:
        return False
    if workload_name == "bi-sf1":
        return re.fullmatch(rf"bi-{number}(?:[A-Za-z])?", row_query) is not None
    if workload_name == "ic-sf1":
        return row_query == f"interactive_{number}"
    if workload_name == "finbench-sf1":
        query_name = Path(rel).name
        if query_name.startswith("tcr-"):
            return row_query == f"complex_{number}"
        if query_name.startswith("tsr-"):
            return row_query == f"simple_{number}"
        return False
    return False


def load_experiment_rows(path: Path) -> list[dict[str, Any]]:
    with path.open("r", encoding="utf-8-sig", newline="") as handle:
        reader = csv.DictReader(handle, delimiter="|")
        required = {"query", "sample_index", "parameters"}
        missing = required - set(reader.fieldnames or [])
        if missing:
            raise ValueError(f"{path} missing required column(s): {', '.join(sorted(missing))}")
        rows = []
        for row_index, row in enumerate(reader, start=2):
            try:
                params = json.loads(row["parameters"])
            except json.JSONDecodeError as exc:
                raise ValueError(f"invalid parameters JSON at {path}:{row_index}: {exc}") from exc
            rows.append(
                {
                    "query": row["query"],
                    "source_file": row.get("source_file", ""),
                    "source_line": int(row["source_line"]) if row.get("source_line") else None,
                    "sample_index": int(row["sample_index"]),
                    "parameters": params,
                    "experiment_row": row_index,
                }
            )
    return rows


def experiment_rows_for_query(workload_name: str, rel: str, rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return [row for row in rows if experiment_query_matches(workload_name, rel, str(row["query"]))]


def parse_experiment_params(workload, rel: str, row: dict[str, Any]) -> tuple[dict[str, object], dict[str, object]]:
    raw_params = row["parameters"]
    number = rw.finbench_parameter_number(workload, rel)
    if workload.name == "bi-sf1":
        header = list(raw_params.keys())
        values = [str(raw_params[key]) for key in header]
        _cypher_params, display = rw.parse_typed_pipe_row(header, values)
    elif workload.name == "ic-sf1":
        header = list(raw_params.keys())
        values = [str(raw_params[key]) for key in header]
        _cypher_params, display = rw.parse_ic_row(header, values)
    elif workload.name == "finbench-sf1":
        if number is None:
            raise ValueError(f"cannot infer FinBench query number from {rel}")
        items = sorted(raw_params.items(), key=lambda item: int(item[0].removeprefix("param_")))
        values = [str(value) for _key, value in items]
        _cypher_params, display = rw.parse_finbench_row(number, values)
    else:
        display = {}
    display = {
        "_param_query": row["query"],
        "_source_file": row["source_file"],
        "_source_line": row["source_line"],
        "_sample_index": row["sample_index"],
        "_experiment_row": row["experiment_row"],
        **display,
    }
    return rw.driver_params_for(rw.strip_shell_directives((workload.query_dir / rel).read_text(encoding="utf-8")), display), display


def fallback_param_rows(workload_name: str, rel: str) -> list[dict[str, Any]]:
    if workload_name in DEFAULT_EXPERIMENT_PARAMS:
        return []
    return [
        {
            "query": "__no_params__",
            "source_file": "",
            "source_line": "",
            "sample_index": 1,
            "parameters": {},
            "experiment_row": "",
        }
    ]


def select_param_rows(rows: list[dict[str, Any]], param_row: int, param_count: int | None) -> list[dict[str, Any]]:
    start = param_row - 1
    if start >= len(rows):
        return []
    selected = rows[start:]
    if param_count is not None:
        selected = selected[:param_count]
    return selected


def percentile(values: list[float], pct: float) -> float:
    if not values:
        return math.nan
    ordered = sorted(values)
    if len(ordered) == 1:
        return ordered[0]
    rank = (len(ordered) - 1) * pct
    low = math.floor(rank)
    high = math.ceil(rank)
    if low == high:
        return ordered[low]
    weight = rank - low
    return ordered[low] * (1 - weight) + ordered[high] * weight


def rounded(value: float | int | None) -> float | str:
    if value is None:
        return ""
    if isinstance(value, float) and math.isnan(value):
        return ""
    return round(float(value), 6)


def summarize(details: list[dict[str, Any]], run_id: str, workload_name: str) -> list[dict[str, Any]]:
    groups: dict[tuple[str, str], list[dict[str, Any]]] = {}
    for row in details:
        if row["phase"] != "performance":
            continue
        summary_query = str(row["query"])
        if workload_name == "bi-sf1" and row.get("param_query"):
            summary_query = str(row["param_query"]).replace("-", "")
        groups.setdefault((summary_query, row["query_file"]), []).append(row)

    summary_rows: list[dict[str, Any]] = []
    for (query, query_file), rows in sorted(groups.items()):
        ok_rows = [row for row in rows if row["status"] == "OK" and isinstance(row.get("time_seconds"), int | float)]
        fail_count = len(rows) - len(ok_rows)
        times = [float(row["time_seconds"]) for row in ok_rows]
        sources = sorted({str(row.get("source_file", "")) for row in rows if row.get("source_file")})
        iterations = sorted({int(row["iteration"]) for row in rows if row.get("iteration")})
        if times and fail_count == 0:
            avg = statistics.mean(times)
            stdev = statistics.stdev(times) if len(times) > 1 else 0.0
            median = statistics.median(times)
            p95 = percentile(times, 0.95)
            min_time = min(times)
            max_time = max(times)
            total = sum(times)
        else:
            avg = stdev = median = p95 = min_time = max_time = total = math.nan
        summary_rows.append(
            {
                "run_id": run_id,
                "workload": workload_name,
                "query": query,
                "query_file": query_file,
                "param_rows": len({(row.get("source_file"), row.get("source_line"), row.get("sample_index")) for row in rows}),
                "performance_iterations": len(iterations),
                "ok_count": len(ok_rows),
                "fail_count": fail_count,
                "min_time_seconds": rounded(min_time),
                "max_time_seconds": rounded(max_time),
                "avg_time_seconds": rounded(avg),
                "median_time_seconds": rounded(median),
                "p95_time_seconds": rounded(p95),
                "stdev_time_seconds": rounded(stdev),
                "total_time_seconds": rounded(total),
                "param_sources": ",".join(sources),
            }
        )
    return summary_rows


def write_details(path: Path, rows: list[dict[str, Any]]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fieldnames = [
        "run_id",
        "workload",
        "query",
        "query_file",
        "phase",
        "iteration",
        "param_index",
        "param_query",
        "source_file",
        "source_line",
        "sample_index",
        "status",
        "time_seconds",
        "neo4j_result_available_after_ms",
        "neo4j_result_consumed_after_ms",
        "parameters",
        "result_preview",
        "error",
    ]
    with path.open("w", encoding="utf-8", newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=fieldnames, delimiter="|")
        writer.writeheader()
        writer.writerows(rows)


def write_summary(path: Path, rows: list[dict[str, Any]]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fieldnames = [
        "run_id",
        "workload",
        "query",
        "query_file",
        "param_rows",
        "performance_iterations",
        "ok_count",
        "fail_count",
        "min_time_seconds",
        "max_time_seconds",
        "avg_time_seconds",
        "median_time_seconds",
        "p95_time_seconds",
        "stdev_time_seconds",
        "total_time_seconds",
        "param_sources",
    ]
    with path.open("w", encoding="utf-8", newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=fieldnames, delimiter="|")
        writer.writeheader()
        writer.writerows(rows)


def git_value(args: list[str]) -> str:
    try:
        proc = subprocess.run(["git", "-C", str(REPO_ROOT), *args], text=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=10)
    except Exception as exc:
        return f"ERROR: {type(exc).__name__}: {exc}"
    if proc.returncode != 0:
        return proc.stderr.strip()
    return proc.stdout.strip()


def neo4j_version(neo4j_home: Path, java_home: Path) -> str:
    try:
        proc = subprocess.run(
            [str(neo4j_home / "bin" / "neo4j"), "--version"],
            env={**os.environ, "JAVA_HOME": str(java_home)},
            text=True,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            timeout=20,
        )
    except Exception as exc:
        return f"ERROR: {type(exc).__name__}: {exc}"
    return (proc.stdout or proc.stderr).strip()


def write_metadata(path: Path, data: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, ensure_ascii=False, indent=2, sort_keys=True) + "\n", encoding="utf-8")


def run_one(
    session: object,
    workload,
    query_path: Path,
    mode: str,
    plugin_dir: Path,
    fetch_rows: int,
    display_params: dict[str, object],
    driver_params: dict[str, object],
    query_timeout_seconds: int,
) -> dict[str, Any]:
    query = rw.strip_shell_directives(query_path.read_text(encoding="utf-8"))
    rel = rw.rel_path(workload, query_path)
    if not query:
        return {"status": "SKIP", "error": "empty query", "time_seconds": "", "rows": []}
    missing = sorted(rw.required_plugins(query) - rw.active_plugins(plugin_dir))
    if missing:
        return {"status": "SKIP", "error": f"requires unavailable Neo4j plugin(s): {', '.join(missing)}", "time_seconds": "", "rows": []}
    try:
        runnable, run_mode = rw.runnable_query(workload, query, mode, rel, False)
    except Exception as exc:
        return {"status": "SKIP", "error": str(exc), "time_seconds": "", "rows": []}
    started = time.monotonic()
    try:
        rows, available_after, consumed_after = execute_and_collect(
            session,
            runnable,
            driver_params,
            fetch_rows,
            query_timeout_seconds,
        )
        elapsed = round(time.monotonic() - started, 6)
        return {
            "status": "OK",
            "mode": run_mode,
            "time_seconds": elapsed,
            "rows": rows,
            "error": "",
            "neo4j_result_available_after_ms": available_after,
            "neo4j_result_consumed_after_ms": consumed_after,
        }
    except rw.QueryWallClockTimeout as exc:
        elapsed = round(time.monotonic() - started, 6)
        return {
            "status": "TIMEOUT",
            "mode": run_mode,
            "time_seconds": elapsed,
            "rows": [],
            "error": str(exc),
            "reset_session": True,
        }
    except Exception as exc:
        elapsed = round(time.monotonic() - started, 6)
        return {
            "status": "FAIL",
            "mode": run_mode,
            "time_seconds": elapsed,
            "rows": [],
            "error": f"{type(exc).__name__}: {exc}",
        }


def execute_and_collect(
    session: object,
    query: str,
    params: dict[str, object],
    fetch_rows: int,
    query_timeout_seconds: int,
) -> tuple[list[dict[str, object]], int, int]:
    from neo4j import Query

    with rw.wall_clock_timeout(query_timeout_seconds):
        result = session.run(Query(query, timeout=query_timeout_seconds), params)
        rows = []
        for record in result:
            if fetch_rows == 0 or len(rows) < fetch_rows:
                rows.append(rw.json_safe(record.data()))
        summary = result.consume()
    return rows, summary.result_available_after, summary.result_consumed_after


def execute_and_consume(
    session: object, query: str, query_timeout_seconds: int
) -> tuple[int, int]:
    from neo4j import Query

    with rw.wall_clock_timeout(query_timeout_seconds):
        summary = session.run(Query(query, timeout=query_timeout_seconds)).consume()
    return summary.result_available_after, summary.result_consumed_after


def run_setup_query(
    session: object,
    workload,
    query_path: Path,
    plugin_dir: Path,
    query_timeout_seconds: int,
) -> dict[str, Any]:
    query = rw.strip_shell_directives(query_path.read_text(encoding="utf-8"))
    if not query:
        return {"status": "SKIP", "time_seconds": "", "error": "empty query"}
    missing = sorted(rw.required_plugins(query) - rw.active_plugins(plugin_dir))
    if missing:
        return {"status": "SKIP", "time_seconds": "", "error": f"requires unavailable Neo4j plugin(s): {', '.join(missing)}"}
    started = time.monotonic()
    try:
        available_after, consumed_after = execute_and_consume(
            session, query, query_timeout_seconds
        )
        elapsed = round(time.monotonic() - started, 6)
        return {
            "status": "OK",
            "time_seconds": elapsed,
            "error": "",
            "neo4j_result_available_after_ms": available_after,
            "neo4j_result_consumed_after_ms": consumed_after,
        }
    except rw.QueryWallClockTimeout as exc:
        elapsed = round(time.monotonic() - started, 6)
        return {
            "status": "TIMEOUT",
            "time_seconds": elapsed,
            "error": str(exc),
            "reset_session": True,
        }
    except Exception as exc:
        elapsed = round(time.monotonic() - started, 6)
        return {"status": "FAIL", "time_seconds": elapsed, "error": f"{type(exc).__name__}: {exc}"}


def inspect_schema(
    session: object, required: set[tuple[str, str, str]]
) -> dict[str, Any]:
    records = [
        record.data()
        for record in session.run(
            "SHOW INDEXES YIELD name, state, type, entityType, "
            "labelsOrTypes, properties "
            "RETURN name, state, type, entityType, labelsOrTypes, properties "
            "ORDER BY name"
        )
    ]
    online = {
        (
            str(record["entityType"]),
            str(record["labelsOrTypes"][0]),
            str(record["properties"][0]),
        )
        for record in records
        if record["state"] == "ONLINE"
        and record["labelsOrTypes"]
        and record["properties"]
        and len(record["labelsOrTypes"]) == 1
        and len(record["properties"]) == 1
    }
    missing = sorted(required - online)
    return {"indexes": records, "missing": missing}


def print_summary(rows: list[dict[str, Any]]) -> None:
    if not rows:
        print("summary: no performance rows")
        return
    print("summary:")
    for row in rows:
        print(
            f"  {row['query']}: avg={row['avg_time_seconds']}s "
            f"min={row['min_time_seconds']}s max={row['max_time_seconds']}s "
            f"p95={row['p95_time_seconds']}s ok={row['ok_count']} fail={row['fail_count']}"
        )


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--workload", choices=sorted(DATASET_DIRS), required=True)
    parser.add_argument("--mode", choices=["explain", "execute"], default="execute")
    parser.add_argument("--query", default=None, help="run one query, e.g. bi-2 or bi-2.cypher")
    parser.add_argument("--queries", default=None, help="comma-separated query list")
    parser.add_argument("--limit", type=int, default=0)
    parser.add_argument("--start-at", type=int, default=1)
    parser.add_argument("--include-setup", action="store_true")
    parser.add_argument("--experiment-params", type=Path, default=None, help="override experiment-benchmark.csv path")
    parser.add_argument("--params-dir", type=Path, default=None, help="read per-query parameter files from this directory")
    parser.add_argument("--param-row", type=int, default=1, help="1-based first selected parameter row after filtering by query")
    parser.add_argument("--param-count", type=int, default=None, help="number of selected parameter rows to run; defaults to all matching rows")
    parser.add_argument("--warmup-count", type=int, default=0)
    parser.add_argument(
        "--warmup-param-count",
        type=int,
        default=1,
        help="number of selected parameter rows used in each warmup iteration",
    )
    parser.add_argument("--performance-count", type=int, default=1)
    parser.add_argument("--query-timeout-seconds", type=int, default=1800)
    parser.add_argument(
        "--stop-query-on-timeout",
        action="store_true",
        help="stop the current query after its first timeout instead of trying later parameters",
    )
    parser.add_argument("--fetch-rows", type=int, default=0, help="result rows stored per execution; 0 stores all rows")
    parser.add_argument("--work-dir", type=Path, default=rw.DEFAULT_RESULTS_ROOT)
    parser.add_argument("--db-dir", type=Path, default=None)
    parser.add_argument("--neo4j-home", type=Path, default=rw.DEFAULT_NEO4J_HOME)
    parser.add_argument("--java-home", type=Path, default=rw.DEFAULT_JAVA_HOME)
    parser.add_argument("--plugin-dir", type=Path, action="append", default=[])
    parser.add_argument("--heap-size", default=None, help="override the workload Neo4j heap size")
    parser.add_argument("--pagecache-size", default=None, help="override the workload Neo4j page cache size")
    parser.add_argument("--transaction-memory", default=None, help="override the workload transaction memory limit")
    parser.add_argument(
        "--skip-schema-check",
        action="store_true",
        help="allow BI/FinBench execution without the required schema (diagnostics only)",
    )
    parser.add_argument("--dry-run", action="store_true", help="validate query/parameter selection without starting Neo4j")
    parser.set_defaults(query_set=DEFAULT_QUERY_SET)
    args = parser.parse_args()

    try:
        if args.param_row < 1:
            raise ValueError("--param-row must be >= 1")
        if args.param_count is not None and args.param_count < 1:
            raise ValueError("--param-count must be >= 1")
        if args.warmup_count < 0:
            raise ValueError("--warmup-count must be >= 0")
        if args.warmup_param_count < 1:
            raise ValueError("--warmup-param-count must be >= 1")
        if args.performance_count < 1:
            raise ValueError("--performance-count must be >= 1")
        if args.query_timeout_seconds < 1:
            raise ValueError("--query-timeout-seconds must be >= 1")
        if args.fetch_rows < 0:
            raise ValueError("--fetch-rows must be >= 0")
        workload = workload_for_query_set(args.workload, args.query_set)
        workload = replace(
            workload,
            heap=args.heap_size or workload.heap,
            pagecache=args.pagecache_size or workload.pagecache,
            tx_memory=args.transaction_memory or workload.tx_memory,
        )
        if args.db_dir is not None:
            workload = replace(workload, db_dir=args.db_dir)
        if not workload.db_dir.exists():
            raise ValueError(f"database directory does not exist: {workload.db_dir}")
        if not workload.query_dir.exists():
            raise ValueError(f"query directory does not exist: {workload.query_dir}")
        for plugin_dir in args.plugin_dir:
            if not plugin_dir.exists():
                raise ValueError(f"--plugin-dir does not exist: {plugin_dir}")
        if args.experiment_params is not None and args.params_dir is not None:
            raise ValueError("use either --experiment-params or --params-dir, not both")
        if args.params_dir is not None and not args.params_dir.is_dir():
            raise ValueError(f"--params-dir does not exist: {args.params_dir}")
        experiment_path = args.experiment_params
        if experiment_path is None and args.params_dir is None:
            experiment_path = DEFAULT_EXPERIMENT_PARAMS.get(args.workload)
        experiment_rows = []
        if experiment_path is not None:
            if not experiment_path.exists():
                raise ValueError(f"experiment parameter file does not exist: {experiment_path}")
            experiment_rows = load_experiment_rows(experiment_path)
        queries, start_index = resolve_queries(workload, args)
    except Exception as exc:
        print(str(exc), file=sys.stderr)
        return 2

    run_timestamp = dt.datetime.now().strftime(RUN_TIMESTAMP_FORMAT)
    run_date = dt.datetime.now().strftime("%Y-%m-%d")
    run_id = f"{args.query_set}-{args.workload}-{run_timestamp}"
    output_workload_dir = OUTPUT_WORKLOAD_DIRS.get(args.workload, args.workload)
    output_query_set = "optimization" if args.query_set == "optimized" else args.query_set
    out_dir = args.work_dir / output_query_set / output_workload_dir / run_date / run_id
    details_path = out_dir / "details.csv"
    summary_path = out_dir / "summary.csv"
    metadata_path = out_dir / "metadata.json"
    log_path = out_dir / "run.log"
    logger = RunLogger(log_path)

    selected_by_query: dict[str, list[dict[str, Any]]] = {}
    try:
        for query_path in queries:
            rel = rw.rel_path(workload, query_path)
            if experiment_path is not None:
                rows = select_param_rows(
                    experiment_rows_for_query(args.workload, rel, experiment_rows),
                    args.param_row,
                    args.param_count,
                )
            elif args.params_dir is not None:
                query_text = rw.strip_shell_directives(query_path.read_text(encoding="utf-8"))
                default_params = rw.param_override(workload, rel, rw.param_map(workload.name))
                row_count = args.param_count or 1
                rows = []
                for row_number in range(args.param_row, args.param_row + row_count):
                    _cypher_params, display_params = rw.choose_params(
                        workload,
                        rel,
                        default_params,
                        None,
                        args.params_dir,
                        None,
                        1,
                        row_number,
                    )
                    rows.append(
                        {
                            "query": rw.csv_query_name(rel),
                            "source_file": str(args.params_dir),
                            "source_line": row_number,
                            "sample_index": row_number,
                            "display_params": display_params,
                            "driver_params": rw.driver_params_for(query_text, display_params),
                        }
                    )
            else:
                rows = select_param_rows(
                    fallback_param_rows(args.workload, rel),
                    args.param_row,
                    args.param_count,
                )
            if not rows:
                raise ValueError(
                    f"no parameters selected for {rel}; "
                    f"experiment_params={experiment_path} params_dir={args.params_dir}"
                )
            selected_by_query[rel] = rows
    except Exception as exc:
        logger.log(f"parameter selection failed: {type(exc).__name__}: {exc}")
        logger.close()
        return 2

    metadata = {
        "run_id": run_id,
        "timestamp": now_iso(),
        "command": shlex.join([sys.executable, *sys.argv]),
        "cwd": os.getcwd(),
        "script": str(Path(__file__).resolve()),
        "repo_root": str(REPO_ROOT),
        "git_commit": git_value(["rev-parse", "HEAD"]),
        "git_status_short": git_value(["status", "--short"]),
        "python": sys.version,
        "platform": platform.platform(),
        "workload": args.workload,
        "query_set": args.query_set,
        "output_workload_dir": output_workload_dir,
        "run_date": run_date,
        "mode": args.mode,
        "db_dir": str(workload.db_dir),
        "query_dir": str(workload.query_dir),
        "neo4j_home": str(args.neo4j_home),
        "neo4j_version": neo4j_version(args.neo4j_home, args.java_home),
        "memory": {
            "heap": workload.heap,
            "pagecache": workload.pagecache,
            "transaction": workload.tx_memory,
        },
        "java_home": str(args.java_home),
        "experiment_params": str(experiment_path) if experiment_path else None,
        "params_dir": str(args.params_dir) if args.params_dir else None,
        "warmup_count": args.warmup_count,
        "warmup_param_count": args.warmup_param_count,
        "performance_count": args.performance_count,
        "param_row": args.param_row,
        "param_count": args.param_count,
        "fetch_rows": args.fetch_rows,
        "skip_schema_check": args.skip_schema_check,
        "dry_run": args.dry_run,
        "run_status": "dry_run" if args.dry_run else "running",
        "outputs": {
            "details": str(details_path),
            "summary": str(summary_path),
            "metadata": str(metadata_path),
            "log": str(log_path),
        },
        "selected_queries": [
            {
                "index": idx,
                "query": rw.csv_query_name(rw.rel_path(workload, path)),
                "query_file": str(path),
                "relative_query_file": rw.rel_path(workload, path),
                "param_rows": len(selected_by_query[rw.rel_path(workload, path)]),
                "param_sources": sorted({row["source_file"] for row in selected_by_query[rw.rel_path(workload, path)] if row.get("source_file")}),
            }
            for idx, path in enumerate(queries, start_index)
        ],
    }
    write_metadata(metadata_path, metadata)

    logger.log(f"run_id= {run_id}")
    logger.log(f"command= {metadata['command']}")
    logger.log(f"workload= {args.workload} mode={args.mode} queries={len(queries)}")
    logger.log(f"db_dir={workload.db_dir}")
    logger.log(f"query_dir={workload.query_dir}")
    logger.log(f"experiment_params={experiment_path}")
    logger.log(f"outputs: details={details_path} summary={summary_path} metadata={metadata_path}")

    if args.dry_run:
        for item in metadata["selected_queries"]:
            logger.log(
                f"DRY-RUN query={item['query']} file={item['relative_query_file']} "
                f"params={item['param_rows']} sources={','.join(item['param_sources'])}"
            )
        logger.close()
        print(f"wrote {metadata_path}")
        print(f"wrote {log_path}")
        return 0

    details: list[dict[str, Any]] = []
    process = None
    driver = None
    session = None
    try:
        plugin_dir = prepare_baseline_plugins(workload, Path("/tmp/neo4j-baseline-runner"), args.neo4j_home, args.plugin_dir)
        active = sorted(rw.active_plugins(plugin_dir))
        plugin_jars = sorted(path.name for path in plugin_dir.glob("*.jar"))
        metadata["prepared_plugin_dir"] = str(plugin_dir)
        metadata["prepared_plugin_jars"] = plugin_jars
        metadata["active_plugins"] = active
        write_metadata(metadata_path, metadata)
        logger.log(f"plugins={plugin_dir} active={','.join(active) or 'none'} jars={','.join(plugin_jars) or 'none'}")
        logger.log(f"starting Neo4j on bolt://127.0.0.1:{workload.bolt_port}")
        process, conf_dir = rw.start_neo4j(workload, Path("/tmp/neo4j-baseline-runner"), args.neo4j_home, args.java_home, plugin_dir)
        logger.log(f"neo4j_conf={conf_dir}")

        from neo4j import GraphDatabase

        driver = GraphDatabase.driver(f"bolt://127.0.0.1:{workload.bolt_port}", auth=None)
        session = driver.session(database="neo4j")

        required_schema = {
            "bi-sf1": BI_REQUIRED_SCHEMA,
            "finbench-sf1": FINBENCH_REQUIRED_SCHEMA,
        }.get(args.workload)
        if required_schema is not None:
            schema = inspect_schema(session, required_schema)
            schema_name = "BI" if args.workload == "bi-sf1" else "FinBench"
            metadata[f"{schema_name.lower()}_schema"] = schema
            write_metadata(metadata_path, metadata)
            logger.log(
                f"{schema_name} schema indexes={len(schema['indexes'])} "
                f"missing_required={len(schema['missing'])}"
            )
            if schema["missing"] and not args.skip_schema_check:
                missing = ", ".join("/".join(item) for item in schema["missing"])
                raise RuntimeError(
                    f"{schema_name} database is missing required schema: {missing}. Run "
                    f"{NEO4J_ROOT / 'scripts/import/apply_schema.py'} "
                    f"--workload {args.workload} --db-dir {workload.db_dir}"
                )

        for idx, query_path in enumerate(queries, start_index):
            rel = rw.rel_path(workload, query_path)
            query_name = rw.csv_query_name(rel)
            param_rows = selected_by_query[rel]
            logger.log(f"[{idx}] query={query_name} file={rel} params={len(param_rows)}")
            query_timed_out = False
            for phase, iteration_count in (("warmup", args.warmup_count), ("performance", args.performance_count)):
                for iteration in range(1, iteration_count + 1):
                    iteration_times: list[float] = []
                    iteration_failed = False
                    phase_param_rows = (
                        param_rows[: args.warmup_param_count]
                        if phase == "warmup"
                        else param_rows
                    )
                    for param_index, param_row in enumerate(phase_param_rows, start=1):
                        if "driver_params" in param_row:
                            driver_params = param_row["driver_params"]
                            display_params = param_row["display_params"]
                        elif experiment_path is not None:
                            driver_params, display_params = parse_experiment_params(workload, rel, param_row)
                        else:
                            driver_params, display_params = {}, {}
                        result = run_one(
                            session,
                            workload,
                            query_path,
                            args.mode,
                            plugin_dir,
                            args.fetch_rows,
                            display_params,
                            driver_params,
                            args.query_timeout_seconds,
                        )
                        time_value = result.get("time_seconds", "")
                        if result["status"] == "OK" and isinstance(time_value, int | float):
                            iteration_times.append(float(time_value))
                        detail = {
                            "run_id": run_id,
                            "workload": args.workload,
                            "query": query_name,
                            "query_file": rel,
                            "phase": phase,
                            "iteration": iteration,
                            "param_index": param_index,
                            "param_query": param_row.get("query", ""),
                            "source_file": param_row.get("source_file", ""),
                            "source_line": param_row.get("source_line", ""),
                            "sample_index": param_row.get("sample_index", ""),
                            "status": result["status"],
                            "time_seconds": time_value,
                            "neo4j_result_available_after_ms": result.get("neo4j_result_available_after_ms", ""),
                            "neo4j_result_consumed_after_ms": result.get("neo4j_result_consumed_after_ms", ""),
                            "parameters": json.dumps(display_params, ensure_ascii=False, sort_keys=True),
                            "result_preview": json.dumps(result.get("rows", []), ensure_ascii=False),
                            "error": result.get("error", ""),
                        }
                        details.append(detail)
                        if detail["status"] != "OK":
                            iteration_failed = True
                        write_details(details_path, details)
                        write_summary(summary_path, summarize(details, run_id, args.workload))
                        logger.log(
                            f"{query_name} {phase}#{iteration} param={param_index}/{len(phase_param_rows)} "
                            f"source={detail['source_file']}:{detail['source_line']} "
                            f"status={detail['status']} time={detail['time_seconds']}"
                            + (
                                f" error={' '.join(str(detail['error']).splitlines())}"
                                if detail["error"]
                                else ""
                            )
                        )
                        if result.get("reset_session"):
                            logger.log("query timeout: rebuilding Neo4j Bolt driver/session")
                            rw.close_neo4j_resource(session)
                            rw.close_neo4j_resource(driver)
                            driver = GraphDatabase.driver(
                                f"bolt://127.0.0.1:{workload.bolt_port}", auth=None
                            )
                            session = driver.session(database="neo4j")
                        if result["status"] == "TIMEOUT" and args.stop_query_on_timeout:
                            logger.log(
                                f"{query_name}: stopping after first timeout by request"
                            )
                            query_timed_out = True
                            break
                    if phase == "performance" and iteration_times and not iteration_failed:
                        logger.log(f"{query_name} performance#{iteration} avg = {statistics.mean(iteration_times):.6f}s")
                    if query_timed_out:
                        break
                if query_timed_out:
                    break
    except KeyboardInterrupt:
        logger.log("INTERRUPTED KeyboardInterrupt")
        details.append(
            {
                "run_id": run_id,
                "workload": args.workload,
                "query": "__workload__",
                "query_file": "",
                "phase": "",
                "iteration": "",
                "param_index": "",
                "param_query": "",
                "source_file": "",
                "source_line": "",
                "sample_index": "",
                "status": "INTERRUPTED",
                "time_seconds": "",
                "neo4j_result_available_after_ms": "",
                "neo4j_result_consumed_after_ms": "",
                "parameters": "{}",
                "result_preview": "[]",
                "error": "KeyboardInterrupt",
            }
        )
        metadata["run_status"] = "interrupted"
        write_metadata(metadata_path, metadata)
    except Exception as exc:
        logger.log(f"ERROR {type(exc).__name__}: {exc}")
        details.append(
            {
                "run_id": run_id,
                "workload": args.workload,
                "query": "__workload__",
                "query_file": "",
                "phase": "",
                "iteration": "",
                "param_index": "",
                "param_query": "",
                "source_file": "",
                "source_line": "",
                "sample_index": "",
                "status": "ERROR",
                "time_seconds": "",
                "neo4j_result_available_after_ms": "",
                "neo4j_result_consumed_after_ms": "",
                "parameters": "{}",
                "result_preview": "[]",
                "error": f"{type(exc).__name__}: {exc}",
            }
        )
        metadata["run_status"] = "failed"
        write_metadata(metadata_path, metadata)
    finally:
        write_details(details_path, details)
        write_summary(summary_path, summarize(details, run_id, args.workload))
        if session is not None:
            session.close()
        if driver is not None:
            driver.close()
        if process is not None:
            rw.stop_process(process)
            logger.log("stopped Neo4j")

    summary_rows = summarize(details, run_id, args.workload)
    write_details(details_path, details)
    write_summary(summary_path, summary_rows)
    print_summary(summary_rows)
    failed = [row for row in details if row.get("status") not in {"OK", "SKIP"}]
    if metadata["run_status"] == "running":
        metadata["run_status"] = "failed" if failed else "completed"
    write_metadata(metadata_path, metadata)
    logger.log(f"wrote details={details_path}")
    logger.log(f"wrote summary={summary_path}")
    logger.log(f"wrote metadata={metadata_path}")
    logger.log(f"wrote log={log_path}")
    logger.close()

    print(f"wrote {details_path}")
    print(f"wrote {summary_path}")
    print(f"wrote {metadata_path}")
    print(f"wrote {log_path}")
    print(f"summary: ok={sum(1 for row in details if row.get('status') == 'OK')} failed_or_timeout={len(failed)}")
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
