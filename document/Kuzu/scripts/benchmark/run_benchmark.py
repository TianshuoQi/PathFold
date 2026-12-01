#!/usr/bin/env python3
"""Run Kuzu baseline or optimization workloads with fixed benchmark semantics.

Benchmark semantics:

* baseline: run queries from ``queries/baseline/<dataset>``.
* optimization: first run the corresponding materialization script from
  ``queries/index/<dataset>/<query>/index.cypher`` if it exists, then run the
  query from ``queries/optimized/<dataset>``.
* Warmup: each selected parameter row is executed once by default and is not
  included in the summary.
* Performance: each selected parameter row is executed once by default. If a
  caller explicitly requests more iterations, the runner first averages each
  iteration over the selected parameters and then averages those iteration
  means.

The script intentionally records index/materialization setup time separately and
does not add it into the measured query time.
"""

from __future__ import annotations

import argparse
import csv
import datetime as dt
import importlib.util
import json
import multiprocessing as mp
import os
import re
import sys
import time
from dataclasses import replace
from pathlib import Path
from typing import Any


THIS_DIR = Path(__file__).resolve().parent
KUZU_ROOT = THIS_DIR.parents[1]
REPO_ROOT = KUZU_ROOT.parent
QUERY_ROOT = KUZU_ROOT / "queries"
RUN_WORKLOAD = THIS_DIR / "run_workload.py"
RUN_TIMESTAMP_FORMAT = "%Y%m%d-%H%M%S"
DEFAULT_VAR_LENGTH_MAX_DEPTH = 100
QUERY_SET_DIRS = {
    "baseline": "baseline",
    "optimization": "optimized",
}
DATASET_DIRS = {
    "bi-sf1": "ldbc-bi",
    "lsqb-sf1": "lsqb",
    "finbench-sf1": "finbench",
    "hetionet": "hetionet",
}
PARAMETER_DEPENDENT_INDEX_QUERIES = {
    ("bi-sf1", "bi-13.cypher"),
}
OPTIMIZATION_WORKLOADS = {"bi-sf1", "lsqb-sf1", "finbench-sf1", "hetionet"}
def load_run_workload_module():
    spec = importlib.util.spec_from_file_location("kuzu_run_workload_shared", RUN_WORKLOAD)
    if spec is None or spec.loader is None:
        raise RuntimeError(f"cannot load {RUN_WORKLOAD}")
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


rw = load_run_workload_module()


def strip_semicolon_statements(text: str) -> list[str]:
    stripped = rw.strip_query(text)
    if not stripped:
        return []
    statements: list[str] = []
    current: list[str] = []
    in_single = False
    in_double = False
    escape = False
    for char in stripped:
        current.append(char)
        if escape:
            escape = False
            continue
        if char == "\\":
            escape = True
            continue
        if char == "'" and not in_double:
            in_single = not in_single
        elif char == '"' and not in_single:
            in_double = not in_double
        elif char == ";" and not in_single and not in_double:
            statement = "".join(current).strip()
            statement = statement[:-1].strip()
            if statement:
                statements.append(statement)
            current = []
    tail = "".join(current).strip()
    if tail:
        statements.append(tail)
    return statements


def dataset_dir_for(workload_name: str) -> str:
    try:
        return DATASET_DIRS[workload_name]
    except KeyError as exc:
        raise ValueError(f"no query directory mapping for workload {workload_name}") from exc


def workload_for_query_set(workload_name: str, query_set: str):
    base = rw.WORKLOADS[workload_name]
    dataset_dir = dataset_dir_for(workload_name)
    query_dir = QUERY_ROOT / QUERY_SET_DIRS[query_set] / dataset_dir
    return replace(base, query_dir=query_dir)


def index_root_for(workload_name: str) -> Path:
    return QUERY_ROOT / "index" / dataset_dir_for(workload_name)


def query_key_for(workload, query_path: Path) -> str:
    name = query_path.name
    if workload.name == "bi-sf1":
        match = re.fullmatch(r"bi-(\d+)\.cypher", name)
        query_key = f"bi{int(match.group(1))}" if match else ""
    elif workload.name == "ic-sf1":
        match = re.fullmatch(r"interactive-complex-(\d+)\.cypher", name)
        query_key = f"ic{int(match.group(1))}" if match else ""
    elif workload.name == "lsqb-sf1":
        match = re.fullmatch(r"q(\d+)\.cypher", name)
        query_key = f"q{int(match.group(1))}" if match else ""
    elif workload.name == "finbench-sf1":
        match = re.fullmatch(r"(tcr|tsr)-(\d+)\.cypher", name)
        query_key = f"{match.group(1)}{int(match.group(2))}" if match else ""
    elif workload.name == "hetionet":
        match = re.fullmatch(r"(.+)\.cypher", name)
        query_key = match.group(1) if match else ""
    else:
        query_key = ""
    return query_key


