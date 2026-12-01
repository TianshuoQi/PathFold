#!/usr/bin/env python3
"""Run Neo4j optimized workloads with Kuzu-aligned semantics.

Benchmark semantics intentionally mirror Kuzu/scripts/run-benchmark.py:

The runner first runs the corresponding materialization script from
  ``queries/index/<dataset>/<query>/index.cypher`` if it exists, then run the
  query from ``queries/optimized/<dataset>``.
* Warmup: each selected parameter row is executed once by default and is not
  included in the summary.
* Performance: each selected parameter row is executed three times by default.
  For each performance iteration, the runner averages over selected parameter
  rows; then it averages those per-iteration means.

Neo4j server startup, driver creation, and materialization setup time are
recorded outside measured query time and are excluded from summary statistics.
"""

from __future__ import annotations

import argparse
import csv
import datetime as dt
import importlib.util
import json
import multiprocessing as mp
import re
import sys
import time
from dataclasses import replace
from pathlib import Path
from typing import Any


THIS_DIR = Path(__file__).resolve().parent
NEO4J_ROOT = THIS_DIR.parents[1]
QUERY_ROOT = NEO4J_ROOT / "queries"
RUN_WORKLOAD = THIS_DIR / "run_workload.py"
RUN_TIMESTAMP_FORMAT = "%Y%m%d-%H%M%S"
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
DEFAULT_EXPERIMENT_PARAMS = {
    "bi-sf1": NEO4J_ROOT.parent / "parameters" / "bi-sf1" / "experiment-benchmark.csv",
    "finbench-sf1": NEO4J_ROOT.parent / "parameters" / "finbench-sf1" / "experiment-benchmark.csv",
}
FINBENCH_TSR_DEFAULT_ID = 4750735206678266224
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


def strip_semicolon_statements(text: str) -> list[str]:
    stripped = rw.strip_shell_directives(text)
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
            statement = "".join(current).strip()[:-1].strip()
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
    key = query_path.stem
    return key.replace("-", "") if workload.name in {"bi-sf1", "finbench-sf1"} else key


def index_setup_path(workload, query_path: Path) -> Path | None:
    query_key = query_key_for(workload, query_path)
    if not query_key:
        return None
    if workload.name == "bi-sf1" and query_key == "bi15":
        return None
    candidate = index_root_for(workload.name) / query_key / "index.cypher"
    return candidate if candidate.exists() else None


def parameter_index_setup_path(workload, query_path: Path) -> Path | None:
    query_key = query_key_for(workload, query_path)
    if not query_key:
        return None
    if workload.name == "bi-sf1" and query_key == "bi15":
        return index_root_for(workload.name) / query_key / "index.cypher"
    candidate = index_root_for(workload.name) / query_key / "parameter.cypher"
    return candidate if candidate.exists() else None


