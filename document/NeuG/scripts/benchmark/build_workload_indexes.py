#!/usr/bin/env python3
"""Build one shared NeuG index set per SF10 workload and record timings."""

from __future__ import annotations

import argparse
import csv
import datetime as dt
import json
import subprocess
import sys
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import run_workload as rw


@dataclass(frozen=True)
class IndexGroup:
    setup: str
    serves: tuple[str, ...]


PLANS: dict[str, tuple[IndexGroup, ...]] = {
    "lsqb": (
        IndexGroup("lsqb/q1/index.cypher", ("q1",)),
        IndexGroup("lsqb/q2/index.cypher", ("q2",)),
        IndexGroup("lsqb/q4/index.cypher", ("q4",)),
        IndexGroup("lsqb/q5/index.cypher", ("q5",)),
        IndexGroup("lsqb/q6/index.cypher", ("q6",)),
        IndexGroup("lsqb/q7/index.cypher", ("q7",)),
        IndexGroup("lsqb/q8/index.cypher", ("q8",)),
    ),
    "bi": (
        # BI3 creates countryName and ROOT_POST, reused by BI4/9/10/11.
        IndexGroup("ldbc-bi/bi3/index.cypher", ("bi3", "bi4", "bi9", "bi10", "bi11")),
        IndexGroup("ldbc-bi/bi5/index.cypher", ("bi5",)),
        IndexGroup("ldbc-bi/bi6/index.cypher", ("bi6",)),
        IndexGroup("ldbc-bi/bi13/index.cypher", ("bi13",)),
        IndexGroup("ldbc-bi/bi14/index.cypher", ("bi14",)),
    ),
    "finbench": (
        IndexGroup("finbench/tcr6/index.cypher", ("tcr6",)),
        IndexGroup("finbench/tcr7/index.cypher", ("tcr7",)),
        IndexGroup("finbench/tcr9/index.cypher", ("tcr9",)),
        IndexGroup("finbench/tcr10/index.cypher", ("tcr10",)),
        IndexGroup("finbench/tcr11/index.cypher", ("tcr11",)),
        IndexGroup("finbench/tcr13/index.cypher", ("tcr13",)),
    ),
}


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--db-root", type=Path, required=True)
    parser.add_argument("--results-dir", type=Path, required=True)
    parser.add_argument("--threads", type=int, default=64)
    parser.add_argument(
        "--workloads",
        nargs="+",
        choices=tuple(PLANS),
        default=list(PLANS),
    )
    parser.add_argument("--expected-branch", default="perf/index-build-performance")
    parser.add_argument("--expected-commit")
    parser.add_argument(
        "--checkpoint-each",
        action="store_true",
        help="checkpoint after every canonical setup so a native crash loses only the active setup",
    )
    parser.add_argument(
        "--allow-existing",
        action="store_true",
        help="allow an already indexed database when resuming with --skip-setups",
    )
    parser.add_argument(
        "--skip-setups",
        nargs="*",
        default=[],
        help="canonical setup paths to skip because they are already persisted",
    )
    return parser.parse_args()


def git_value(*args: str) -> str:
    return subprocess.check_output(
        ["git", "-C", str(rw.LOCAL_NEUG_ROOT), *args], text=True
    ).strip()


def verify_source(args: argparse.Namespace) -> dict[str, str]:
    branch = git_value("branch", "--show-current")
    commit = git_value("rev-parse", "HEAD")
    if branch != args.expected_branch:
        raise RuntimeError(f"NeuG branch is {branch!r}, expected {args.expected_branch!r}")
    if args.expected_commit and commit != args.expected_commit:
        raise RuntimeError(f"NeuG commit is {commit}, expected {args.expected_commit}")
    return {
        "branch": branch,
        "commit": commit,
        "neug_root": str(rw.LOCAL_NEUG_ROOT),
        "build_dir": str(rw.LOCAL_NEUG_BUILD),
    }


def database_bytes(path: Path) -> int:
    return sum(item.stat().st_size for item in path.rglob("*") if item.is_file())


def show_indexes(conn: object) -> list[object]:
    result = rw.execute_neug(conn, "CALL show_indexes() RETURN *", {}, "update")
    return [rw.json_safe(row) for row in rw.materialize_rows(result, 0)]