def baseline_only_queries(workload_name: str) -> set[str]:
    path = index_root_for(workload_name) / "baseline-only.txt"
    if not path.exists():
        return set()
    return {
        value
        for line in path.read_text(encoding="utf-8").splitlines()
        if (value := line.split("#", 1)[0].strip())
    }


def is_baseline_only_optimization(workload, query_path: Path) -> bool:
    return query_key_for(workload, query_path) in baseline_only_queries(workload.name)


def execution_query_path(workload, query_path: Path, query_set: str) -> Path:
    if query_set != "optimization" or not is_baseline_only_optimization(workload, query_path):
        return query_path
    return QUERY_ROOT / "baseline" / dataset_dir_for(workload.name) / query_path.name


def index_setup_path(workload, query_path: Path) -> Path | None:
    if is_baseline_only_optimization(workload, query_path):
        return None
    query_key = query_key_for(workload, query_path)
    if not query_key:
        return None
    candidate = index_root_for(workload.name) / query_key / "index.cypher"
    return candidate if candidate.exists() else None


def parameter_index_setup_path(workload, query_path: Path) -> Path | None:
    query_key = query_key_for(workload, query_path)
    if not query_key:
        return None
    candidate = index_root_for(workload.name) / query_key / "parameter.cypher"
    return candidate if candidate.exists() else None


def parameter_dependent_index(workload, query_path: Path) -> bool:
    return (workload.name, query_path.name) in PARAMETER_DEPENDENT_INDEX_QUERIES


def collect_kuzu_schema(
    db_dir: Path,
    buffer_pool_size: int = 0,
) -> dict[str, set[str]]:
    import kuzu

    db = kuzu.Database(
        str(db_dir),
        buffer_pool_size=buffer_pool_size,
        read_only=True,
    )
    conn = kuzu.Connection(db, num_threads=1)
    raw_tables = conn.execute("CALL show_tables() RETURN *;", {})
    table_names: list[str] = []
    while raw_tables.has_next():
        row = raw_tables.get_next()
        if len(row) > 2 and str(row[2]).upper() in {"NODE", "REL"}:
            table_names.append(str(row[1]))

    schema: dict[str, set[str]] = {}
    for table_name in table_names:
        raw_result = conn.execute(f"CALL table_info('{table_name}') RETURN *;", {})
        properties: set[str] = set()
        while raw_result.has_next():
            row = raw_result.get_next()
            if len(row) > 1:
                properties.add(str(row[1]))
        schema[table_name] = properties

    del conn
    del db
    return schema


def kuzu_table_properties(schema_cache: dict[str, set[str]], table_name: str) -> set[str]:
    return schema_cache.setdefault(table_name, set())


def execute_materialization_statement(
    conn: object,
    statement: str,
    fetch_rows: int,
    schema_cache: dict[str, set[str]],
    params: dict[str, object] | None = None,
) -> tuple[list[object], object | None, str]:
    drop_match = re.fullmatch(
        r"(?is)\s*ALTER\s+TABLE\s+([A-Za-z_][A-Za-z0-9_]*)\s+DROP\s+IF\s+EXISTS\s+([A-Za-z_][A-Za-z0-9_]*)\s*",
        statement,
    )
    if drop_match:
        # Kuzu can crash on DROP IF EXISTS for missing properties. Index scripts
        # are written to reset materialized values explicitly, so the safe
        # benchmark behavior is to leave existing columns in place.
        return [], None, "SKIP_DROP_IF_EXISTS"

    add_match = re.fullmatch(
        r"(?is)\s*ALTER\s+TABLE\s+([A-Za-z_][A-Za-z0-9_]*)\s+ADD\s+IF\s+NOT\s+EXISTS\s+([A-Za-z_][A-Za-z0-9_]*)\s+(.+?)\s*",
        statement,
    )
    if add_match:
        table_name, property_name, property_spec = add_match.groups()
        properties = kuzu_table_properties(schema_cache, table_name)
        if property_name in properties:
            return [], None, "SKIP_ADD_EXISTS"
        raw_result = conn.execute(f"ALTER TABLE {table_name} ADD {property_name} {property_spec}", {})
        rows, result = rw.materialize_kuzu_result(raw_result, fetch_rows)
        properties.add(property_name)
        return rows, result, "EXECUTE_ADD"

    plain_add_match = re.fullmatch(
        r"(?is)\s*ALTER\s+TABLE\s+([A-Za-z_][A-Za-z0-9_]*)\s+ADD\s+([A-Za-z_][A-Za-z0-9_]*)\s+(.+?)\s*",
        statement,
    )
    if plain_add_match:
        table_name, property_name, property_spec = plain_add_match.groups()
        properties = kuzu_table_properties(schema_cache, table_name)
        if property_name in properties:
            return [], None, "SKIP_ADD_EXISTS"
        raw_result = conn.execute(f"ALTER TABLE {table_name} ADD {property_name} {property_spec}", {})
        rows, result = rw.materialize_kuzu_result(raw_result, fetch_rows)
        properties.add(property_name)
        return rows, result, "EXECUTE_ADD"

    # Kuzu rejects extra parameters that are not referenced by a statement.
    statement_params = rw.params_used_by(statement, params or {})
    raw_result = conn.execute(statement, statement_params)
    rows, result = rw.materialize_kuzu_result(raw_result, fetch_rows)
    return rows, result, "EXECUTE"