def run_materialization(
    session: object,
    setup_path: Path,
    fetch_rows: int,
    query_timeout_seconds: int | None,
    display_params: dict[str, object] | None = None,
) -> dict[str, Any]:
    statements = strip_semicolon_statements(setup_path.read_text(encoding="utf-8"))
    rel = str(setup_path.relative_to(QUERY_ROOT)) if setup_path.is_relative_to(QUERY_ROOT) else str(setup_path)
    if not statements:
        return {"query": rel, "phase": "index_setup", "status": "SKIP", "reason": "empty setup"}
    started = time.monotonic()
    details = []
    dependencies = []
    try:
        if setup_path.parent.name == "bi3" and setup_path.parent.parent.name == "ldbc-bi":
            dependency = setup_path.parent.parent / "bi11" / "index.cypher"
            dependency_result = run_materialization(session, dependency, fetch_rows, query_timeout_seconds)
            dependencies.append(dependency_result)
            if dependency_result.get("status") != "OK":
                return {**dependency_result, "query": rel, "dependencies": dependencies}
        if setup_path.name == "index.cypher" and setup_path.parent.name == "bi19" and setup_path.parent.parent.name == "ldbc-bi":
            dependency = setup_path.parent.parent / "bi14" / "index.cypher"
            dependency_result = run_materialization(session, dependency, fetch_rows, query_timeout_seconds)
            dependencies.append(dependency_result)
            if dependency_result.get("status") != "OK":
                return {**dependency_result, "query": rel, "dependencies": dependencies}
        for idx, statement in enumerate(statements, start=1):
            from neo4j import Query

            statement_started = time.monotonic()
            driver_params = rw.driver_params_for(statement, display_params or {})
            with rw.wall_clock_timeout(query_timeout_seconds):
                result = session.run(
                    Query(statement, timeout=query_timeout_seconds), driver_params
                )
                rows = []
                for record in result:
                    if fetch_rows == 0 or len(rows) < fetch_rows:
                        rows.append(rw.json_safe(record.data()))
                summary = result.consume()
            details.append(
                {
                    "statement": idx,
                    "seconds": round(time.monotonic() - statement_started, 6),
                    "rows": rows,
                    "neo4j_result_available_after_ms": summary.result_available_after,
                    "neo4j_result_consumed_after_ms": summary.result_consumed_after,
                }
            )
        return {
            "query": rel,
            "phase": "index_setup",
            "status": "OK",
            "seconds": round(time.monotonic() - started, 6),
            "mode": "INDEX_SETUP",
            "statement_count": len(statements),
            "setup_details": details,
            "dependencies": dependencies,
        }
    except rw.QueryWallClockTimeout as exc:
        return {
            "query": rel,
            "phase": "index_setup",
            "status": "TIMEOUT",
            "seconds": round(time.monotonic() - started, 6),
            "statement_count": len(statements),
            "setup_details": details,
            "stderr": str(exc),
            "reset_session": True,
        }
    except Exception as exc:
        return {
            "query": rel,
            "phase": "index_setup",
            "status": "FAIL",
            "seconds": round(time.monotonic() - started, 6),
            "mode": "INDEX_SETUP",
            "error": f"{type(exc).__name__}: {exc}",
            "stderr": f"{type(exc).__name__}: {exc}",
            "statement_count": len(statements),
            "completed_statements": len(details),
        }