def write_reports(results_dir: Path, metadata: dict[str, Any], rows: list[dict[str, Any]]) -> None:
    results_dir.mkdir(parents=True, exist_ok=True)
    payload = {"metadata": metadata, "index_builds": rows}
    (results_dir / "index-build.json").write_text(
        json.dumps(payload, indent=2, ensure_ascii=True) + "\n", encoding="utf-8"
    )

    columns = [
        "workload", "setup", "serves_queries", "status", "seconds",
        "statement_count", "checkpoint_seconds", "error",
    ]
    with (results_dir / "index-build.csv").open("w", newline="", encoding="utf-8") as handle:
        writer = csv.DictWriter(handle, fieldnames=columns, extrasaction="ignore")
        writer.writeheader()
        for row in rows:
            csv_row = dict(row)
            csv_row["serves_queries"] = ",".join(row.get("serves_queries", []))
            writer.writerow(csv_row)

    lines = [
        "# NeuG SF10 index-build report",
        "",
        f"- Branch: `{metadata['source']['branch']}`",
        f"- Commit: `{metadata['source']['commit']}`",
        f"- Build directory: `{metadata['source']['build_dir']}`",
        f"- Threads: `{metadata['threads']}`",
        f"- Started: `{metadata['started_at']}`",
        f"- Updated: `{metadata['updated_at']}`",
        "",
        "| Workload | Canonical setup | Queries served | Status | Setup seconds | Checkpoint seconds |",
        "|---|---|---|---:|---:|---:|",
    ]
    for row in rows:
        lines.append(
            f"| {row['workload']} | `{row['setup']}` | "
            f"{', '.join(row['serves_queries'])} | {row['status']} | "
            f"{row.get('seconds', '')} | {row.get('checkpoint_seconds', '')} |"
        )
    lines.extend(["", "## Workload totals", ""])
    for workload, summary in metadata.get("workload_summaries", {}).items():
        lines.append(
            f"- `{workload}`: setup sum `{summary['setup_seconds_sum']:.6f}s`, "
            f"wall `{summary['wall_seconds']:.6f}s`, database "
            f"`{summary['bytes_before']}` -> `{summary['bytes_after']}` bytes, "
            f"catalog entries `{summary['catalog_entries_after']}`."
        )
    (results_dir / "index-build.md").write_text("\n".join(lines) + "\n", encoding="utf-8")


def main() -> int:
    args = parse_args()
    source = verify_source(args)
    neug = rw.import_local_neug(None)
    binding = Path(sys.modules["neug_py_bind"].__file__).resolve()
    source["binding"] = str(binding)

    metadata: dict[str, Any] = {
        "source": source,
        "threads": args.threads,
        "checkpoint_each": args.checkpoint_each,
        "skip_setups": args.skip_setups,
        "db_root": str(args.db_root.resolve()),
        "started_at": dt.datetime.now(dt.timezone.utc).isoformat(),
        "updated_at": dt.datetime.now(dt.timezone.utc).isoformat(),
        "workload_summaries": {},
    }
    rows: list[dict[str, Any]] = []
    write_reports(args.results_dir, metadata, rows)

    for workload in args.workloads:
        db_dir = (args.db_root / f"{workload}-base").resolve()
        if not db_dir.is_dir():
            raise RuntimeError(f"missing database directory: {db_dir}")
        bytes_before = database_bytes(db_dir)
        print(f"[{workload}] opening {db_dir} with {args.threads} threads", flush=True)
        db, conn = rw.open_neug_database(
            neug,
            str(db_dir),
            False,
            args.threads,
            checkpoint_on_close=not args.checkpoint_each,
        )
        workload_started = time.monotonic()
        try:
            indexes_before = show_indexes(conn)
            if indexes_before and not args.allow_existing:
                raise RuntimeError(
                    f"{workload} database already has {len(indexes_before)} catalog entries; "
                    "refusing to mix a second build into it"
                )
            for group in PLANS[workload]:
                if group.setup in args.skip_setups:
                    print(f"[{workload}] skipping persisted {group.setup}", flush=True)
                    continue
                setup_path = rw.QUERY_ROOT / "index" / group.setup
                print(
                    f"[{workload}] building {group.setup} for {','.join(group.serves)}",
                    flush=True,
                )
                row: dict[str, Any] = {
                    "workload": workload,
                    "setup": group.setup,
                    "serves_queries": list(group.serves),
                    "status": "RUNNING",
                }
                rows.append(row)
                metadata["updated_at"] = dt.datetime.now(dt.timezone.utc).isoformat()
                write_reports(args.results_dir, metadata, rows)
                result = rw.run_index_setup(
                    conn,
                    setup_path,
                    fetch_rows=0,
                    params={},
                    phase="index_build",
                )
                row.update(result)
                if result["status"] == "OK" and args.checkpoint_each:
                    checkpoint_started = time.monotonic()
                    rw.materialize_rows(
                        rw.execute_neug(conn, "CHECKPOINT", {}, "update"),
                        0,
                    )
                    row["checkpoint_seconds"] = round(
                        time.monotonic() - checkpoint_started, 6
                    )
                metadata["updated_at"] = dt.datetime.now(dt.timezone.utc).isoformat()
                write_reports(args.results_dir, metadata, rows)
                print(
                    f"[{workload}] {result['status']} in {result.get('seconds', 0)}s",
                    flush=True,
                )
                if result["status"] != "OK":
                    raise RuntimeError(f"index setup failed: {group.setup}: {result.get('error')}")
            indexes_after = show_indexes(conn)
        finally:
            rw.close_if_possible(conn)
            rw.close_if_possible(db)

        metadata["workload_summaries"][workload] = {
            "setup_seconds_sum": sum(
                float(row.get("seconds", 0)) for row in rows
                if row["workload"] == workload and row["status"] == "OK"
            ),
            "wall_seconds": time.monotonic() - workload_started,
            "bytes_before": bytes_before,
            "bytes_after": database_bytes(db_dir),
            "catalog_entries_before": len(indexes_before),
            "catalog_entries_after": len(indexes_after),
        }
        metadata["updated_at"] = dt.datetime.now(dt.timezone.utc).isoformat()
        write_reports(args.results_dir, metadata, rows)

    metadata["completed_at"] = dt.datetime.now(dt.timezone.utc).isoformat()
    metadata["updated_at"] = metadata["completed_at"]
    write_reports(args.results_dir, metadata, rows)
    print(f"reports: {args.results_dir.resolve()}", flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
