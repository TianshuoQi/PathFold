#!/usr/bin/env python3
"""Run index maintenance benchmarks across workloads and plot update-cost fits."""

from __future__ import annotations

import argparse
import csv
import datetime
import hashlib
import json
import math
import os
import re
import subprocess
import time
import sys
import tempfile
import textwrap
from dataclasses import dataclass
from pathlib import Path
from typing import Sequence

from exp1_catalog import INC_ROOT, INDEX_ROOT, INDEX_NAMES, QUERY_CATALOG


DEFAULT_PERCENTAGES = (1.0, 2.0, 4.0, 8.0, 16.0)

_DATA_DIR = os.environ.get("PATHFOLD_DATA_DIR")
WORKLOAD_DEFAULT_DATABASES = {
    workload: Path(_DATA_DIR) / name if _DATA_DIR else None
    for workload, name in (
        ("ic", "ic_sf10"),
        ("bi", "bi_sf10"),
        ("finbench", "finbench_sf10"),
        ("lsqb", "lsqb_sf10"),
        ("hetionet", "hetionet"),
    )
}

METRICS = (
    "hot_fill_internal_execution",
    "delete_maintenance",
    "insert_maintenance",
)
RATIO_METRICS = {
    "delete_maintenance_to_hot_fill_internal_execution_percent": (
        "delete",
        "DELETE maintenance",
    ),
    "insert_maintenance_to_hot_fill_internal_execution_percent": (
        "insert",
        "INSERT maintenance",
    ),
}
METRIC_LABELS = {
    "hot_fill_internal_execution": "Hot FILL internal execution",
    "delete_maintenance": "DELETE maintenance",
    "insert_maintenance": "INSERT maintenance",
}

SUMMARY_RE = re.compile(
    r"^\s*SUMMARY\s+(?P<index>[^/\s]+)/(?P<mutation>.+?)\s+"
    r"\((?P<events>\d+)\s+base edges per round,\s+"
    r"(?P<rounds>\d+)\s+measured rounds\)\s*$"
)
STAT_RE = re.compile(
    r"^\s*(?P<label>Hot FILL internal execution|DELETE maintenance|"
    r"INSERT maintenance):\s*(?P<mean>[0-9.eE+-]+)\s+s\s+"
    r"\(sd\s+(?P<sd>[0-9.eE+-]+)\s+s\)\s*$"
)
LEGACY_FILL_STAT_RE = re.compile(r"^\s*FILL:\s*[0-9.eE+-]+\s+s\s+")
FILL_TARGET_RE = re.compile(r"^\s*FILL target(?:\(s\))?:\s*(?P<target>.+?)\s*$")
MAINTENANCE_RATIO_RE = re.compile(
    r"^\s*(?P<operation>DELETE|INSERT) maintenance / "
    r"hot FILL internal execution:\s*"
    r"(?P<value>[0-9.eE+-]+)%\s*$"
)
STAT_KEYS = {label: key for key, label in METRIC_LABELS.items()}


@dataclass(frozen=True)
class BenchmarkResult:
    index: str
    mutation: str
    fill_target: str
    percentage: float
    events: int
    measured_rounds: int
    log_file: Path
    means: dict[str, float]
    standard_deviations: dict[str, float]
    maintenance_to_hot_fill_internal_execution_percent: dict[str, float]
    end_date: str = ""


@dataclass(frozen=True)
class LinearFit:
    slope: float
    intercept: float
    r_squared: float
    rmse: float


def repository_root() -> Path:
    return INC_ROOT.parents[1]


def parse_args(argv: Sequence[str] | None = None) -> argparse.Namespace:
    root = repository_root()
    parser = argparse.ArgumentParser(
        description=(
            "Run tests/inc bench executables at 1, 2, 4, 8 and 16 percent, "
            "then write CSV data and scatter plots with linear-regression fits."
        )
    )
    parser.add_argument(
        "indexes",
        nargs="+",
        metavar="INDEX",
        help="Exp1 index IDs, workload names (bi/ic/lsqb/finbench/hetionet), or all.",
    )
    parser.add_argument(
        "--database",
        type=Path,
        help=(
            "Writable database working copy. Default is the matching SF10 "
            "directory under $PATHFOLD_DATA_DIR "
            "when all selected indexes belong to the same workload."
        ),
    )
    parser.add_argument(
        "--build-dir",
        type=Path,
        default=root / "build",
        help="CMake build directory (default: repository build/).",
    )
    parser.add_argument(
        "--output-dir",
        type=Path,
        default=None,
        help=(
            "Directory for logs, CSV files and plots. Default is "
            "experiment-runs/<workload> for BI, FinBench and Hetionet; otherwise "
            "tests/inc/benchmark_results/<workload>."
        ),
    )
    parser.add_argument(
        "--rounds",
        type=int,
        default=4,
        help=(
            "Total rounds per percentage, including one warmup "
            "(default: 4 = 1 warmup + 3 measured)."
        ),
    )
    parser.add_argument(
        "--percentages",
        type=float,
        nargs="+",
        default=list(DEFAULT_PERCENTAGES),
        metavar="PCT",
        help="Update percentages (default: 1 2 4 8 16).",
    )
    build_group = parser.add_mutually_exclusive_group()
    build_group.add_argument(
        "--build",
        dest="build",
        action="store_true",
        help="Build before running (this is the default; kept for compatibility).",
    )
    build_group.add_argument(
        "--no-build",
        dest="build",
        action="store_false",
        help="Skip the incremental build and use existing bench executables.",
    )
    parser.set_defaults(build=None)
    parser.add_argument(
        "--analyze-only",
        action="store_true",
        help="Do not run benches; reparse the expected logs in OUTPUT_DIR/raw.",
    )
    parser.add_argument(
        "--continue-on-error",
        action="store_true",
        help="Continue with other percentages/indexes after a bench fails.",
    )
    parser.add_argument(
        "--plot-format",
        choices=("png", "pdf", "svg"),
        default="png",
        help="Plot file format (default: %(default)s).",
    )
    parser.add_argument("--end-dates", nargs="+", metavar="YYYY-MM-DD",
                        help="BI13 cutoff dates; default is NEUG_BI13_END_DATE or 2012-11-11.")
    parser.add_argument("--resume", action="store_true",
                        help="Reuse complete logs with matching engine/definitions and successful metadata.")
    parser.add_argument("--mutations", nargs="+", metavar="GROUP",
                        help="Run selected mutation groups of one index; preserve other groups in CSV summaries.")
    parser.add_argument("--list", action="store_true",
                        help="List selected Exp1 queries and their local definitions without opening a database.")
    return parser.parse_args(argv)