def run_materialization(
    conn: object,
    setup_path: Path,
    fetch_rows: int,
    schema_cache: dict[str, set[str]],
    params: dict[str, object] | None = None,
    query_timeout_seconds: int | None = None,
) -> dict[str, Any]:
    statements = strip_semicolon_statements(setup_path.read_text(encoding="utf-8"))
    rel = str(setup_path.relative_to(QUERY_ROOT)) if setup_path.is_relative_to(QUERY_ROOT) else str(setup_path)
    if not statements:
        return {"query": rel, "phase": "index_setup", "status": "SKIP", "reason": "empty setup"}
    started = time.monotonic()
    statement_results = []
    try:
        for idx, statement in enumerate(statements, start=1):
            statement_started = time.monotonic()
            rows, result, action = execute_materialization_statement(
                conn,
                statement,
                fetch_rows,
                schema_cache,
                params,
            )
            statement_results.append(
                {
                    "statement": idx,
                    "seconds": round(time.monotonic() - statement_started, 6),
                    "action": action,
                    "compile_ms": result.get_compiling_time() if result is not None else 0.0,
                    "execute_ms": result.get_execution_time() if result is not None else 0.0,
                    "rows": rows,
                }
            )
        return {
            "query": rel,
            "phase": "index_setup",
            "status": "OK",
            "seconds": round(time.monotonic() - started, 6),
            "mode": "INDEX_SETUP",
            "statement_count": len(statements),
            "setup_details": statement_results,
        }
    except Exception as exc:
        elapsed = round(time.monotonic() - started, 6)
        error = f"{type(exc).__name__}: {exc}"
        timed_out = query_timeout_seconds is not None and (
            elapsed >= query_timeout_seconds * 0.9
            or "timeout" in error.lower()
            or "interrupt" in error.lower()
        )
        return {
            "query": rel,
            "phase": "index_setup",
            "status": "TIMEOUT" if timed_out else "FAIL",
            "seconds": elapsed,
            "mode": "INDEX_SETUP",
            "error": error,
            "statement_count": len(statements),
            "completed_statements": len(statement_results),
        }


def resolve_queries(workload, args: argparse.Namespace) -> tuple[list[Path], int]:
    if args.query and args.queries:
        raise ValueError("use either --query or --queries, not both")
    if args.queries:
        query_names = [item.strip() for item in args.queries.split(",") if item.strip()]
        if not query_names:
            raise ValueError("--queries did not contain any query name")
        return [rw.resolve_one_query(workload, query_name) for query_name in query_names], 1
    if args.query:
        return [rw.resolve_one_query(workload, args.query)], 1
    if args.start_at < 1:
        raise ValueError("--start-at must be >= 1")
    queries = rw.queries_for(workload, args.include_setup)[args.start_at - 1 :]
    if args.limit:
        queries = queries[: args.limit]
    return queries, args.start_at


def selected_param_count(workload, rel: str, args: argparse.Namespace, sample_round: int) -> int:
    sampled_count = None
    if args.params_file is None and args.params_dir is None:
        sampled_count = rw.sampled_param_count_for_query(workload, rel, args.sampled_params_dir, sample_round)
    if args.param_count is None:
        row_count = sampled_count - args.param_row + 1 if sampled_count is not None else 1
    else:
        row_count = args.param_count
    if row_count < 1:
        raise ValueError(f"no parameter rows selected for round {sample_round}")
    return row_count


def csv_query_set_out(work_dir: Path, query_set: str, workload_name: str, run_timestamp: str) -> Path:
    return work_dir / query_set / workload_name / f"{query_set}-{run_timestamp}-results.csv"


def append_setup_csv_fields(results: list[dict[str, Any]]) -> None:
    for result in results:
        if str(result.get("phase", "")).endswith("setup"):
            result.setdefault("sample_round", "")
            result.setdefault("iteration", "")
            result.setdefault("param_row", "")
            result.setdefault("display_params", {})


def append_checkpoint(path: Path, event: dict[str, Any]) -> None:
    with path.open("a", encoding="utf-8") as handle:
        handle.write(json.dumps(rw.json_safe(event), ensure_ascii=False) + "\n")
        handle.flush()


