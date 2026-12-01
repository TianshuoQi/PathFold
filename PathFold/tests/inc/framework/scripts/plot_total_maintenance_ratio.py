#!/usr/bin/env python3
"""Plot total maintenance / total build ratios for benchmark CSV output."""

from __future__ import annotations

import argparse
import csv
import os
import sys
from collections import defaultdict
from pathlib import Path
from typing import Sequence

from exp1_catalog import QUERY_CATALOG


WORKLOAD_ORDER = ("ldbc_ic", "ldbc_bi", "finbench", "hetionet", "lsqb")
DEFAULT_RESULT_ROOT = Path(__file__).resolve().parents[2] / "benchmark_results"


def workload_name(index: str) -> str:
    if index.startswith("ic_"):
        return "ldbc_ic"
    if index.startswith("finbench_"):
        return "finbench"
    if index.startswith("hetionet_"):
        return "hetionet"
    if index.startswith("lsqb_"):
        return "lsqb"
    return "ldbc_bi"


def parse_args(argv: Sequence[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description=(
            "Draw log-log line plots where x is event-edge percentage and y is "
            "total maintenance / total hot FILL build time."
        )
    )
    parser.add_argument(
        "series",
        nargs="*",
        help=(
            "Series to include. With --group-by workload, use ldbc_ic, "
            "ldbc_bi, finbench, hetionet, lsqb. With --group-by index, use "
            "benchmark index names such as bi5 bi6. If omitted, all series "
            "in the CSV are considered."
        ),
    )
    parser.add_argument(
        "--csv",
        type=Path,
        nargs="+",
        default=None,
        help=(
            "Input benchmark_results.csv path(s). By default use the latest "
            "dated publication per workload, falling back to a legacy root CSV."
        ),
    )
    parser.add_argument(
        "--group-by",
        choices=("workload", "index"),
        default="workload",
        help="Aggregate rows by workload or individual benchmark index.",
    )
    parser.add_argument(
        "--output",
        type=Path,
        default=DEFAULT_RESULT_ROOT / "summary" / "plots" / "total_maintenance_ratio.png",
        help="Output plot path.",
    )
    parser.add_argument(
        "--format",
        choices=("png", "pdf", "svg"),
        default=None,
        help="Plot format. Defaults to output suffix.",
    )
    parser.add_argument(
        "--top",
        type=int,
        default=None,
        help=(
            "Select the top N benchmarks by total maintenance / total build "
            "at the largest available percentage."
        ),
    )
    parser.add_argument(
        "--summary-csv",
        type=Path,
        default=None,
        help="Optional path for the aggregated summary CSV.",
    )
    parser.add_argument("--end-date", help="Select one BI13 cutoff when parameterized results are present.")
    return parser.parse_args(argv)


def default_csv_paths() -> list[Path]:
    paths = []
    for workload in sorted(DEFAULT_RESULT_ROOT.iterdir()):
        if not workload.is_dir() or workload.name == "outdated":
            continue
        batches = sorted((p for p in workload.iterdir()
                          if p.is_dir() and len(p.name) == 8 and p.name.isdigit()), reverse=True)
        found = []
        for batch in batches:
            found = sorted(batch.glob("*/benchmark_results.csv"))
            if not found and (batch / "benchmark_results.csv").is_file():
                found = [batch / "benchmark_results.csv"]
            if found:
                break
        if not found and (workload / "benchmark_results.csv").is_file():
            found = [workload / "benchmark_results.csv"]
        paths.extend(found)
    return paths


def load_totals(
    csv_paths: Sequence[Path],
    series: Sequence[str],
    group_by: str,
    end_date: str | None = None,
):
    selected = set(series)
    totals = defaultdict(
        lambda: {
            "build": 0.0,
            "delete": 0.0,
            "insert": 0.0,
            "rows": 0,
        }
    )
    paths = list(csv_paths) if csv_paths is not None else default_csv_paths()
    if not paths:
        raise ValueError(
            "no benchmark_results.csv found under tests/inc/benchmark_results"
        )
    for csv_path in paths:
        with csv_path.open("r", encoding="utf-8", newline="") as source:
            reader = csv.DictReader(source)
            for row in reader:
                index = row["index"]
                if index not in QUERY_CATALOG:
                    continue
                name = workload_name(index) if group_by == "workload" else index
                if selected and name not in selected:
                    continue
                parameter = row.get("end_date", "")
                if parameter:
                    if end_date is None:
                        raise ValueError("Parameterized results require --end-date; do not sum different BI13 definitions")
                    if parameter != end_date:
                        continue
                percentage = float(row["percentage"])
                key = (name, percentage)
                totals[key]["build"] += float(
                    row["hot_fill_internal_execution_seconds"]
                )
                totals[key]["delete"] += float(row["delete_maintenance_seconds"])
                totals[key]["insert"] += float(row["insert_maintenance_seconds"])
                totals[key]["rows"] += 1
    return totals


def available_series(totals, group_by: str) -> list[str]:
    names = {name for name, _ in totals}
    if group_by == "workload":
        ordered = [name for name in WORKLOAD_ORDER if name in names]
        ordered.extend(sorted(names - set(ordered)))
        return ordered
    return sorted(names)


def select_series(
    totals,
    requested: Sequence[str],
    top: int | None,
    group_by: str,
) -> list[str]:
    names = available_series(totals, group_by)
    if requested:
        names = [name for name in requested if name in names]
    if top is None:
        return names
    scored = []
    for name in names:
        percentages = [
            percentage for key_name, percentage in totals if key_name == name
        ]
        if not percentages:
            continue
        percentage = max(percentages)
        row = totals[(name, percentage)]
        if row["build"] <= 0.0:
            continue
        ratio = (row["delete"] + row["insert"]) / row["build"]
        scored.append((ratio, name))
    scored.sort(reverse=True)
    return [name for _, name in scored[:top]]


def write_summary(path: Path, totals, names: Sequence[str], group_by: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding="utf-8", newline="") as target:
        writer = csv.DictWriter(
            target, lineterminator="\n",
            fieldnames=[
                group_by,
                "percentage",
                "rows",
                "total_build_seconds",
                "total_delete_maintenance_seconds",
                "total_insert_maintenance_seconds",
                "total_maintenance_seconds",
                "total_maintenance_to_total_build",
            ],
        )
        writer.writeheader()
        for name in names:
            for percentage in sorted(p for key_name, p in totals if key_name == name):
                row = totals[(name, percentage)]
                maintenance = row["delete"] + row["insert"]
                ratio = maintenance / row["build"] if row["build"] > 0.0 else 0.0
                writer.writerow(
                    {
                        group_by: name,
                        "percentage": percentage,
                        "rows": row["rows"],
                        "total_build_seconds": row["build"],
                        "total_delete_maintenance_seconds": row["delete"],
                        "total_insert_maintenance_seconds": row["insert"],
                        "total_maintenance_seconds": maintenance,
                        "total_maintenance_to_total_build": ratio,
                    }
                )


def main(argv: Sequence[str] | None = None) -> int:
    args = parse_args(argv)
    args.csv = args.csv or default_csv_paths()
    missing_csvs = [path for path in args.csv if not path.is_file()]
    if missing_csvs:
        print(
            "ERROR: CSV does not exist: "
            + ", ".join(str(path) for path in missing_csvs),
            file=sys.stderr,
        )
        return 2

    try:
        totals = load_totals(args.csv, args.series, args.group_by, args.end_date)
    except ValueError as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 2
    names = select_series(totals, args.series, args.top, args.group_by)
    missing = [name for name in args.series if not any(k[0] == name for k in totals)]
    if missing:
        print(
            "ERROR: no rows found for series: " + ", ".join(missing),
            file=sys.stderr,
        )
        return 2
    if not names:
        print("ERROR: no benchmark rows selected", file=sys.stderr)
        return 2
    if args.summary_csv is not None:
        write_summary(args.summary_csv, totals, names, args.group_by)

    mpl_cache = args.output.parent / ".matplotlib"
    mpl_cache.mkdir(parents=True, exist_ok=True)
    os.environ.setdefault("MPLCONFIGDIR", str(mpl_cache))
    try:
        import matplotlib

        matplotlib.use("Agg")
        import matplotlib.pyplot as plt
    except ImportError as exc:
        print(f"ERROR: matplotlib is required: {exc}", file=sys.stderr)
        return 1

    args.output.parent.mkdir(parents=True, exist_ok=True)
    fig, axis = plt.subplots(figsize=(7.6, 5.4))
    for name in names:
        percentages = sorted(
            percentage for key_name, percentage in totals if key_name == name
        )
        xs = []
        ys = []
        for percentage in percentages:
            row = totals[(name, percentage)]
            maintenance = row["delete"] + row["insert"]
            if row["build"] <= 0.0 or maintenance <= 0.0:
                continue
            xs.append(percentage)
            ys.append(maintenance / row["build"])
        if xs:
            axis.plot(
                xs,
                ys,
                marker="o",
                linewidth=1.8,
                markersize=5,
                label=name,
            )

    axis.set_xscale("log", base=2)
    axis.set_yscale("log")
    axis.set_xlabel("Event-edge update ratio (%)")
    axis.set_ylabel("Total maintenance / total hot FILL build")
    axis.grid(True, which="both", linestyle=":", alpha=0.45)
    axis.legend(frameon=False)
    fig.tight_layout()
    plot_format = args.format or args.output.suffix.lstrip(".") or "png"
    fig.savefig(args.output, dpi=220, format=plot_format)
    plt.close(fig)

    print("Selected series: " + ", ".join(names))
    if args.summary_csv is not None:
        print(f"Wrote summary: {args.summary_csv}")
    print(f"Wrote plot: {args.output}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
