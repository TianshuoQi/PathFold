#!/usr/bin/env python3
"""Run paired NeuG baseline/FILL-rewriter latency diagnostics.

This diagnostic requires a NeuG build that implements the
``NEUG_DISABLE_INDEX_REWRITE`` runtime switch.  Current builds without that
switch must use ``run_workload.py`` with separate clean baseline and optimized
database copies instead.
"""

from __future__ import annotations

import argparse
import csv
import json
import math
import os
import statistics
import sys
import time
from dataclasses import replace
from pathlib import Path
from typing import Any


def configure_glog_before_neug_load() -> None:
    level = "2"
    for index, argument in enumerate(sys.argv):
        if argument == "--glog-minloglevel" and index + 1 < len(sys.argv):
            level = sys.argv[index + 1]
        elif argument.startswith("--glog-minloglevel="):
            level = argument.split("=", 1)[1]
    os.environ["GLOG_minloglevel"] = level


configure_glog_before_neug_load()

import run_workload as rw  # noqa: E402


def rewrite_disable_supported() -> bool:
    source_root = rw.LOCAL_NEUG_ROOT / "src"
    if not source_root.is_dir():
        return False
    marker = b"NEUG_DISABLE_INDEX_REWRITE"
    for path in source_root.rglob("*.cpp"):
        try:
            if marker in path.read_bytes():
                return True
        except OSError:
            continue
    return False


def percentile(values: list[float], fraction: float) -> float:
    ordered = sorted(values)
    index = max(0, math.ceil(fraction * len(ordered)) - 1)
    return ordered[index]


def result_key(rows: list[object]) -> str:
    return json.dumps(rw.json_safe(rows), sort_keys=True, separators=(",", ":"))


def tagged_query(query: str, variant: str) -> str:
    return f"// paired-diagnostic-{variant}\n{query}"


def execute_variant(
    conn: object,
    prepared: dict[str, Any],
    variant: str,
) -> tuple[list[object], float]:
    if variant == "baseline":
        os.environ["NEUG_DISABLE_INDEX_REWRITE"] = "1"
    else:
        os.environ.pop("NEUG_DISABLE_INDEX_REWRITE", None)
    started = time.perf_counter_ns()
    result = rw.execute_neug(
        conn,
        prepared["runnable"],
        prepared["params"],
        prepared["access_mode"],
    )
    rows = rw.materialize_rows(result, 0)
    return rows, (time.perf_counter_ns() - started) / 1_000.0


def parameter_overrides(
    workload: rw.Workload,
    rel: str,
    experiment_path: Path | None,
    param_count: int,
) -> list[tuple[dict[str, object], dict[str, object]]]:
    rows = []
    if experiment_path is not None:
        rows = rw.experiment_rows_for_query(
            workload,
            rel,
            rw.load_experiment_rows(experiment_path),
        )
    if rows:
        return [
            rw.parse_experiment_params(workload, rel, row)
            for row in rows[:param_count]
        ]
    params = rw.default_params_for(workload.name)
    return [(params, dict(params))]


def prepare_variant(
    workload: rw.Workload,
    path: Path,
    override: tuple[dict[str, object], dict[str, object]],
    variant: str,
) -> dict[str, Any]:
    prepared, error = rw.prepare_query_run(
        workload,
        path,
        "execute",
        False,
        None,
        None,
        None,
        1,
        1,
        parameter_override=override,
    )
    if error is not None or prepared is None:
        raise RuntimeError(f"cannot prepare {variant}: {error}")
    prepared["runnable"] = tagged_query(prepared["runnable"], variant)
    return prepared


def write_csv(
    path: Path,
    rows: list[dict[str, object]],
    fieldnames: list[str] | None = None,
) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    columns = fieldnames or (list(rows[0]) if rows else [])
    if not columns:
        raise ValueError(f"cannot infer CSV columns for empty output: {path}")
    with path.open("w", encoding="utf-8", newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=columns)
        writer.writeheader()
        writer.writerows(rows)