def read_checkpoint(path: Path) -> tuple[list[dict[str, Any]], bool]:
    results: list[dict[str, Any]] = []
    complete = False
    with path.open(encoding="utf-8") as handle:
        lines = handle.readlines()
        for line_number, line in enumerate(lines, start=1):
            if not line.strip():
                continue
            try:
                event = json.loads(line)
            except json.JSONDecodeError as exc:
                if line_number == len(lines) and not line.endswith("\n"):
                    break
                raise ValueError(
                    f"invalid checkpoint JSON at {path}:{line_number}: {exc}"
                ) from exc
            if event.get("event") == "complete":
                complete = True
            elif event.get("event") == "result" and isinstance(event.get("result"), dict):
                result = event["result"]
                if result.get("status") in {"OK", "SKIP"}:
                    results.append(result)
    return results, complete


def latest_incomplete_checkpoint(
    work_dir: Path, query_set: str, workload_name: str
) -> tuple[Path, list[dict[str, Any]]] | None:
    checkpoint_dir = work_dir / query_set / workload_name
    candidates = sorted(
        checkpoint_dir.glob(f"{query_set}-*-results-checkpoint.jsonl"),
        key=lambda path: path.stat().st_mtime_ns,
        reverse=True,
    )
    for path in candidates:
        results, complete = read_checkpoint(path)
        if not complete:
            return path, results
    return None


def result_identity(result: dict[str, Any]) -> tuple[Any, ...]:
    return (
        result.get("query"),
        result.get("sample_round"),
        result.get("phase"),
        result.get("iteration"),
        result.get("param_row"),
    )


def output_for_checkpoint(path: Path) -> Path:
    suffix = "-checkpoint.jsonl"
    if not path.name.endswith(suffix):
        raise ValueError(f"unexpected checkpoint filename: {path}")
    return path.with_name(path.name.removesuffix(suffix) + ".csv")


def validate_args(args: argparse.Namespace) -> None:
    if args.param_row < 1:
        raise ValueError("--param-row must be >= 1")
    if args.param_count is not None and args.param_count < 1:
        raise ValueError("--param-count must be >= 1")
    if args.sample_round < 1:
        raise ValueError("--sample-round must be >= 1")
    if args.warmup_count < 0:
        raise ValueError("--warmup-count must be >= 0")
    if args.warmup_param_count < 1:
        raise ValueError("--warmup-param-count must be >= 1")
    if args.performance_count < 1:
        raise ValueError("--performance-count must be >= 1")
    if args.fetch_rows < 0:
        raise ValueError("--fetch-rows must be >= 0")
    if args.threads is not None and args.threads < 1:
        raise ValueError("--threads must be >= 1")
    if args.params_file is not None:
        args.params_file = rw.resolve_params_file_arg(args.params_file)
        if not args.params_file.exists():
            raise ValueError(f"--params-file does not exist: {args.params_file}")
    if args.params_dir is not None and not args.params_dir.exists():
        raise ValueError(f"--params-dir does not exist: {args.params_dir}")
    if args.sampled_params_dir is not None and not args.sampled_params_dir.exists():
        raise ValueError(f"--sampled-params-dir does not exist: {args.sampled_params_dir}")
    explicit_parameter_sources = [
        args.experiment_params is not None,
        args.params_file is not None,
        args.params_dir is not None,
        args.sampled_params_dir is not None,
    ]
    if sum(explicit_parameter_sources) > 1:
        raise ValueError(
            "use only one parameter source: --experiment-params, --params-file, "
            "--params-dir, or --sampled-params-dir"
        )