def selected_indexes(values: Sequence[str]) -> list[str]:
    if "all" in values:
        if len(values) != 1:
            raise ValueError("'all' cannot be combined with individual indexes")
        return list(INDEX_NAMES)
    selected = []
    for value in values:
        if value in WORKLOAD_DEFAULT_DATABASES:
            selected.extend(index for index, row in QUERY_CATALOG.items() if row[0] == value)
        else:
            index = "bi14a" if value == "bi14" else value
            if index not in QUERY_CATALOG:
                raise ValueError("unknown Exp1 index or workload: " + value)
            selected.append(index)
    return list(dict.fromkeys(selected))


def workload_name(index: str) -> str:
    if index.startswith("ic_"):
        return "ic"
    if index.startswith("finbench_"):
        return "finbench"
    if index.startswith("lsqb_"):
        return "lsqb"
    if index.startswith("hetionet_"):
        return "hetionet"
    return "bi"


def default_database(indexes: Sequence[str]) -> Path:
    workloads = {workload_name(index) for index in indexes}
    if len(workloads) != 1:
        raise ValueError(
            "indexes span multiple workloads; pass --database explicitly"
        )
    database = WORKLOAD_DEFAULT_DATABASES[workloads.pop()]
    if database is None:
        raise ValueError("pass --database or set PATHFOLD_DATA_DIR")
    return database


def default_output_dir(indexes: Sequence[str]) -> Path:
    workloads = {workload_name(index) for index in indexes}
    workload = workloads.pop() if len(workloads) == 1 else "mixed"
    if workload in {"bi", "finbench", "hetionet"}:
        return INC_ROOT.parents[1] / "experiment-runs" / workload
    return INC_ROOT / "benchmark_results" / workload


def percentage_token(percentage: float) -> str:
    return f"{percentage:.6f}".rstrip("0").rstrip(".")


def expected_log(output_dir: Path, index: str, percentage: float,
                 end_date: str = "", mutations: Sequence[str] = ()) -> Path:
    directory = output_dir / "raw" / index
    if mutations:
        directory /= "mutations-" + "-".join(mutations)
    if end_date:
        directory /= end_date
    return directory / f"{index}_{percentage_token(percentage)}pct.log"


def file_sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for data in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(data)
    return digest.hexdigest()


def run_identity(root: Path, build_dir: Path, index: str,
                 executable: Path, end_date: str, rounds: int) -> dict:
    workload, _, directory = QUERY_CATALOG[index]
    definition_root = INDEX_ROOT / workload / directory
    definitions = [definition_root / "index.cypher"]
    if index == "bi13":
        definitions.append(definition_root / "parameter.cypher")
    return {"index": index, "end_date": end_date, "rounds": rounds,
            "maintenance_timing": "callback_plus_source_refresh",
            "fill_baseline_samples_per_group": 1,
            "engine_sha256": file_sha256(build_dir / "src" / "libneug.so"),
            "executable_sha256": file_sha256(executable),
            "definition_sha256": {path.name: file_sha256(path) for path in definitions if path.exists()},
            "head": subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=root, text=True).strip()}