def inspect_finbench_schema(session: object) -> dict[str, Any]:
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
        and len(record["labelsOrTypes"] or []) == 1
        and len(record["properties"] or []) == 1
    }
    return {
        "indexes": records,
        "missing": sorted(FINBENCH_REQUIRED_SCHEMA - online),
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
    queries = rw.queries_for(workload, args.include_setup, False)[args.start_at - 1 :]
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


def load_experiment_rows(path: Path) -> list[dict[str, Any]]:
    with path.open("r", encoding="utf-8-sig", newline="") as handle:
        reader = csv.DictReader(handle, delimiter="|")
        required = {"query", "sample_index", "parameters"}
        missing = required - set(reader.fieldnames or [])
        if missing:
            raise ValueError(f"{path} missing required column(s): {', '.join(sorted(missing))}")
        rows = []
        for experiment_row, row in enumerate(reader, start=2):
            try:
                parameters = json.loads(row["parameters"])
            except json.JSONDecodeError as exc:
                raise ValueError(f"invalid parameters JSON at {path}:{experiment_row}: {exc}") from exc
            rows.append(
                {
                    "query": row["query"],
                    "source_file": row.get("source_file", ""),
                    "source_line": int(row["source_line"]) if row.get("source_line") else None,
                    "sample_index": int(row["sample_index"]),
                    "parameters": parameters,
                    "experiment_row": experiment_row,
                }
            )
    return rows


def experiment_rows_for_query(workload, rel: str, rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    number = rw.finbench_parameter_number(workload, rel)
    if number is None:
        return []
    if workload.name == "bi-sf1":
        pattern = re.compile(rf"bi-{number}(?:[A-Za-z])?")
        return [row for row in rows if pattern.fullmatch(str(row["query"]))]
    if workload.name == "ic-sf1":
        return [row for row in rows if row["query"] == f"interactive_{number}"]
    if workload.name == "finbench-sf1":
        prefix = "complex" if Path(rel).name.startswith("tcr-") else "simple"
        return [row for row in rows if row["query"] == f"{prefix}_{number}"]
    return []


def parse_experiment_params(workload, rel: str, row: dict[str, Any]) -> tuple[str, dict[str, object]]:
    raw_params = row["parameters"]
    header = list(raw_params)
    values = [str(raw_params[key]) for key in header]
    if workload.name == "bi-sf1":
        params, display = rw.parse_typed_pipe_row(header, values)
    elif workload.name == "ic-sf1":
        params, display = rw.parse_ic_row(header, values)
    elif workload.name == "finbench-sf1":
        number = rw.finbench_parameter_number(workload, rel)
        if number is None:
            raise ValueError(f"cannot infer FinBench query number from {rel}")
        items = sorted(
            raw_params.items(),
            key=lambda item: int(item[0].removeprefix("param_")),
        )
        params, display = rw.parse_finbench_row(
            number, [str(value) for _key, value in items]
        )
    else:
        params, display = "{}", {}
    display = {
        "_param_query": row["query"],
        "_source_file": row["source_file"],
        "_source_line": row["source_line"],
        "_sample_index": row["sample_index"],
        "_experiment_row": row["experiment_row"],
        **display,
    }
    return params, display


def csv_query_set_out(work_dir: Path, query_set: str, workload_name: str, run_timestamp: str) -> Path:
    return work_dir / query_set / workload_name / f"{query_set}-{run_timestamp}-results.csv"


def append_setup_csv_fields(results: list[dict[str, Any]]) -> None:
    for result in results:
        if result.get("phase") == "index_setup":
            result.setdefault("sample_round", "")
            result.setdefault("iteration", "")
            result.setdefault("param_row", "")
            result.setdefault("display_params", {})


def validate_args(args: argparse.Namespace) -> None:
    if args.param_row < 1:
        raise ValueError("--param-row must be >= 1")
    if args.param_count is not None and args.param_count < 1:
        raise ValueError("--param-count must be >= 1")
    if args.sample_round < 1:
        raise ValueError("--sample-round must be >= 1")
    if args.warmup_count < 0:
        raise ValueError("--warmup-count must be >= 0")
    if args.performance_count < 1:
        raise ValueError("--performance-count must be >= 1")
    if args.fetch_rows < 0:
        raise ValueError("--fetch-rows must be >= 0")
    if args.params_file is not None:
        args.params_file = rw.resolve_params_file_arg(args.params_file)
        if not args.params_file.exists():
            raise ValueError(f"--params-file does not exist: {args.params_file}")
    if args.params_dir is not None and not args.params_dir.exists():
        raise ValueError(f"--params-dir does not exist: {args.params_dir}")
    if args.sampled_params_dir is not None and not args.sampled_params_dir.exists():
        raise ValueError(f"--sampled-params-dir does not exist: {args.sampled_params_dir}")
    for plugin_dir in args.plugin_dir:
        if not plugin_dir.exists():
            raise ValueError(f"--plugin-dir does not exist: {plugin_dir}")


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--workload", choices=sorted(DATASET_DIRS), required=True)
    parser.add_argument("--mode", choices=["explain", "execute"], default="execute")
    parser.add_argument("--timeout", type=int, default=None, help="per-query and materialization statement timeout in seconds")
    parser.add_argument(
        "--stop-query-on-timeout",
        action="store_true",
        help="stop the current query after its first timeout instead of trying later parameters",
    )
    parser.add_argument("--work-dir", type=Path, default=rw.DEFAULT_RESULTS_ROOT)
    parser.add_argument("--db-dir", type=Path, default=None, help="override the workload Neo4j database directory")
    parser.add_argument("--out", type=Path, default=None)
    parser.add_argument("--neo4j-home", type=Path, default=rw.DEFAULT_NEO4J_HOME)
    parser.add_argument("--java-home", type=Path, default=rw.DEFAULT_JAVA_HOME)
    parser.add_argument("--plugin-dir", type=Path, action="append", default=[], help="additional Neo4j plugin jar directory")
    parser.add_argument("--heap-size", default=None, help="override the workload Neo4j heap size")
    parser.add_argument("--pagecache-size", default=None, help="override the workload Neo4j page cache size")
    parser.add_argument("--transaction-memory", default=None, help="override the workload transaction memory limit")
    parser.add_argument("--include-setup", action="store_true")
    parser.add_argument("--query", default=None)
    parser.add_argument("--queries", default=None)
    parser.add_argument("--params-file", type=Path, default=None)
    parser.add_argument("--params-dir", type=Path, default=None)
    parser.add_argument("--experiment-params", type=Path, default=None, help="read Neo4j-aligned experiment-benchmark.csv rows")
    parser.add_argument("--sampled-params-dir", type=Path, default=None)
    parser.add_argument("--sample-round", type=int, default=1)
    parser.add_argument("--sample-rounds", default=None)
    parser.add_argument("--param-row", type=int, default=1)
    parser.add_argument("--param-count", type=int, default=None)
    parser.add_argument("--warmup-count", type=int, default=1)
    parser.add_argument("--performance-count", type=int, default=1)
    parser.add_argument("--skip-index-setup", action="store_true", help="optimization only: do not run queries/index materialization scripts")
    parser.add_argument(
        "--setup-only",
        action="store_true",
        help="build all selected optimization materializations without running queries",
    )
    parser.add_argument(
        "--skip-schema-check",
        action="store_true",
        help="allow FinBench execution without ID indexes (diagnostics only)",
    )
    parser.add_argument("--limit", type=int, default=0)
    parser.add_argument("--start-at", type=int, default=1)
    parser.add_argument("--fetch-rows", type=int, default=0)
    parser.set_defaults(query_set="optimization")
    args = parser.parse_args()
    if args.setup_only and args.skip_index_setup:
        parser.error("--setup-only cannot be combined with --skip-index-setup")

    try:
        validate_args(args)
        if args.experiment_params is not None and any(
            value is not None for value in (args.params_file, args.params_dir, args.sampled_params_dir)
        ):
            raise ValueError("--experiment-params cannot be combined with other parameter sources")
        sample_rounds = rw.parse_sample_rounds(args.sample_rounds, args.sample_round)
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
        if args.query_set == "optimization" and index_root_for(workload.name).exists() is False and not args.skip_index_setup:
            raise ValueError(f"index/materialization directory does not exist: {index_root_for(workload.name)}")
        queries, start_index = resolve_queries(workload, args)
        experiment_path = args.experiment_params or DEFAULT_EXPERIMENT_PARAMS.get(args.workload)
        experiment_rows = load_experiment_rows(experiment_path) if experiment_path is not None else []
        selected_experiment_rows: dict[str, list[dict[str, Any]]] = {}
        for query_path in queries:
            rel = rw.rel_path(workload, query_path)
            matching = experiment_rows_for_query(workload, rel, experiment_rows)
            selected = matching[args.param_row - 1 :]
            if args.param_count is not None:
                selected = selected[: args.param_count]
            requires_experiment_row = not (
                workload.name == "finbench-sf1"
                and Path(rel).name.startswith("tsr-")
            )
            if experiment_rows and not selected and requires_experiment_row:
                raise ValueError(f"no experiment parameters selected for {rel}")
            selected_experiment_rows[rel] = selected
    except Exception as exc:
        print(str(exc), file=sys.stderr)
        return 2

    run_timestamp = dt.datetime.now().strftime(RUN_TIMESTAMP_FORMAT)
    out = args.out or csv_query_set_out(args.work_dir, args.query_set, workload.name, run_timestamp)
    out.parent.mkdir(parents=True, exist_ok=True)

    print(
        f"== {args.query_set} {workload.name}: {len(queries)} query file(s), rounds={sample_rounds}, "
        f"warmup={args.warmup_count}, performance={args.performance_count}, mode={args.mode} ==",
        flush=True,
    )
    print(
        f"== memory: heap={workload.heap}, pagecache={workload.pagecache}, "
        f"transaction={workload.tx_memory} ==",
        flush=True,
    )
    if experiment_path is not None:
        print(f"== parameters: {experiment_path} (Neo4j-aligned experiment rows) ==", flush=True)
    if args.query_set == "optimization" and not args.skip_index_setup:
        print("== optimization will run materialization scripts from queries/index before each query ==", flush=True)

    process = None
    driver = None
    session = None
    results: list[dict[str, Any]] = []
    try:
        plugin_dir = rw.prepare_plugins(workload, Path("/tmp/neo4j-benchmark-runner"), args.neo4j_home, args.plugin_dir)
        print(f"== plugins: {plugin_dir} ({', '.join(sorted(rw.active_plugins(plugin_dir))) or 'none'}) ==", flush=True)
        print(f"== starting {workload.name} on bolt {workload.bolt_port} ==", flush=True)
        process, _conf_dir = rw.start_neo4j(workload, Path("/tmp/neo4j-benchmark-runner"), args.neo4j_home, args.java_home, plugin_dir)

        from neo4j import GraphDatabase

        driver = GraphDatabase.driver(f"bolt://127.0.0.1:{workload.bolt_port}", auth=None)
        session = driver.session(database="neo4j")

        if args.workload == "finbench-sf1":
            schema = inspect_finbench_schema(session)
            print(
                f"== FinBench schema: indexes={len(schema['indexes'])} "
                f"missing_required={len(schema['missing'])} ==",
                flush=True,
            )
            if schema["missing"] and not args.skip_schema_check:
                missing = ", ".join("/".join(item) for item in schema["missing"])
                raise RuntimeError(
                    f"FinBench database is missing required schema: {missing}. Run "
                    f"{NEO4J_ROOT / 'scripts/import/apply_schema.py'} "
                    f"--workload finbench-sf1 --db-dir {workload.db_dir}"
                )

        for idx, query_path in enumerate(queries, start_index):
            rel = rw.rel_path(workload, query_path)
            source_path = query_path
            parameter_setup_path = None
            print(f"[{idx}] {rel}", flush=True)

            if args.query_set == "optimization" and not args.skip_index_setup:
                setup_path = index_setup_path(workload, query_path)
                parameter_setup_path = parameter_index_setup_path(workload, query_path)
                if setup_path is not None:
                    setup_result = run_materialization(
                        session, setup_path, args.fetch_rows, args.timeout
                    )
                    if workload.name == "hetionet":
                        setup_result["query"] = query_path.parent.name
                    results.append(setup_result)
                    print(
                        f"  index_setup {setup_path.relative_to(QUERY_ROOT)} "
                        f"{setup_result['status']} {setup_result.get('seconds', '')}",
                        flush=True,
                    )
                    if setup_result.get("status") != "OK":
                        print(f"  index_setup error: {setup_result.get('stderr') or setup_result.get('error', '')}", flush=True)
                        if setup_result.get("reset_session"):
                            rw.close_neo4j_resource(session)
                            rw.close_neo4j_resource(driver)
                            driver = GraphDatabase.driver(
                                f"bolt://127.0.0.1:{workload.bolt_port}", auth=None
                            )
                            session = driver.session(database="neo4j")
                        continue
                else:
                    if parameter_setup_path is not None:
                        print("  index_setup deferred to each parameter", flush=True)
                    else:
                        print("  index_setup SKIP no matching index/materialization script", flush=True)

            if args.setup_only:
                print("  setup-only: query execution skipped", flush=True)
                continue

            phases = [("warmup", args.warmup_count), ("performance", args.performance_count)]
            active_rounds = [1] if selected_experiment_rows[rel] else sample_rounds
            query_timed_out = False
            for sample_round in active_rounds:
                try:
                    row_count = (
                        len(selected_experiment_rows[rel])
                        if selected_experiment_rows[rel]
                        else selected_param_count(workload, rel, args, sample_round)
                    )
                except Exception as exc:
                    result = {
                        "query": rel,
                        "sample_round": sample_round,
                        "status": "FAIL",
                        "stderr": f"parameter selection error: {type(exc).__name__}: {exc}",
                    }
                    results.append(result)
                    print(f"  round={sample_round} FAIL {exc}", flush=True)
                    continue

                print(f"  round={sample_round} params={row_count}", flush=True)
                round_iteration_averages: list[float] = []
                for phase, iteration_count in phases:
                    for iteration in range(1, iteration_count + 1):
                        iteration_seconds: list[float] = []
                        iteration_failed = False
                        for row_offset, param_row in enumerate(range(args.param_row, args.param_row + row_count)):
                            parameter_override = (
                                parse_experiment_params(workload, rel, selected_experiment_rows[rel][row_offset])
                                if selected_experiment_rows[rel]
                                else (
                                    "{}",
                                    {"id": FINBENCH_TSR_DEFAULT_ID},
                                )
                                if workload.name == "finbench-sf1"
                                and Path(rel).name.startswith("tsr-")
                                else None
                            )
                            if parameter_setup_path is not None:
                                if parameter_override is None:
                                    parameter_override = rw.choose_params(
                                        workload,
                                        rel,
                                        rw.param_map(workload.name),
                                        args.params_file,
                                        args.params_dir,
                                        args.sampled_params_dir,
                                        sample_round,
                                        param_row,
                                    )
                                parameter_setup_result = run_materialization(
                                    session,
                                    parameter_setup_path,
                                    args.fetch_rows,
                                    args.timeout,
                                    parameter_override[1],
                                )
                                parameter_setup_result.update(
                                    {
                                        "query": rel,
                                        "phase": "parameter_index_setup",
                                        "sample_round": sample_round,
                                        "iteration": iteration,
                                        "param_row": param_row,
                                        "display_params": parameter_override[1],
                                    }
                                )
                                results.append(parameter_setup_result)
                                print(
                                    f"    index_setup {phase}#{iteration} row={param_row} "
                                    f"{parameter_setup_result['status']} "
                                    f"{parameter_setup_result.get('seconds', '')}",
                                    flush=True,
                                )
                                if parameter_setup_result.get("status") != "OK":
                                    iteration_failed = True
                                    continue
                            result = rw.run_query_persistent(
                                session,
                                workload,
                                source_path,
                                args.mode,
                                False,
                                plugin_dir,
                                args.fetch_rows,
                                args.params_file,
                                args.params_dir,
                                args.sampled_params_dir,
                                sample_round,
                                param_row,
                                query_timeout_seconds=args.timeout,
                                parameter_override=parameter_override,
                            )
                            result["query"] = rel
                            if workload.name == "hetionet":
                                result["query"] = query_path.parent.name
                            result["sample_round"] = sample_round
                            result["phase"] = phase
                            result["iteration"] = iteration
                            if result.get("status") == "OK" and isinstance(result.get("seconds"), int | float):
                                iteration_seconds.append(float(result["seconds"]))
                            else:
                                iteration_failed = True
                            results.append(result)
                            print(
                                f"    {phase}#{iteration} round={sample_round} row={param_row} "
                                f"{result['status']} {result.get('seconds', '')} {result.get('mode', '')}",
                                flush=True,
                            )
                            if result.get("reset_session"):
                                print("    query timeout: rebuilding Neo4j Bolt driver/session", flush=True)
                                rw.close_neo4j_resource(session)
                                rw.close_neo4j_resource(driver)
                                driver = GraphDatabase.driver(
                                    f"bolt://127.0.0.1:{workload.bolt_port}", auth=None
                                )
                                session = driver.session(database="neo4j")
                            if result.get("status") == "TIMEOUT" and args.stop_query_on_timeout:
                                print(
                                    f"    {rel}: stopping after first timeout by request",
                                    flush=True,
                                )
                                query_timed_out = True
                                break
                        if phase == "performance" and iteration_seconds and not iteration_failed:
                            avg = rw.mean(iteration_seconds)
                            round_iteration_averages.append(avg)
                            print(f"    performance#{iteration} round={sample_round} avg = {avg:.6f}s", flush=True)
                        if query_timed_out:
                            break
                    if query_timed_out:
                        break
                if round_iteration_averages:
                    print(
                        f"  round={sample_round} avg = {rw.mean(round_iteration_averages):.6f}s "
                        f"from {len(round_iteration_averages)} performance iteration(s)",
                        flush=True,
                    )
                if query_timed_out:
                    break
    except Exception as exc:
        results.append({"query": "__workload__", "status": "ERROR", "stderr": str(exc)})
        print(f"ERROR: {exc}", file=sys.stderr)
    finally:
        if session is not None:
            session.close()
        if driver is not None:
            driver.close()
        if process is not None:
            rw.stop_process(process)

    append_setup_csv_fields(results)
    summary_out = rw.default_summary_path(out)
    wide_summary_out = rw.default_wide_summary_path(summary_out)
    summary_rows = rw.build_summary_rows(results)
    wide_fieldnames, wide_rows = rw.build_wide_summary_rows(summary_rows)
    rw.write_csv_results(out, results)
    rw.write_summary_results(summary_out, summary_rows)
    rw.write_wide_summary_results(wide_summary_out, wide_fieldnames, wide_rows)
    ok = sum(1 for item in results if item.get("status") == "OK")
    skipped = sum(1 for item in results if item.get("status") == "SKIP")
    failed = [item for item in results if item.get("status") not in {"OK", "SKIP"}]
    rw.print_wide_summary(wide_fieldnames, wide_rows)
    print(f"wrote {out}")
    print(f"wrote {summary_out}")
    print(f"wrote {wide_summary_out}")
    print(f"summary: ok={ok} skipped={skipped} failed_or_timeout={len(failed)}")
    return 1 if failed else 0


if __name__ == "__main__":
    mp.set_start_method("fork")
    raise SystemExit(main())