def main() -> int:
    fixed_query_set = os.environ.get("KUZU_QUERY_SET")
    if fixed_query_set is not None and fixed_query_set not in QUERY_SET_DIRS:
        raise ValueError(f"invalid KUZU_QUERY_SET: {fixed_query_set}")
    description = __doc__ if fixed_query_set is None else f"Run Kuzu {fixed_query_set} benchmark queries."
    parser = argparse.ArgumentParser(prog=os.environ.get("KUZU_BENCHMARK_PROG"), description=description)
    if fixed_query_set is None:
        parser.add_argument("--query-set", choices=sorted(QUERY_SET_DIRS), required=True)
        workload_choices = sorted(DATASET_DIRS)
    else:
        parser.set_defaults(query_set=fixed_query_set)
        workload_choices = sorted(OPTIMIZATION_WORKLOADS if fixed_query_set == "optimization" else DATASET_DIRS)
    parser.add_argument("--workload", choices=workload_choices, required=True)
    parser.add_argument("--mode", choices=["explain", "execute"], default="execute")
    parser.add_argument("--timeout", type=int, default=None, help="per-query timeout in seconds")
    parser.add_argument("--work-dir", type=Path, default=rw.DEFAULT_RESULTS_ROOT)
    parser.add_argument("--db-dir", type=Path, default=None, help="override the workload Kuzu database directory")
    parser.add_argument("--threads", type=int, default=None, help="override Kuzu connection thread count")
    parser.add_argument(
        "--buffer-pool-size-gib",
        type=int,
        default=None,
        help="override Kuzu buffer-pool capacity in GiB; omitted uses Kuzu's default",
    )
    parser.add_argument(
        "--var-length-max-depth",
        type=int,
        default=DEFAULT_VAR_LENGTH_MAX_DEPTH,
        help="Kuzu variable-length traversal cap; default: 100 (Kuzu package default is 30)",
    )
    parser.add_argument("--out", type=Path, default=None)
    parser.add_argument(
        "--resume-latest",
        action="store_true",
        help="continue the latest incomplete checkpoint for this work directory",
    )
    parser.add_argument("--include-setup", action="store_true")
    parser.add_argument("--query", default=None)
    parser.add_argument("--queries", default=None)
    parser.add_argument("--params-file", type=Path, default=None)
    parser.add_argument("--params-dir", type=Path, default=None)
    parser.add_argument("--sampled-params-dir", type=Path, default=None)
    parser.add_argument(
        "--experiment-params",
        type=Path,
        default=None,
        help="read the same experiment-benchmark.csv rows used by the Neo4j baseline runner",
    )
    parser.add_argument("--sample-round", type=int, default=1)
    parser.add_argument("--sample-rounds", default=None)
    parser.add_argument("--param-row", type=int, default=1)
    parser.add_argument("--param-count", type=int, default=None)
    parser.add_argument("--warmup-count", type=int, default=1)
    parser.add_argument(
        "--warmup-param-count",
        type=int,
        default=1,
        help="number of selected parameter rows used in each warmup iteration",
    )
    parser.add_argument("--performance-count", type=int, default=1)
    if fixed_query_set != "baseline":
        parser.add_argument("--skip-index-setup", action="store_true", help="optimization only: do not run queries/index materialization scripts")
        parser.add_argument(
            "--setup-only",
            action="store_true",
            help="build all selected optimization materializations without running queries",
        )
        parser.set_defaults(precompute=False)
    else:
        parser.set_defaults(skip_index_setup=False, setup_only=False)
        parser.add_argument(
            "--precompute",
            action="store_true",
            help="baseline only: run required BI15/BI19 weight setup before those queries",
        )
    parser.add_argument("--limit", type=int, default=0)
    parser.add_argument("--start-at", type=int, default=1)
    parser.add_argument("--fetch-rows", type=int, default=0)
    parser.add_argument("--dry-run", action="store_true", help="validate query and parameter selection without opening Kuzu")
    args = parser.parse_args()
    if args.setup_only and args.skip_index_setup:
        parser.error("--setup-only cannot be combined with --skip-index-setup")
    if args.timeout is not None and args.timeout < 1:
        parser.error("--timeout must be >= 1")
    if args.buffer_pool_size_gib is not None and args.buffer_pool_size_gib < 1:
        parser.error("--buffer-pool-size-gib must be >= 1")
    if args.var_length_max_depth < 1:
        parser.error("--var-length-max-depth must be >= 1")
    buffer_pool_size = (
        args.buffer_pool_size_gib * 1024**3
        if args.buffer_pool_size_gib is not None
        else 0
    )

    try:
        validate_args(args)
        if args.query_set == "optimization" and args.workload not in OPTIMIZATION_WORKLOADS:
            raise ValueError(
                f"optimization is not configured for {args.workload}; "
                f"supported workloads: {', '.join(sorted(OPTIMIZATION_WORKLOADS))}"
            )
        sample_rounds = rw.parse_sample_rounds(args.sample_rounds, args.sample_round)
        workload = workload_for_query_set(args.workload, args.query_set)
        if args.db_dir is not None:
            workload = replace(workload, db_dir=args.db_dir)
        if args.threads is not None:
            workload = replace(workload, threads=args.threads)
        if not workload.db_dir.exists():
            raise ValueError(f"database directory does not exist: {workload.db_dir}")
        if workload.query_dir is None or not workload.query_dir.exists():
            raise ValueError(f"query directory does not exist: {workload.query_dir}")
        if args.query_set == "optimization" and index_root_for(workload.name).exists() is False and not args.skip_index_setup:
            raise ValueError(f"index/materialization directory does not exist: {index_root_for(workload.name)}")
        queries, start_index = resolve_queries(workload, args)
        use_default_experiment = (
            args.params_file is None
            and args.params_dir is None
            and args.sampled_params_dir is None
        )
        experiment_path = args.experiment_params
        if experiment_path is None and use_default_experiment:
            candidate = rw.DEFAULT_EXPERIMENT_PARAMS.get(workload.name)
            experiment_path = candidate if candidate is not None and candidate.exists() else None
        experiment_rows = rw.load_experiment_rows(experiment_path) if experiment_path is not None else []
        selected_experiment_rows: dict[str, list[dict[str, Any]]] = {}
        if experiment_rows:
            if args.sample_rounds is not None or args.sample_round != 1:
                raise ValueError("sample rounds cannot be combined with experiment-benchmark.csv parameters")
            for query_path in queries:
                rel = rw.rel_path(workload, query_path)
                rows = rw.experiment_rows_for_query(workload, rel, experiment_rows)
                start = args.param_row - 1
                rows = rows[start:]
                if args.param_count is not None:
                    rows = rows[: args.param_count]
                if not rows:
                    raise ValueError(f"no experiment parameters selected for {rel}; file={experiment_path}")
                selected_experiment_rows[rel] = rows
    except Exception as exc:
        print(str(exc), file=sys.stderr)
        return 2

    resumed_results: list[dict[str, Any]] = []
    resume_checkpoint = None
    if args.resume_latest:
        resume_checkpoint = latest_incomplete_checkpoint(
            args.work_dir, args.query_set, workload.name
        )
    if resume_checkpoint is not None:
        checkpoint_path, resumed_results = resume_checkpoint
        out = output_for_checkpoint(checkpoint_path)
    else:
        run_timestamp = dt.datetime.now().strftime(RUN_TIMESTAMP_FORMAT)
        out = args.out or csv_query_set_out(
            args.work_dir, args.query_set, workload.name, run_timestamp
        )
        checkpoint_path = out.with_name(f"{out.stem}-checkpoint.jsonl")

    print(
        f"== {args.query_set} {workload.name}: {len(queries)} query file(s), rounds={sample_rounds}, "
        f"warmup={args.warmup_count}, performance={args.performance_count}, mode={args.mode}, "
        f"threads={workload.threads}, var_length_max_depth={args.var_length_max_depth} ==",
        flush=True,
    )
    if experiment_rows:
        print(f"== parameters: {experiment_path} (Neo4j-aligned experiment rows) ==", flush=True)
    if args.query_set == "optimization" and not args.skip_index_setup:
        print("== optimization will run materialization scripts from queries/index before each query ==", flush=True)
    if args.query_set == "baseline" and args.precompute:
        print("== baseline will run required BI15/BI19 setup and record it separately ==", flush=True)
    if resume_checkpoint is not None:
        print(
            f"== resuming {checkpoint_path}: {len(resumed_results)} successful result(s) ==",
            flush=True,
        )

    if args.dry_run:
        unsupported = 0
        for idx, query_path in enumerate(queries, start_index):
            rel = rw.rel_path(workload, query_path)
            source_path = execution_query_path(workload, query_path, args.query_set)
            query_text = rw.strip_query(source_path.read_text(encoding="utf-8"))
            if args.query_set == "optimization":
                setup_path = index_setup_path(workload, query_path)
            elif args.precompute:
                setup_path = rw.setup_query_path(workload, query_path)
            else:
                setup_path = None
            setup = str(setup_path.relative_to(QUERY_ROOT)) if setup_path is not None else "none"
            for sample_round in sample_rounds:
                row_count = (
                    len(selected_experiment_rows[rel])
                    if experiment_rows
                    else selected_param_count(workload, rel, args, sample_round)
                )
                print(
                    f"DRY-RUN [{idx}] query={rel} round={sample_round} "
                    f"params={row_count} index_setup={setup} "
                    f"status={'OK' if query_text else 'UNSUPPORTED_COMMENT_ONLY'}",
                    flush=True,
                )
            if not query_text:
                unsupported += 1
        return 1 if unsupported else 0

    out.parent.mkdir(parents=True, exist_ok=True)
    results: list[dict[str, Any]] = list(resumed_results)
    resumed_by_identity = {
        result_identity(result): result for result in resumed_results
    }
    if resume_checkpoint is None:
        checkpoint_path.write_text("", encoding="utf-8")

    def record(result: dict[str, Any]) -> None:
        results.append(result)
        append_checkpoint(checkpoint_path, {"event": "result", "result": result})

    import kuzu

    schema_cache: dict[str, set[str]] = {}
    if args.query_set == "optimization" and not args.skip_index_setup:
        schema_cache = collect_kuzu_schema(workload.db_dir, buffer_pool_size)

    read_only = (
        args.query_set == "baseline" and not args.precompute
    ) or (
        args.query_set == "optimization" and args.skip_index_setup
    )
    db = kuzu.Database(
        str(workload.db_dir),
        buffer_pool_size=buffer_pool_size,
        read_only=read_only,
    )
    conn = kuzu.Connection(db, num_threads=workload.threads)
    conn.execute(
        f"CALL var_length_extend_max_depth={args.var_length_max_depth}"
    )
    if args.timeout is not None:
        conn.set_query_timeout(args.timeout * 1000)
    for idx, query_path in enumerate(queries, start_index):
        rel = rw.rel_path(workload, query_path)
        source_path = execution_query_path(workload, query_path, args.query_set)
        setup_path = None
        parameter_setup_path = None
        print(f"[{idx}] {rel}", flush=True)
        has_resumed_execution = any(
            identity[0] == rel and identity[2] in {"warmup", "performance"}
            for identity in resumed_by_identity
        )

        if args.query_set == "optimization" and not args.skip_index_setup:
            setup_path = index_setup_path(workload, query_path)
            if setup_path is not None:
                parameter_setup_path = parameter_index_setup_path(workload, query_path)
                if parameter_dependent_index(workload, query_path) and parameter_setup_path is None:
                    print(
                        f"  index_setup {setup_path.relative_to(QUERY_ROOT)} "
                        "deferred per parameter row",
                        flush=True,
                    )
                elif has_resumed_execution:
                    print("  index_setup RESUME already applied", flush=True)
                else:
                    setup_result = run_materialization(
                        conn,
                        setup_path,
                        args.fetch_rows,
                        schema_cache,
                        query_timeout_seconds=args.timeout,
                    )
                    record(setup_result)
                    print(
                        f"  index_setup {setup_path.relative_to(QUERY_ROOT)} "
                        f"{setup_result['status']} {setup_result.get('seconds', '')}",
                        flush=True,
                    )
                    if setup_result.get("status") != "OK":
                        print(f"  index_setup error: {setup_result.get('error', '')}", flush=True)
                        continue
            else:
                if is_baseline_only_optimization(workload, query_path):
                    record({
                        "query": rel,
                        "phase": "index_setup",
                        "status": "SKIP",
                        "reason": "intentional baseline-only optimization query",
                    })
                    print("  index_setup SKIP intentional baseline-only", flush=True)
                else:
                    print("  index_setup SKIP no matching index/materialization script", flush=True)

        if args.query_set == "baseline" and args.precompute:
            setup_path = rw.setup_query_path(workload, query_path)
            if setup_path is not None and has_resumed_execution:
                print("  precompute_setup RESUME already applied", flush=True)
            elif setup_path is not None:
                setup_result = rw.run_setup_query_persistent(
                    conn,
                    workload,
                    setup_path,
                    args.fetch_rows,
                    args.timeout,
                )
                setup_result["phase"] = "precompute_setup"
                record(setup_result)
                print(
                    f"  precompute_setup {setup_path.relative_to(QUERY_ROOT)} "
                    f"{setup_result['status']} {setup_result.get('seconds', '')}",
                    flush=True,
                )
                if setup_result.get("status") != "OK":
                    print(f"  precompute_setup error: {setup_result.get('error', '')}", flush=True)
                    continue

        if args.setup_only:
            print("  setup-only: query execution skipped", flush=True)
            continue

        phases = [("warmup", args.warmup_count), ("performance", args.performance_count)]
        for sample_round in sample_rounds:
            try:
                row_count = (
                    len(selected_experiment_rows[rel])
                    if experiment_rows
                    else selected_param_count(workload, rel, args, sample_round)
                )
            except Exception as exc:
                result = {
                    "query": rel,
                    "sample_round": sample_round,
                    "status": "FAIL",
                    "error": f"parameter selection error: {type(exc).__name__}: {exc}",
                }
                record(result)
                print(f"  round={sample_round} FAIL {exc}", flush=True)
                continue

            print(f"  round={sample_round} params={row_count}", flush=True)
            round_iteration_averages: list[float] = []
            for phase, iteration_count in phases:
                for iteration in range(1, iteration_count + 1):
                    iteration_seconds: list[float] = []
                    if experiment_rows:
                        parameter_items = list(enumerate(selected_experiment_rows[rel], start=1))
                    else:
                        parameter_items = [
                            (param_row, None)
                            for param_row in range(args.param_row, args.param_row + row_count)
                        ]
                    if phase == "warmup":
                        parameter_items = parameter_items[: args.warmup_param_count]
                    for param_row, experiment_row in parameter_items:
                        identity = (
                            rel, sample_round, phase, iteration, param_row
                        )
                        resumed_result = resumed_by_identity.get(identity)
                        if resumed_result is not None:
                            if (
                                phase == "performance"
                                and isinstance(resumed_result.get("seconds"), int | float)
                            ):
                                iteration_seconds.append(float(resumed_result["seconds"]))
                            print(
                                f"    {phase}#{iteration} round={sample_round} "
                                f"row={param_row} RESUME {resumed_result.get('seconds', '')}",
                                flush=True,
                            )
                            continue
                        parameter_override = None
                        setup_parameter_override = None
                        parameter_setup = (
                            args.query_set == "optimization"
                            and not args.skip_index_setup
                            and setup_path is not None
                            and parameter_dependent_index(workload, query_path)
                        )
                        active_parameter_setup_path = parameter_setup_path or setup_path
                        query_text = rw.strip_query(source_path.read_text(encoding="utf-8"))
                        parameter_text = query_text
                        if parameter_setup:
                            parameter_text += "\n" + rw.strip_query(
                                active_parameter_setup_path.read_text(encoding="utf-8")
                            )
                        if experiment_row is not None:
                            parameter_override = rw.parse_experiment_params(
                                workload,
                                rel,
                                query_text,
                                experiment_row,
                            )
                            if parameter_setup:
                                setup_parameter_override = rw.parse_experiment_params(
                                    workload,
                                    rel,
                                    parameter_text,
                                    experiment_row,
                                )
                        elif parameter_setup:
                            parameter_override = rw.choose_params(
                                workload,
                                rel,
                                query_text,
                                args.params_file,
                                args.params_dir,
                                args.sampled_params_dir,
                                sample_round,
                                param_row,
                            )
                            setup_parameter_override = rw.choose_params(
                                workload,
                                rel,
                                parameter_text,
                                args.params_file,
                                args.params_dir,
                                args.sampled_params_dir,
                                sample_round,
                                param_row,
                            )
                        if parameter_setup and setup_parameter_override is not None:
                            setup_result = run_materialization(
                                conn,
                                active_parameter_setup_path,
                                args.fetch_rows,
                                schema_cache,
                                setup_parameter_override[0],
                                args.timeout,
                            )
                            setup_result.update(
                                {
                                    "phase": "parameter_index_setup",
                                    "sample_round": sample_round,
                                    "iteration": iteration,
                                    "param_row": param_row,
                                    "display_params": setup_parameter_override[1],
                                }
                            )
                            record(setup_result)
                            print(
                                f"    index_setup {phase}#{iteration} "
                                f"row={param_row} {setup_result['status']} "
                                f"{setup_result.get('seconds', '')}",
                                flush=True,
                            )
                            if setup_result.get("status") != "OK":
                                print(
                                    f"    index_setup error: "
                                    f"{setup_result.get('error', '')}",
                                    flush=True,
                                )
                                continue
                        result = rw.run_query_persistent(
                            conn,
                            workload,
                            source_path,
                            args.mode,
                            False,
                            args.fetch_rows,
                            args.params_file,
                            args.params_dir,
                            args.sampled_params_dir,
                            sample_round,
                            param_row,
                            parameter_override,
                            args.timeout,
                        )
                        result["query"] = rel
                        result["sample_round"] = sample_round
                        result["phase"] = phase
                        result["iteration"] = iteration
                        if result.get("status") == "OK" and isinstance(result.get("seconds"), int | float):
                            iteration_seconds.append(float(result["seconds"]))
                        record(result)
                        print(
                            f"    {phase}#{iteration} round={sample_round} row={param_row} "
                            f"{result['status']} {result.get('seconds', '')} {result.get('mode', '')}",
                            flush=True,
                        )
                    if phase == "performance" and iteration_seconds:
                        avg = rw.mean(iteration_seconds)
                        round_iteration_averages.append(avg)
                        print(f"    performance#{iteration} round={sample_round} avg = {avg:.6f}s", flush=True)
            if round_iteration_averages:
                print(
                    f"  round={sample_round} avg = {rw.mean(round_iteration_averages):.6f}s "
                    f"from {len(round_iteration_averages)} performance iteration(s)",
                    flush=True,
                )

    append_setup_csv_fields(results)
    summary_out = rw.default_summary_path(out)
    wide_summary_out = rw.default_wide_summary_path(summary_out)
    summary_rows = rw.build_summary_rows(results)
    wide_fieldnames, wide_rows = rw.build_wide_summary_rows(summary_rows)
    rw.write_csv_results(out, results)
    rw.write_summary_results(summary_out, summary_rows)
    rw.write_wide_summary_results(wide_summary_out, wide_fieldnames, wide_rows)
    append_checkpoint(
        checkpoint_path,
        {
            "event": "complete",
            "results": str(out),
            "summary": str(summary_out),
            "wide_summary": str(wide_summary_out),
        },
    )
    ok = sum(1 for item in results if item.get("status") == "OK")
    skipped = sum(1 for item in results if item.get("status") == "SKIP")
    failed = [item for item in results if item.get("status") not in {"OK", "SKIP"}]
    rw.print_wide_summary(wide_fieldnames, wide_rows)
    print(f"wrote {out}")
    print(f"wrote {summary_out}")
    print(f"wrote {wide_summary_out}")
    print(f"wrote {checkpoint_path}")
    print(f"summary: ok={ok} skipped={skipped} failed_or_timeout={len(failed)}")
    exit_code = 1 if failed else 0
    sys.stdout.flush()
    sys.stderr.flush()
    os._exit(exit_code)


if __name__ == "__main__":
    mp.set_start_method("fork")
    raise SystemExit(main())