def validate_aligned_result(index: str, end_date: str, rounds: int,
                            results: Sequence[BenchmarkResult], log_file: Path,
                            mutations: Sequence[str] = ()) -> None:
    if index not in ("bi3", "bi4", "bi5", "bi6", "bi9", "bi13", "bi14a", "ic_ic5", "ic_ic14"):
        return
    if index == "ic_ic5":
        expected = {(g, "HASMEMBER(postCount)") for g in ("HASCREATOR", "CONTAINEROF", "HASMEMBER")}
    elif index == "ic_ic14":
        expected = {(g, "KNOWS(ic14_weight_v2)") for g in ("KNOWS", "HASCREATOR", "REPLYOF")}
    elif index == "bi3":
        expected = {("ISLOCATEDIN", "PERSON(countryName)"),
                    ("ISPARTOF", "PERSON(countryName)"),
                    ("REPLYOF", "ROOT_POST()")}
    elif index == "bi4":
        expected = {(g, "BI4_MESSAGE_COUNT()") for g in ("CONTAINEROF", "REPLYOF_COMMENT", "REPLYOF_POST", "HASCREATOR_COMMENT", "HASCREATOR_POST")}
    elif index == "bi5":
        expected = {(g, f"{label}({prop})")
                    for g, prop in (("LIKES", "likeCount"), ("REPLYOF", "replyCount"))
                    for label in ("POST", "COMMENT")}
    elif index == "bi9":
        expected = {("REPLYOF", "ROOT_POST()")}
    elif index == "bi14a":
        expected = {(g, f"KNOWS(bi14_case{c}_{d})")
                    for g, cases in (("HASCREATOR", range(1,5)), ("REPLYOF", (1,2)),
                                     ("LIKES", (3,4)), ("KNOWS", range(1,5)))
                    for c in cases for d in ("fwd", "rev")}
    else:
        expected = ({(group, "PERSON(likeCount)") for group in
                     ("LIKES_POST", "LIKES_COMMENT", "HASCREATOR_POST", "HASCREATOR_COMMENT")} if index == "bi6" else
                {("HASCREATOR_POST", "PERSON(bi13MessageCount)"),
                 ("HASCREATOR_COMMENT", "PERSON(bi13MessageCount)")})
    if mutations:
        known = {g for g, _ in expected}
        if set(mutations) - known:
            raise ValueError(f"unknown mutation groups for {index}: {set(mutations)-known}")
        expected = {(g, t) for g, t in expected if g in mutations}
    actual = {(row.mutation, row.fill_target) for row in results}
    if actual != expected or len(results) != len(expected):
        raise ValueError(f"{log_file}: targets do not match current {index} definitions")
    if any(row.end_date != end_date or row.measured_rounds != rounds - 1 for row in results):
        raise ValueError(f"{log_file}: cutoff date or measured-round count differs")
    text = log_file.read_text()
    if re.search(r"ORACLE .*mismatches=[1-9]|BASE_RESTORED .*equal=0", text):
        raise ValueError(f"{log_file}: oracle or restoration check failed")
    if text.count("BASE_RESTORED ") != len({g for g, _ in expected}):
        raise ValueError(f"{log_file}: incomplete restoration checks")
    if index in ("bi3", "bi5", "bi9"):
        callbacks = [dict(re.findall(r"(\w+)=([^ ]+)", line))
                     for line in text.splitlines() if line.startswith("MAINTENANCE ")]
        if len(callbacks) != 2 * rounds * len(expected) or any(
                int(row["callbacks"]) < 1 for row in callbacks):
            raise ValueError(f"{log_file}: missing maintenance callback records")
        return
    paths = [dict(re.findall(r"(\w+)=([^ ]+)", line))
             for line in text.splitlines() if line.startswith("PATH ")]
    if len(paths) != 2 * rounds * len(expected):
        raise ValueError(f"{log_file}: incomplete physical-table INSERT/DELETE path records")
    for row in paths:
        if int(row["callbacks"]) < 1 or (
                int(row.get("source_refreshes", "0")) == 0 and
                int(row["input_edges"]) < int(row["events"])):
            raise ValueError(f"{log_file}: missing maintenance callback/path")


def executable_path(build_dir: Path, index: str) -> Path:
    if index.startswith("ic_"):
        query_name = index.removeprefix("ic_")
        return build_dir / "tests" / "inc" / "ic" / query_name / f"bench_{index}"
    if index.startswith("lsqb_q"):
        query_name = "q" + index.removeprefix("lsqb_q")
        return build_dir / "tests" / "inc" / "lsqb" / query_name / f"bench_{index}"
    if index.startswith("finbench_"):
        query_name = index.removeprefix("finbench_")
        return build_dir / "tests" / "inc" / "finbench" / query_name / f"bench_{index}"
    if index.startswith("hetionet_"):
        query_name = index.removeprefix("hetionet_")
        return build_dir / "tests" / "inc" / "hetionet" / query_name / f"bench_{index}"
    return build_dir / "tests" / "inc" / "bi" / index / f"bench_{index}"


def build_benches(root: Path, build_dir: Path, indexes: Sequence[str]) -> None:
    targets = [f"bench_{index}" for index in indexes]
    command = [
        "cmake",
        "--build",
        str(build_dir),
        "--parallel", "24",
        "--target",
        *targets,
    ]
    print("Building:", " ".join(command), flush=True)
    subprocess.run(command, cwd=root, check=True)


def run_bench(
    executable: Path,
    database: Path,
    percentage: float,
    rounds: int,
    log_file: Path,
    end_date: str = "",
    mutations: Sequence[str] = (),
) -> bool:
    log_file.parent.mkdir(parents=True, exist_ok=True)
    command = [
        str(executable),
        str(database),
        percentage_token(percentage),
        str(rounds),
        str(log_file),
    ]
    print("\nRunning:", " ".join(command), flush=True)
    environment = os.environ.copy()
    if mutations:
        environment["NEUG_INC_MUTATIONS"] = ",".join(mutations)
    else:
        environment.pop("NEUG_INC_MUTATIONS", None)
    if end_date:
        environment["NEUG_BI13_END_DATE"] = end_date
    def memory_events():
        try:
            group = Path("/proc/self/cgroup").read_text().strip().split("::", 1)[1]
            path = Path("/sys/fs/cgroup") / group.lstrip("/") / "memory.events"
            return dict(line.split() for line in path.read_text().splitlines())
        except (OSError, IndexError):
            return {}
    before_events = memory_events()
    started = time.monotonic()
    process = subprocess.Popen(command, env=environment)
    peak_rss_kib = 0
    last_progress = started
    while process.poll() is None:
        try:
            status = Path(f"/proc/{process.pid}/status").read_text()
            match = re.search(r"^VmRSS:\s+(\d+)", status, re.M)
            if match:
                peak_rss_kib = max(peak_rss_kib, int(match.group(1)))
        except OSError:
            pass
        now = time.monotonic()
        if now - last_progress >= 30:
            print(f"RUN_PROGRESS log={log_file.name} elapsed_s={now-started:.1f} peak_rss_gib={peak_rss_kib/1048576:.2f}", flush=True)
            last_progress = now
        time.sleep(0.25)
    resource_record = {"exit_code": process.returncode, "elapsed_seconds": time.monotonic()-started,
                       "peak_rss_kib_sampled": peak_rss_kib, "memory_events_before": before_events,
                       "memory_events_after": memory_events()}
    log_file.with_suffix(".resources.json").write_text(json.dumps(resource_record, indent=2))
    if process.returncode != 0:
        print(
            f"ERROR: bench exited with status {process.returncode}: {executable}",
            file=sys.stderr,
        )
        return False
    return True


