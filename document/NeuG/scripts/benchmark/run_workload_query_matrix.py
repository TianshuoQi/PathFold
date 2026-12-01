#!/usr/bin/env python3
"""Run the official NeuG workload runner in one subprocess per query."""

from __future__ import annotations

import argparse
import csv
import os
import subprocess
import sys
import time
from pathlib import Path


SCRIPT = Path(__file__).resolve()
RUNNER = SCRIPT.with_name("run_workload.py")


def safe_name(query: str) -> str:
    return query.replace("/", "_").replace("\\", "_")


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--query-set", choices=("baseline", "optimization"), required=True)
    parser.add_argument("--workload", required=True)
    parser.add_argument("--queries", required=True)
    parser.add_argument("--db-dir", type=Path, required=True)
    parser.add_argument("--out-dir", type=Path, required=True)
    parser.add_argument("--param-count", type=int, default=1)
    parser.add_argument("--warmup-count", type=int, default=1)
    parser.add_argument("--performance-count", type=int, default=3)
    parser.add_argument("--fetch-rows", type=int, default=0)
    parser.add_argument(
        "--params-dir",
        type=Path,
        help="pass an explicit compatibility parameter directory to run_workload.py",
    )
    parser.add_argument(
        "--experiment-params",
        type=Path,
        help="pass a shared experiment parameter manifest to run_workload.py",
    )
    args = parser.parse_args()

    queries = [item.strip() for item in args.queries.split(",") if item.strip()]
    if not queries:
        parser.error("--queries must contain at least one query")
    args.out_dir.mkdir(parents=True, exist_ok=True)
    run_timestamp = time.strftime("%Y%m%d-%H%M%S")
    status_rows: list[dict[str, object]] = []

    for position, query in enumerate(queries, start=1):
        name = safe_name(query)
        out_path = args.out_dir / f"{name}-{run_timestamp}.csv"
        log_path = args.out_dir / f"{name}-{run_timestamp}.log"
        command = [
            sys.executable,
            str(RUNNER),
            "--query-set",
            args.query_set,
            "--workload",
            args.workload,
            "--mode",
            "execute",
            "--db-dir",
            str(args.db_dir),
            "--query",
            query,
            "--param-count",
            str(args.param_count),
            "--warmup-count",
            str(args.warmup_count),
            "--performance-count",
            str(args.performance_count),
            "--fetch-rows",
            str(args.fetch_rows),
            "--require-version",
            "",
            "--out",
            str(out_path),
        ]
        if args.params_dir is not None:
            command.extend(["--params-dir", str(args.params_dir)])
        if args.experiment_params is not None:
            command.extend(["--experiment-params", str(args.experiment_params)])
        print(f"[{position}/{len(queries)}] running {args.query_set} {query}", flush=True)
        started = time.monotonic()
        with log_path.open("w", encoding="utf-8") as log:
            completed = subprocess.run(
                command,
                stdout=log,
                stderr=subprocess.STDOUT,
                env=os.environ.copy(),
                check=False,
            )
        status_rows.append(
            {
                "query": query,
                "returncode": completed.returncode,
                "elapsed_seconds": f"{time.monotonic() - started:.6f}",
                "result": str(out_path),
                "log": str(log_path),
            }
        )
        print(
            f"[{position}/{len(queries)}] finished {query}: "
            f"returncode={completed.returncode}",
            flush=True,
        )

    status_path = args.out_dir / "matrix-status.csv"
    with status_path.open("w", encoding="utf-8", newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=list(status_rows[0]))
        writer.writeheader()
        writer.writerows(status_rows)
    print(f"wrote {status_path}", flush=True)
    return 1 if any(row["returncode"] != 0 for row in status_rows) else 0


if __name__ == "__main__":
    raise SystemExit(main())