def run_query(
    conn: object,
    baseline_workload: rw.Workload,
    optimized_workload: rw.Workload,
    query_name: str,
    experiment_path: Path | None,
    param_count: int,
    warmup_count: int,
    performance_count: int,
) -> tuple[list[dict[str, object]], dict[str, object]]:
    baseline_path = rw.resolve_one_query(baseline_workload, query_name)
    optimized_path = rw.resolve_one_query(optimized_workload, query_name)
    baseline_rel = rw.rel_path(baseline_workload, baseline_path)
    overrides = parameter_overrides(
        baseline_workload,
        baseline_rel,
        experiment_path,
        param_count,
    )

    drop_info = rw.drop_all_indexes(conn)
    if drop_info["errors"]:
        raise RuntimeError(f"failed to clear indexes: {drop_info['errors']}")
    setup_path = rw.index_setup_path(optimized_workload, optimized_path)
    if setup_path is None:
        raise RuntimeError(f"missing FILL setup for {query_name}")
    setup = rw.run_index_setup(conn, setup_path, 0)
    if setup.get("status") != "OK":
        raise RuntimeError(f"FILL setup failed for {query_name}: {setup}")
    index_rows = rw.materialize_rows(
        rw.execute_neug(conn, "CALL show_indexes() RETURN *", {}, "update"),
        0,
    )

    pairs = [
        (
            prepare_variant(baseline_workload, baseline_path, override, "baseline"),
            prepare_variant(optimized_workload, optimized_path, override, "optimized"),
        )
        for override in overrides
    ]
    expected: list[str] = []
    for baseline, optimized in pairs:
        baseline_rows, _ = execute_variant(conn, baseline, "baseline")
        optimized_rows, _ = execute_variant(conn, optimized, "optimized")
        if result_key(baseline_rows) != result_key(optimized_rows):
            raise RuntimeError(
                f"result mismatch for {query_name}: "
                f"baseline={baseline_rows!r} optimized={optimized_rows!r}"
            )
        expected.append(result_key(baseline_rows))

    for iteration in range(warmup_count):
        order = ("baseline", "optimized") if iteration % 2 == 0 else ("optimized", "baseline")
        for parameter_index, (baseline, optimized) in enumerate(pairs):
            variants = {"baseline": baseline, "optimized": optimized}
            for variant in order:
                rows, _ = execute_variant(conn, variants[variant], variant)
                if result_key(rows) != expected[parameter_index]:
                    raise RuntimeError(f"warmup result changed for {query_name}")

    samples: list[dict[str, object]] = []
    paired: dict[tuple[int, int], dict[str, float]] = {}
    for iteration in range(1, performance_count + 1):
        order = ("baseline", "optimized") if iteration % 2 else ("optimized", "baseline")
        for parameter_index, (baseline, optimized) in enumerate(pairs, start=1):
            variants = {"baseline": baseline, "optimized": optimized}
            for order_position, variant in enumerate(order, start=1):
                rows, elapsed_us = execute_variant(conn, variants[variant], variant)
                if result_key(rows) != expected[parameter_index - 1]:
                    raise RuntimeError(f"performance result changed for {query_name}")
                samples.append(
                    {
                        "query": rw.csv_query_name(baseline_rel),
                        "parameter_index": parameter_index,
                        "iteration": iteration,
                        "order_position": order_position,
                        "variant": variant,
                        "time_us": f"{elapsed_us:.3f}",
                        "result_rows": len(rows),
                    }
                )
                paired.setdefault((parameter_index, iteration), {})[variant] = elapsed_us

    baseline_times = [float(row["time_us"]) for row in samples if row["variant"] == "baseline"]
    optimized_times = [float(row["time_us"]) for row in samples if row["variant"] == "optimized"]
    paired_speedups = [
        values["baseline"] / values["optimized"]
        for values in paired.values()
    ]
    summary: dict[str, object] = {
        "query": rw.csv_query_name(baseline_rel),
        "parameters": len(overrides),
        "samples_per_variant": len(baseline_times),
        "result_rows": len(json.loads(expected[0])),
        "baseline_median_us": f"{statistics.median(baseline_times):.3f}",
        "optimized_median_us": f"{statistics.median(optimized_times):.3f}",
        "baseline_p95_us": f"{percentile(baseline_times, 0.95):.3f}",
        "optimized_p95_us": f"{percentile(optimized_times, 0.95):.3f}",
        "median_paired_speedup": f"{statistics.median(paired_speedups):.6f}",
        "setup_seconds": setup["seconds"],
        "fill_indexes": ";".join(str(row[1]) for row in index_rows if len(row) >= 2),
    }
    return samples, summary


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--workload",
        choices=sorted(rw.WORKLOADS),
        default="finbench-sf1",
    )
    parser.add_argument("--queries", required=True, help="comma-separated query names")
    parser.add_argument("--db-dir", type=Path, required=True, help="disposable writable database copy")
    parser.add_argument("--out-dir", type=Path, required=True)
    parser.add_argument("--param-count", type=int, default=1)
    parser.add_argument("--warmup-count", type=int, default=1)
    parser.add_argument("--performance-count", type=int, default=1)
    parser.add_argument(
        "--continue-on-error",
        action="store_true",
        help="record a failed query and continue with the remaining query list",
    )
    parser.add_argument("--glog-minloglevel", default="2")
    parser.add_argument("--require-version", default="")
    args = parser.parse_args()
    if args.param_count < 1 or args.warmup_count < 0 or args.performance_count < 1:
        parser.error("counts must be positive; --warmup-count may be zero")
    if not args.db_dir.is_dir():
        parser.error(f"database directory does not exist: {args.db_dir}")
    if not rewrite_disable_supported():
        parser.error(
            "the selected NeuG source does not implement "
            "NEUG_DISABLE_INDEX_REWRITE; paired same-database results would "
            "run both variants through the rewriter. Use run_workload.py on "
            "separate clean database copies"
        )

    base = replace(rw.WORKLOADS[args.workload], db_dir=args.db_dir)
    baseline = rw.workload_for_query_set(base, "baseline")
    optimized = rw.workload_for_query_set(base, "optimization")
    experiment_path = rw.DEFAULT_EXPERIMENT_PARAMS.get(args.workload)
    neug_module = rw.import_local_neug(args.require_version)
    db, conn = rw.open_neug_database(
        neug_module,
        str(args.db_dir),
        False,
        base.threads,
    )
    all_samples: list[dict[str, object]] = []
    summaries: list[dict[str, object]] = []
    failures: list[dict[str, object]] = []
    try:
        for query_name in [item.strip() for item in args.queries.split(",") if item.strip()]:
            print(f"running paired diagnostic: {query_name}", flush=True)
            try:
                samples, summary = run_query(
                    conn,
                    baseline,
                    optimized,
                    query_name,
                    experiment_path,
                    args.param_count,
                    args.warmup_count,
                    args.performance_count,
                )
            except Exception as exc:
                if not args.continue_on_error:
                    raise
                failure = {
                    "query": query_name,
                    "error_type": type(exc).__name__,
                    "error": str(exc),
                }
                failures.append(failure)
                print(json.dumps(failure, sort_keys=True), flush=True)
                continue
            all_samples.extend(samples)
            summaries.append(summary)
            print(json.dumps(summary, sort_keys=True), flush=True)
    finally:
        os.environ.pop("NEUG_DISABLE_INDEX_REWRITE", None)
        rw.close_if_possible(conn)
        rw.close_if_possible(db)

    timestamp = time.strftime(rw.RUN_TIMESTAMP_FORMAT)
    samples_path = args.out_dir / f"paired-{timestamp}-samples.csv"
    summary_path = args.out_dir / f"paired-{timestamp}-summary.csv"
    failures_path = args.out_dir / f"paired-{timestamp}-failures.csv"
    write_csv(
        samples_path,
        all_samples,
        [
            "query",
            "parameter_index",
            "iteration",
            "order_position",
            "variant",
            "time_us",
            "result_rows",
        ],
    )
    write_csv(
        summary_path,
        summaries,
        [
            "query",
            "parameters",
            "samples_per_variant",
            "result_rows",
            "baseline_median_us",
            "optimized_median_us",
            "baseline_p95_us",
            "optimized_p95_us",
            "median_paired_speedup",
            "setup_seconds",
            "fill_indexes",
        ],
    )
    write_csv(failures_path, failures, ["query", "error_type", "error"])
    print(f"wrote {samples_path}", flush=True)
    print(f"wrote {summary_path}", flush=True)
    print(f"wrote {failures_path}", flush=True)
    return 1 if failures else 0


if __name__ == "__main__":
    raise SystemExit(main())
