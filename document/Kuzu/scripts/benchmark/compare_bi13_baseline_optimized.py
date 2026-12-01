#!/usr/bin/env python3
"""Compare Kuzu BI13 baseline and optimized queries on one database."""

from __future__ import annotations

import argparse
import datetime as dt
import hashlib
import importlib.util
import json
import math
import statistics
import sys
import time
from dataclasses import replace
from pathlib import Path
from typing import Any


THIS_DIR = Path(__file__).resolve().parent
KUZU_ROOT = THIS_DIR.parents[1]
REPO_ROOT = KUZU_ROOT.parent
QUERY_ROOT = KUZU_ROOT / "queries"
BASELINE_QUERY = QUERY_ROOT / "baseline" / "ldbc-bi" / "bi-13.cypher"
OPTIMIZED_QUERY = QUERY_ROOT / "optimized" / "ldbc-bi" / "bi-13.cypher"
STATIC_SETUP = QUERY_ROOT / "index" / "ldbc-bi" / "bi13" / "index.cypher"
PARAMETER_SETUP = (
    QUERY_ROOT / "index" / "ldbc-bi" / "bi13" / "parameter.cypher"
)


def load_module(name: str, path: Path):
    spec = importlib.util.spec_from_file_location(name, path)
    if spec is None or spec.loader is None:
        raise RuntimeError(f"cannot load {path}")
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


benchmark = load_module("kuzu_bi13_comparison", THIS_DIR / "run_benchmark.py")
rw = benchmark.rw


def sha256_json(value: object) -> str:
    payload = json.dumps(
        value,
        ensure_ascii=True,
        sort_keys=True,
        separators=(",", ":"),
    ).encode("utf-8")
    return hashlib.sha256(payload).hexdigest()


def write_checkpoint(path: Path, report: dict[str, Any]) -> None:
    temporary = path.with_suffix(path.suffix + ".tmp")
    temporary.write_text(
        json.dumps(report, indent=2, sort_keys=True) + "\n",
        encoding="utf-8",
    )
    temporary.replace(path)


def execute_query(
    conn: object,
    query: str,
    params: dict[str, object],
) -> tuple[dict[str, Any], list[object] | None]:
    started = time.monotonic()
    try:
        raw_result = conn.execute(query, rw.params_used_by(query, params))
        rows, result = rw.materialize_kuzu_result(raw_result, 0)
        elapsed = round(time.monotonic() - started, 6)
        return (
            {
                "status": "OK",
                "seconds": elapsed,
                "rows": len(rows),
                "result_sha256": sha256_json(rows),
                "compile_ms": result.get_compiling_time(),
                "execute_ms": result.get_execution_time(),
            },
            rows,
        )
    except Exception as exc:
        return (
            {
                "status": "FAIL",
                "seconds": round(time.monotonic() - started, 6),
                "error": f"{type(exc).__name__}: {exc}",
            },
            None,
        )