def parse_log(log_file: Path, percentage: float) -> list[BenchmarkResult]:
    if not log_file.is_file():
        raise ValueError(f"benchmark log does not exist: {log_file}")

    results: list[BenchmarkResult] = []
    current: dict[str, object] | None = None
    end_date = ""
    for line in log_file.read_text(encoding="utf-8", errors="replace").splitlines():
        parameter = re.search(r"Definition parameter: endDate=(\d{4}-\d{2}-\d{2})", line)
        if parameter:
            end_date = parameter.group(1)
        summary_match = SUMMARY_RE.match(line)
        if summary_match:
            if current is not None:
                results.append(finish_result(current, percentage, log_file))
            current = {
                "index": summary_match.group("index"),
                "mutation": summary_match.group("mutation"),
                "events": int(summary_match.group("events")),
                "rounds": int(summary_match.group("rounds")),
                "fill_target": "",
                "means": {},
                "sds": {},
                "ratios": {},
                "legacy_external_fill": False,
                "end_date": end_date,
            }
            continue

        if current is None:
            continue
        fill_target_match = FILL_TARGET_RE.match(line)
        if fill_target_match and not current["fill_target"]:
            current["fill_target"] = fill_target_match.group("target")
            continue
        if LEGACY_FILL_STAT_RE.match(line):
            current["legacy_external_fill"] = True
            continue
        maintenance_ratio_match = MAINTENANCE_RATIO_RE.match(line)
        if maintenance_ratio_match:
            ratios = current["ratios"]
            assert isinstance(ratios, dict)
            ratios[maintenance_ratio_match.group("operation").lower()] = float(
                maintenance_ratio_match.group("value")
            )
            continue
        stat_match = STAT_RE.match(line)
        if stat_match:
            key = STAT_KEYS[stat_match.group("label")]
            means = current["means"]
            sds = current["sds"]
            assert isinstance(means, dict) and isinstance(sds, dict)
            means[key] = float(stat_match.group("mean"))
            sds[key] = float(stat_match.group("sd"))

    if current is not None:
        results.append(finish_result(current, percentage, log_file))
    if not results:
        raise ValueError(f"no complete SUMMARY block found in {log_file}")
    return results


def finish_result(
    parsed: dict[str, object], percentage: float, log_file: Path
) -> BenchmarkResult:
    means = parsed["means"]
    sds = parsed["sds"]
    ratios = parsed["ratios"]
    assert (
        isinstance(means, dict) and isinstance(sds, dict) and isinstance(ratios, dict)
    )
    if (
        parsed.get("legacy_external_fill")
        and "hot_fill_internal_execution" not in means
    ):
        raise ValueError(
            f"{log_file} uses legacy outer FILL wall timing; rerun the benchmark "
            "to collect hot internal execution timing"
        )
    missing = [metric for metric in METRICS if metric not in means or metric not in sds]
    if missing:
        raise ValueError(
            f"incomplete SUMMARY block in {log_file}; missing: {', '.join(missing)}"
        )
    return BenchmarkResult(
        index=str(parsed["index"]),
        end_date=str(parsed.get("end_date", "")),
        mutation=str(parsed["mutation"]),
        fill_target=str(parsed["fill_target"]),
        percentage=percentage,
        events=int(parsed["events"]),
        measured_rounds=int(parsed["rounds"]),
        log_file=log_file,
        means={metric: float(means[metric]) for metric in METRICS},
        standard_deviations={metric: float(sds[metric]) for metric in METRICS},
        maintenance_to_hot_fill_internal_execution_percent={
            operation: float(ratios.get(operation, math.nan))
            for operation in ("delete", "insert")
        },
    )


def linear_fit(xs: Sequence[float], ys: Sequence[float]) -> LinearFit:
    if len(xs) != len(ys) or len(xs) < 2:
        raise ValueError("linear regression needs at least two paired points")
    x_mean = sum(xs) / len(xs)
    y_mean = sum(ys) / len(ys)
    denominator = sum((x - x_mean) ** 2 for x in xs)
    if denominator == 0.0:
        raise ValueError("linear regression needs at least two distinct x values")
    slope = sum((x - x_mean) * (y - y_mean) for x, y in zip(xs, ys)) / denominator
    intercept = y_mean - slope * x_mean
    residuals = [y - (slope * x + intercept) for x, y in zip(xs, ys)]
    residual_sum = sum(residual**2 for residual in residuals)
    total_sum = sum((y - y_mean) ** 2 for y in ys)
    r_squared = math.nan if total_sum == 0.0 else 1.0 - residual_sum / total_sum
    rmse = math.sqrt(residual_sum / len(xs))
    return LinearFit(slope, intercept, r_squared, rmse)


def result_groups(
    results: Sequence[BenchmarkResult],
) -> dict[tuple[str, str, str], list[BenchmarkResult]]:
    groups: dict[tuple[str, str, str], list[BenchmarkResult]] = {}
    for result in results:
        groups.setdefault(
            (result.index + ("@" + result.end_date if result.end_date else ""),
             result.mutation, result.fill_target), []
        ).append(result)
    for rows in groups.values():
        rows.sort(key=lambda row: row.percentage)
    return groups


def merge_csv_rows(path: Path, fieldnames: list[str], records: list[dict],
                   partial_mutations: bool = False) -> None:
    """Replace only selected index/date scopes; retain other workload results."""
    def scope(row):
        value = (str(row["index"]), str(row.get("end_date", "")))
        return value + (row["mutation"], row["fill_target"]) if partial_mutations else value
    scopes = {scope(row) for row in records}
    selected = {value[0] for value in scopes}
    previous = []
    if path.exists():
        with path.open(newline="") as stream:
            for row in csv.DictReader(stream):
                old_scope = scope(row)
                if old_scope in scopes:
                    continue
                # Retire unparameterized BI13 results when adding the aligned
                # parameterized message-count definition.
                if not partial_mutations and old_scope[0] in selected and not old_scope[1]:
                    continue
                previous.append(row)
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(path.suffix + ".tmp")
    with temporary.open("w", encoding="utf-8", newline="") as stream:
        writer = csv.DictWriter(stream, fieldnames=fieldnames, extrasaction="ignore", lineterminator="\n")
        writer.writeheader()
        writer.writerows(previous + records)
    temporary.replace(path)


def write_results_csv(results: Sequence[BenchmarkResult], path: Path,
                      partial_mutations: bool = False) -> None:
    fieldnames = ["index", "end_date", "mutation", "fill_target", "percentage",
                  "events", "measured_rounds", "log_file"]
    for metric in METRICS:
        fieldnames.extend((f"{metric}_seconds", f"{metric}_sd_seconds"))
    fieldnames.extend(("delete_maintenance_to_hot_fill_internal_execution_percent",
                       "insert_maintenance_to_hot_fill_internal_execution_percent"))
    records = []
    for result in sorted(results, key=lambda row: (row.index, row.end_date, row.mutation, row.fill_target, row.percentage)):
        row = {"index": result.index, "end_date": result.end_date,
               "mutation": result.mutation, "fill_target": result.fill_target,
               "percentage": result.percentage, "events": result.events,
               "measured_rounds": result.measured_rounds, "log_file": str(result.log_file)}
        for metric in METRICS:
            row[f"{metric}_seconds"] = result.means[metric]
            row[f"{metric}_sd_seconds"] = result.standard_deviations[metric]
        for operation in ("delete", "insert"):
            row[f"{operation}_maintenance_to_hot_fill_internal_execution_percent"] = result.maintenance_to_hot_fill_internal_execution_percent[operation]
        records.append(row)
    merge_csv_rows(path, fieldnames, records, partial_mutations)


def write_linearity_csv(groups: dict[tuple[str, str, str], list[BenchmarkResult]],
                        path: Path, partial_mutations: bool = False) -> dict[tuple[str, str, str, str], LinearFit]:
    fits = {}
    fields = ["index", "end_date", "mutation", "fill_target", "metric", "points",
              "slope_ratio_percent_per_update_percent", "intercept_ratio_percent",
              "r_squared", "rmse_ratio_percent"]
    records = []
    for (index_key, mutation, fill_target), rows in sorted(groups.items()):
        xs = [row.percentage for row in rows]
        if len(set(xs)) < 2:
            continue
        index, _, end_date = index_key.partition("@")
        for metric, (operation, _) in RATIO_METRICS.items():
            ys = [row.maintenance_to_hot_fill_internal_execution_percent[operation] for row in rows]
            fit = linear_fit(xs, ys)
            fits[(index_key, mutation, fill_target, metric)] = fit
            records.append({"index": index, "end_date": end_date,
                "mutation": mutation, "fill_target": fill_target, "metric": metric,
                "points": len(rows), "slope_ratio_percent_per_update_percent": fit.slope,
                "intercept_ratio_percent": fit.intercept, "r_squared": fit.r_squared,
                "rmse_ratio_percent": fit.rmse})
    merge_csv_rows(path, fields, records, partial_mutations)
    return fits


def safe_filename(value: str) -> str:
    name = re.sub(r"[^A-Za-z0-9_.-]+", "_", value).strip("_.")
    return name or "result"


def read_results_csv(path: Path) -> list[BenchmarkResult]:
    """Read the canonical benchmark schema shared by BI and other workloads."""
    results = []
    with path.open(newline="", encoding="utf-8") as stream:
        for row in csv.DictReader(stream):
            percentage = float(row["percentage"])
            results.append(BenchmarkResult(
                index=row["index"], end_date=row.get("end_date", ""),
                mutation=row["mutation"], fill_target=row["fill_target"],
                percentage=int(percentage) if percentage.is_integer() else percentage,
                events=int(row["events"]), measured_rounds=int(row["measured_rounds"]),
                log_file=Path(row["log_file"]),
                means={metric: float(row[f"{metric}_seconds"]) for metric in METRICS},
                standard_deviations={metric: float(row[f"{metric}_sd_seconds"]) for metric in METRICS},
                maintenance_to_hot_fill_internal_execution_percent={
                    op: float(row[f"{op}_maintenance_to_hot_fill_internal_execution_percent"])
                    for op in ("delete", "insert")},
            ))
    return results