def query_summary(
    executions: list[dict[str, Any]],
    setups: list[dict[str, Any]],
    parameter_count: int,
) -> dict[str, Any]:
    performance = [
        item
        for item in executions
        if item["phase"] == "performance" and item["status"] == "OK"
    ]
    baseline = [
        float(item["seconds"])
        for item in performance
        if item["variant"] == "baseline"
    ]
    optimized = [
        float(item["seconds"])
        for item in performance
        if item["variant"] == "optimized"
    ]
    parameter_setups = [
        float(item["seconds"])
        for item in setups
        if item.get("phase") == "parameter_index_setup"
        and item.get("status") == "OK"
    ]
    baseline_mean = statistics.mean(baseline) if baseline else None
    optimized_mean = statistics.mean(optimized) if optimized else None
    setup_mean = statistics.mean(parameter_setups) if parameter_setups else None
    savings = (
        baseline_mean - optimized_mean
        if baseline_mean is not None and optimized_mean is not None
        else None
    )
    break_even = (
        math.floor(setup_mean / savings) + 1
        if setup_mean is not None and savings is not None and savings > 0
        else None
    )
    per_parameter = []
    for parameter_index in range(1, parameter_count + 1):
        baseline_values = [
            float(item["seconds"])
            for item in performance
            if item["variant"] == "baseline"
            and item["parameter_index"] == parameter_index
        ]
        optimized_values = [
            float(item["seconds"])
            for item in performance
            if item["variant"] == "optimized"
            and item["parameter_index"] == parameter_index
        ]
        if baseline_values and optimized_values:
            baseline_parameter_mean = statistics.mean(baseline_values)
            optimized_parameter_mean = statistics.mean(optimized_values)
            per_parameter.append(
                {
                    "parameter_index": parameter_index,
                    "baseline_mean_seconds": baseline_parameter_mean,
                    "optimized_mean_seconds": optimized_parameter_mean,
                    "speedup": baseline_parameter_mean / optimized_parameter_mean,
                }
            )
    return {
        "baseline_samples": len(baseline),
        "optimized_samples": len(optimized),
        "baseline_mean_seconds": baseline_mean,
        "baseline_median_seconds": statistics.median(baseline) if baseline else None,
        "optimized_mean_seconds": optimized_mean,
        "optimized_median_seconds": statistics.median(optimized) if optimized else None,
        "speedup": (
            baseline_mean / optimized_mean
            if baseline_mean is not None and optimized_mean
            else None
        ),
        "parameter_setup_samples": len(parameter_setups),
        "parameter_setup_mean_seconds": setup_mean,
        "parameter_setup_median_seconds": (
            statistics.median(parameter_setups) if parameter_setups else None
        ),
        "one_shot_seconds": (
            setup_mean + optimized_mean
            if setup_mean is not None and optimized_mean is not None
            else None
        ),
        "break_even_executions": break_even,
        "per_parameter": per_parameter,
    }


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--db-dir", type=Path, required=True)
    parser.add_argument("--experiment-params", type=Path, required=True)
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--param-count", type=int, default=10)
    parser.add_argument("--warmup-count", type=int, default=1)
    parser.add_argument("--performance-count", type=int, default=3)
    parser.add_argument("--threads", type=int, default=16)
    parser.add_argument("--timeout", type=int, default=900)
    args = parser.parse_args()

    if not args.db_dir.is_dir():
        parser.error(f"database directory does not exist: {args.db_dir}")
    if not args.experiment_params.is_file():
        parser.error(f"parameter file does not exist: {args.experiment_params}")
    if args.param_count < 1 or args.performance_count < 1 or args.warmup_count < 0:
        parser.error("invalid parameter or iteration count")

    baseline_text = rw.strip_query(BASELINE_QUERY.read_text(encoding="utf-8"))
    optimized_text = rw.strip_query(OPTIMIZED_QUERY.read_text(encoding="utf-8"))
    parameter_text = rw.strip_query(PARAMETER_SETUP.read_text(encoding="utf-8"))
    workload = replace(
        benchmark.workload_for_query_set("bi-sf1", "baseline"),
        db_dir=args.db_dir,
        threads=args.threads,
    )
    experiment_rows = rw.load_experiment_rows(args.experiment_params)
    selected_rows = rw.experiment_rows_for_query(
        workload, "bi-13.cypher", experiment_rows
    )[: args.param_count]
    if len(selected_rows) != args.param_count:
        parser.error(
            f"expected {args.param_count} BI13 parameter rows, found {len(selected_rows)}"
        )

    args.out.parent.mkdir(parents=True, exist_ok=True)
    report: dict[str, Any] = {
        "database_directory": str(args.db_dir),
        "parameter_file": str(args.experiment_params),
        "started_at": dt.datetime.now().isoformat(),
        "protocol": {
            "same_database": True,
            "same_connection": True,
            "param_count": args.param_count,
            "warmup_count": args.warmup_count,
            "performance_count": args.performance_count,
            "execution_order": "alternating baseline/optimized",
            "parameter_setup_once_per_parameter": True,
            "setup_excluded_from_query_seconds": True,
            "threads": args.threads,
            "timeout_seconds": args.timeout,
        },
        "query_sha256": {
            "baseline": hashlib.sha256(baseline_text.encode()).hexdigest(),
            "optimized": hashlib.sha256(optimized_text.encode()).hexdigest(),
            "static_setup": hashlib.sha256(STATIC_SETUP.read_bytes()).hexdigest(),
            "parameter_setup": hashlib.sha256(parameter_text.encode()).hexdigest(),
        },
        "setups": [],
        "executions": [],
        "comparisons": [],
    }
    write_checkpoint(args.out, report)

    import kuzu

    schema_cache = benchmark.collect_kuzu_schema(args.db_dir)
    db = kuzu.Database(str(args.db_dir), read_only=False)
    conn = kuzu.Connection(db, num_threads=args.threads)
    conn.set_query_timeout(args.timeout * 1000)
    conn.execute("CALL var_length_extend_max_depth=100")

    static_setup = benchmark.run_materialization(
        conn, STATIC_SETUP, 0, schema_cache, query_timeout_seconds=args.timeout
    )
    static_setup["name"] = "initialize_bi13_parameter_index"
    report["setups"].append(static_setup)
    write_checkpoint(args.out, report)
    print(
        f"static setup {static_setup['status']} {static_setup.get('seconds', '')}",
        flush=True,
    )
    if static_setup["status"] != "OK":
        report["fatal_error"] = static_setup.get("error", "static setup failed")
        write_checkpoint(args.out, report)
        return 1

    combined_parameter_text = "\n".join(
        (baseline_text, optimized_text, parameter_text)
    )
    for parameter_index, source_row in enumerate(selected_rows, start=1):
        params, display = rw.parse_experiment_params(
            workload,
            "bi-13.cypher",
            combined_parameter_text,
            source_row,
        )
        setup = benchmark.run_materialization(
            conn,
            PARAMETER_SETUP,
            0,
            schema_cache,
            params,
            args.timeout,
        )
        setup.update(
            {
                "name": "build_bi13_parameter_index",
                "phase": "parameter_index_setup",
                "parameter_index": parameter_index,
                "display_params": display,
            }
        )
        report["setups"].append(setup)
        write_checkpoint(args.out, report)
        print(
            f"param={parameter_index} setup {setup['status']} "
            f"{setup.get('seconds', '')}",
            flush=True,
        )
        if setup["status"] != "OK":
            report["fatal_error"] = setup.get("error", "parameter setup failed")
            write_checkpoint(args.out, report)
            return 1

        for phase, iteration_count in (
            ("warmup", args.warmup_count),
            ("performance", args.performance_count),
        ):
            for iteration in range(1, iteration_count + 1):
                order = (
                    ["baseline", "optimized"]
                    if (13 + parameter_index + iteration) % 2 == 0
                    else ["optimized", "baseline"]
                )
                pair: dict[str, tuple[dict[str, Any], list[object] | None]] = {}
                for variant in order:
                    query = baseline_text if variant == "baseline" else optimized_text
                    result, rows = execute_query(conn, query, params)
                    result.update(
                        {
                            "parameter_index": parameter_index,
                            "phase": phase,
                            "iteration": iteration,
                            "variant": variant,
                            "execution_order": order,
                        }
                    )
                    report["executions"].append(result)
                    pair[variant] = (result, rows)
                    write_checkpoint(args.out, report)
                    print(
                        f"  {phase}#{iteration} {variant} {result['status']} "
                        f"{result['seconds']:.6f}s",
                        flush=True,
                    )
                baseline_result, baseline_rows = pair["baseline"]
                optimized_result, optimized_rows = pair["optimized"]
                equal = (
                    baseline_result["status"] == "OK"
                    and optimized_result["status"] == "OK"
                    and baseline_rows == optimized_rows
                )
                comparison = {
                    "parameter_index": parameter_index,
                    "phase": phase,
                    "iteration": iteration,
                    "baseline_status": baseline_result["status"],
                    "optimized_status": optimized_result["status"],
                    "baseline_rows": baseline_result.get("rows"),
                    "optimized_rows": optimized_result.get("rows"),
                    "baseline_sha256": baseline_result.get("result_sha256"),
                    "optimized_sha256": optimized_result.get("result_sha256"),
                    "results_equal": equal,
                }
                if not equal:
                    comparison["baseline_result"] = baseline_rows
                    comparison["optimized_result"] = optimized_rows
                report["comparisons"].append(comparison)
                write_checkpoint(args.out, report)

    report["completed_at"] = dt.datetime.now().isoformat()
    report["summary"] = query_summary(
        report["executions"], report["setups"], args.param_count
    )
    report["summary"]["all_results_equal"] = all(
        item["results_equal"] for item in report["comparisons"]
    )
    write_checkpoint(args.out, report)
    print(json.dumps(report["summary"], indent=2), flush=True)
    return 0 if report["summary"]["all_results_equal"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