def query_summary(results: Sequence[BenchmarkResult]) -> list[dict]:
    """Use the BI summary schema: one row per query and update percentage."""
    if not results or len({(r.index, r.end_date) for r in results}) != 1:
        raise ValueError("A query publication must contain exactly one query/cutoff")
    summary = []
    for percentage in sorted({r.percentage for r in results}):
        points = [r for r in results if r.percentage == percentage]
        worst = {op: max(points, key=lambda r: r.maintenance_to_hot_fill_internal_execution_percent[op])
                 for op in ("delete", "insert")}
        summary.append(dict(
            index=results[0].index, percentage=percentage, targets=len(points),
            delete_max_percent=worst["delete"].maintenance_to_hot_fill_internal_execution_percent["delete"],
            insert_max_percent=worst["insert"].maintenance_to_hot_fill_internal_execution_percent["insert"],
            delete_worst_group=f'{worst["delete"].mutation}/{worst["delete"].fill_target}',
            insert_worst_group=f'{worst["insert"].mutation}/{worst["insert"].fill_target}',
        ))
    return summary


def result_pyplot():
    # Published query directories contain results only; font caches are scratch.
    cache = Path(os.environ.setdefault(
        "MPLCONFIGDIR", str(Path(tempfile.gettempdir()) / "inc-result-matplotlib")))
    cache.mkdir(parents=True, exist_ok=True)
    try:
        import matplotlib
        matplotlib.use("Agg")
        import matplotlib.pyplot as plt
    except ImportError as exc:
        raise RuntimeError("matplotlib is required for benchmark plots") from exc
    return plt


def result_title(value: str, width: int) -> str:
    # Wrap long property lists without abbreviating identifiers or changing data.
    lines = []
    for line in textwrap.wrap(value.replace(",", ", "), width=width,
                              break_long_words=False, break_on_hyphens=False):
        while len(line) > width:
            split = max(line.rfind("_", 0, width), line.rfind("(", 0, width),
                        line.rfind(" ", 0, width))
            split = split + 1 if split > 0 else width
            lines.append(line[:split].rstrip())
            line = line[split:].lstrip()
        lines.append(line)
    return "\n".join(lines)


def plot_query_overview(
    results: Sequence[BenchmarkResult], output_dir: Path, *,
    query_name: str | None = None, dataset: str = "SF10",
    fill_baseline_label: str = "initial FILL",
    plot_formats: Sequence[str] = ("png", "pdf"),
    group_baselines: dict[tuple[str, str, str], str] | None = None,
    note: str | None = None,
    warmups: int = 1,
    title_name: str | None = None,
) -> list[Path]:
    """The BI query figure: one panel per update group/materialized target."""
    query_summary(results)  # Reject mixed queries/cutoffs before drawing.
    repetitions = {r.measured_rounds for r in results}
    if len(repetitions) != 1:
        raise ValueError("A query figure needs a consistent measurement count")
    measurements = next(iter(repetitions))
    plt = result_pyplot()
    groups = list(result_groups(results).items())
    requested = sorted({r.percentage for r in results})
    name = query_name or results[0].index
    columns = min(len(groups), 4 if len(groups) > 6 else 2)
    lines = math.ceil(len(groups) / columns)
    heading = f"{title_name or name.upper()} | {dataset.upper()}"
    counts = f"{warmups} warmup{'s' if warmups != 1 else ''} + {measurements} measurements"
    heading += ("\n" if len(heading + ' | ' + counts) > 48 * columns else " | ") + counts
    extra_height = (0.3 * (heading.count("\n") +
                           max(result_title(key[2], 40).count("\n") for key, _ in groups))
                    if columns == 1 else 0)
    figure, axes = plt.subplots(lines, columns, squeeze=False,
                                figsize=(5.0 * columns, 3.6 * lines + extra_height))
    for axis, ((_, mutation, target), points) in zip(axes.flat, groups):
        baseline = (group_baselines or {}).get((points[0].index, mutation, target), fill_baseline_label)
        for operation, color in [("delete", "#2864b4"), ("insert", "#d27522")]:
            ys = [r.maintenance_to_hot_fill_internal_execution_percent[operation] for r in points]
            errors = [100 * r.standard_deviations[f"{operation}_maintenance"] /
                      r.means["hot_fill_internal_execution"] for r in points]
            axis.errorbar([r.percentage for r in points], ys, yerr=errors,
                          marker="o", markersize=4, capsize=3, color=color,
                          linewidth=1.3, label=operation.upper())
        axis.axhline(10, color="#9b3e3e", linestyle="--", linewidth=1, label="10% target")
        axis.set(title=f"{mutation}\n{result_title(target, 40)}",
                 xlabel="Updated base edges (%)",
                 ylabel=f"Maintenance / {baseline} (%)",
                 xlim=(0, max(requested) * 1.07), ylim=(0, None))
        axis.set_xticks(requested)
        axis.grid(alpha=0.25, linestyle=":")
        axis.legend(fontsize=8, frameon=False)
    for axis in list(axes.flat)[len(groups):]:
        axis.set_visible(False)
    figure.suptitle(heading, fontsize=15)
    note = note or (f"Error bars: ±1 maintenance SD; one {fill_baseline_label} baseline per target, "
                    "reused across all updates.")
    if columns == 1:
        note = textwrap.fill(note, width=65)
    figure.text(0.5, 0.005, note, ha="center", va="bottom", fontsize=9)
    figure.tight_layout(rect=(0, 0.06 if columns == 1 else 0.02, 1, 0.98))
    plots = output_dir / "plots"
    plots.mkdir(parents=True, exist_ok=True)
    paths = []
    for extension in plot_formats:
        path = plots / f"{safe_filename(name)}_update_percentages.{extension}"
        figure.savefig(path, dpi=180)
        paths.append(path)
    plt.close(figure)
    return paths


def plot_results(
    groups: dict[tuple[str, str, str], list[BenchmarkResult]],
    fits: dict[tuple[str, str, str, str], LinearFit],
    output_dir: Path,
    plot_format: str,
    fill_baseline_label: str = "hot FILL internal execution",
    display_names: dict[str, str] | None = None,
    group_baselines: dict[tuple[str, str, str], str] | None = None,
) -> list[Path]:
    plt = result_pyplot()

    plot_dir = output_dir / "plots"
    plot_dir.mkdir(parents=True, exist_ok=True)
    paths: list[Path] = []
    colors = {"delete": "tab:blue", "insert": "tab:orange"}

    for (index, mutation, fill_target), rows in sorted(groups.items()):
        baseline = (group_baselines or {}).get((index, mutation, fill_target), fill_baseline_label)
        xs = [row.percentage for row in rows]
        if len(set(xs)) < 2:
            continue
        fig, axis = plt.subplots(figsize=(7.2, 5.2))
        for metric, (operation, label_prefix) in RATIO_METRICS.items():
            fit = fits[(index, mutation, fill_target, metric)]
            ys = [
                row.maintenance_to_hot_fill_internal_execution_percent[operation]
                for row in rows
            ]
            r2_text = (
                "undefined" if math.isnan(fit.r_squared) else f"{fit.r_squared:.4f}"
            )
            axis.scatter(
                xs,
                ys,
                color=colors[operation],
                label=(
                    f"{label_prefix} / {baseline} " f"(R²={r2_text})"
                ),
                zorder=3,
            )
            fit_xs = [min(xs), max(xs)]
            fit_ys = [fit.slope * x + fit.intercept for x in fit_xs]
            axis.plot(
                fit_xs,
                fit_ys,
                "--",
                color=colors[operation],
                alpha=0.85,
            )
        name = (display_names or {}).get(index, index)
        axis.set_title(result_title(f"{name} / {mutation} / {fill_target}", 76))
        axis.set_xlabel("Updated base edges (%)")
        axis.set_ylabel(f"Index maintenance / {baseline} (%)")
        axis.set_xticks(xs)
        axis.grid(True, linestyle=":", alpha=0.5)
        axis.legend(frameon=False, fontsize=9)
        fig.tight_layout()
        path = plot_dir / (
            f"{safe_filename(name)}_{safe_filename(mutation)}_"
            f"{safe_filename(fill_target)}.{plot_format}"
        )
        fig.savefig(path, dpi=220)
        plt.close(fig)
        paths.append(path)
    return paths


def publish_query_results(
    results: Sequence[BenchmarkResult], output_dir: Path, *,
    query_name: str | None = None, dataset: str = "SF10",
    plot_formats: Sequence[str] = ("png", "pdf"),
    group_baselines: dict[tuple[str, str, str], str] | None = None,
    plot_note: str | None = None,
    warmups: int = 1,
    title_name: str | None = None,
) -> list[dict]:
    """Publish BI-format tables and both standard figure types for any workload."""
    summary = query_summary(results)
    output_dir.mkdir(parents=True, exist_ok=True)
    write_results_csv(results, output_dir / "benchmark_results.csv")
    with (output_dir / "summary.csv").open("w", newline="", encoding="utf-8") as stream:
        writer = csv.DictWriter(stream, fieldnames=list(summary[0]), lineterminator="\n")
        writer.writeheader()
        writer.writerows(summary)
    groups = result_groups(results)
    fits = write_linearity_csv(groups, output_dir / "linearity.csv")
    names = {key[0]: query_name or results[0].index for key in groups}
    for extension in plot_formats:
        plot_results(groups, fits, output_dir, extension,
                     fill_baseline_label="initial FILL (per session)", display_names=names,
                     group_baselines=group_baselines)
    plot_query_overview(results, output_dir, query_name=query_name, dataset=dataset,
                        plot_formats=plot_formats, group_baselines=group_baselines, note=plot_note,
                        warmups=warmups, title_name=title_name)
    return summary


def validate_args(args: argparse.Namespace) -> tuple[list[str], list[float]]:
    indexes = selected_indexes(args.indexes)
    if args.end_dates and "bi13" not in indexes:
        raise ValueError("--end-dates requires bi13")
    if args.end_dates:
        args.end_dates = list(dict.fromkeys(args.end_dates))
        for value in args.end_dates:
            if datetime.date.fromisoformat(value).isoformat() != value:
                raise ValueError("end dates must use YYYY-MM-DD")
    if args.resume and args.analyze_only:
        raise ValueError("--resume and --analyze-only cannot be combined")
    args.mutations = list(dict.fromkeys(args.mutations or []))
    if args.mutations and (len(indexes) != 1 or
            any(not re.fullmatch(r"[A-Za-z0-9_]+", name) for name in args.mutations)):
        raise ValueError("--mutations requires one index and alphanumeric/underscore group names")
    if args.resume and set(indexes) - {"bi3", "bi4", "bi5", "bi6", "bi9", "bi13", "bi14a", "ic_ic5", "ic_ic14"}:
        raise ValueError("--resume currently validates BI and IC results only")
    if args.database is None:
        args.database = default_database(indexes)
    if args.rounds < 2:
        raise ValueError("--rounds must be at least 2 (round 1 is warmup)")
    if not args.percentages:
        raise ValueError("at least one percentage is required")
    percentages = list(dict.fromkeys(args.percentages))
    if any(
        not math.isfinite(value) or value <= 0.0 or value > 100.0
        for value in percentages
    ):
        raise ValueError("percentages must be finite and in the range (0, 100]")
    if len(percentages) < 2:
        raise ValueError("at least two distinct percentages are needed for regression")
    if not args.analyze_only and not args.database.is_dir():
        raise ValueError(f"database directory does not exist: {args.database}")
    if args.build is True and args.analyze_only:
        raise ValueError("--build and --analyze-only cannot be used together")
    return indexes, percentages


def main(argv: Sequence[str] | None = None) -> int:
    args = parse_args(argv)
    try:
        if args.list:
            for index in selected_indexes(args.indexes):
                workload, paper_query, directory = QUERY_CATALOG[index]
                definition = INDEX_ROOT / workload / directory / "index.cypher"
                print(f"{workload}\t{paper_query}\t{index}\t{definition}")
            return 0
        indexes, percentages = validate_args(args)
    except ValueError as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 2

    root = repository_root()
    build_dir = args.build_dir.resolve()
    output_dir = (
        args.output_dir.resolve()
        if args.output_dir is not None
        else default_output_dir(indexes).resolve()
    )
    output_dir.mkdir(parents=True, exist_ok=True)

    try:
        if not args.analyze_only and args.build is not False:
            build_benches(root, build_dir, indexes)
    except subprocess.CalledProcessError as exc:
        print(f"ERROR: build failed with status {exc.returncode}", file=sys.stderr)
        return exc.returncode or 1

    results: list[BenchmarkResult] = []
    failures = 0
    for index in indexes:
        executable = executable_path(build_dir, index)
        if not args.analyze_only and not os.access(executable, os.X_OK):
            print(
                f"ERROR: executable is missing or not executable: {executable}\n"
                f"Build it first or run again without --no-build.",
                file=sys.stderr,
            )
            if not args.continue_on_error:
                return 2
            failures += 1
            continue

        dates = (args.end_dates or [os.environ.get("NEUG_BI13_END_DATE", "2012-11-11")]) if index == "bi13" else [""]
        for end_date in dates:
            identity = run_identity(root, build_dir, index, executable, end_date, args.rounds) if not args.analyze_only else None
            if identity is not None:
                identity["mutations"] = args.mutations
            for percentage in percentages:
                log_file = expected_log(output_dir, index, percentage, end_date, args.mutations)
                metadata_file = log_file.with_suffix(".meta.json")
                try:
                    reused = False
                    if args.resume and log_file.exists() and metadata_file.exists():
                        saved = json.loads(metadata_file.read_text())
                        matches = all(saved.get(key) == identity[key] for key in
                                      ("index", "end_date", "rounds", "engine_sha256", "definition_sha256",
                                       "maintenance_timing", "fill_baseline_samples_per_group"))
                        matches = matches and identity["executable_sha256"] in (
                            saved.get("executable_sha256"), saved.get("compatible_executable_sha256"))
                        matches = matches and saved.get("mutations", []) == args.mutations
                        if matches and saved.get("exit_code") == 0 and saved.get("log_sha256") == file_sha256(log_file):
                            parsed = parse_log(log_file, percentage)
                            validate_aligned_result(index, end_date, args.rounds, parsed, log_file, args.mutations)
                            print("Reusing verified result:", log_file, flush=True)
                            reused = True
                    if not args.analyze_only and not reused:
                        if not run_bench(executable, args.database.resolve(), percentage,
                                         args.rounds, log_file, end_date, args.mutations):
                            raise ValueError(f"benchmark failed: {log_file}")
                        parsed = parse_log(log_file, percentage)
                        validate_aligned_result(index, end_date, args.rounds, parsed, log_file, args.mutations)
                        saved = dict(identity, percentage=percentage, exit_code=0,
                                     log_sha256=file_sha256(log_file),
                                     database=str(args.database.resolve()))
                        metadata_file.write_text(json.dumps(saved, indent=2))
                    elif args.analyze_only:
                        parsed = parse_log(log_file, percentage)
                        validate_aligned_result(index, end_date, args.rounds, parsed, log_file, args.mutations)
                    if any(row.index != index for row in parsed):
                        raise ValueError(f"unexpected index in {log_file}")
                    results.extend(parsed)
                except (ValueError, OSError) as exc:
                    print(f"ERROR: {exc}", file=sys.stderr)
                    failures += 1
                    if not args.continue_on_error:
                        return 1

    if not results:
        print("ERROR: no benchmark results were collected", file=sys.stderr)
        return 1

    results_csv = output_dir / "benchmark_results.csv"
    linearity_csv = output_dir / "linearity.csv"
    write_results_csv(results, results_csv, bool(args.mutations))
    groups = result_groups(results)
    fits = write_linearity_csv(groups, linearity_csv, bool(args.mutations))
    try:
        plot_paths = plot_results(groups, fits, output_dir, args.plot_format)
    except (RuntimeError, ValueError) as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1

    print(f"\nWrote raw measurements: {results_csv}")
    print(f"Wrote regression analysis: {linearity_csv}")
    print(f"Wrote {len(plot_paths)} plot(s) under: {output_dir / 'plots'}")
    if failures:
        print(
            f"Completed with {failures} failed benchmark/log item(s).", file=sys.stderr
        )
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
