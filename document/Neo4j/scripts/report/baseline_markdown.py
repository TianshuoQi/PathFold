#!/usr/bin/env python3
"""Build a Markdown table from Neo4j baseline details.csv files."""

from __future__ import annotations

import argparse
import csv
import json
import math
import re
import statistics
from collections import defaultdict
from pathlib import Path
from typing import Any


def percentile(values: list[float], pct: float) -> float:
    ordered = sorted(values)
    if not ordered:
        return math.nan
    if len(ordered) == 1:
        return ordered[0]
    rank = (len(ordered) - 1) * pct
    low = math.floor(rank)
    high = math.ceil(rank)
    if low == high:
        return ordered[low]
    weight = rank - low
    return ordered[low] * (1 - weight) + ordered[high] * weight


def fmt(value: float | None) -> str:
    if value is None or math.isnan(value):
        return ""
    return f"{value:.6f}"


def md_escape(value: object) -> str:
    return str(value).replace("|", "\\|").replace("\n", " ")


def load_metadata(run_dir: Path) -> dict[str, Any]:
    path = run_dir / "metadata.json"
    if not path.exists():
        return {}
    return json.loads(path.read_text(encoding="utf-8"))


def load_details(run_dir: Path) -> list[dict[str, str]]:
    path = run_dir / "details.csv"
    if not path.exists():
        return load_details_from_log(run_dir)
    with path.open("r", encoding="utf-8-sig", newline="") as handle:
        return list(csv.DictReader(handle, delimiter="|"))


LOG_DETAIL_RE = re.compile(
    r"^\[[^\]]+\]\s+"
    r"(?P<query>\S+)\s+"
    r"(?P<phase>warmup|performance)#(?P<iteration>\d+)\s+"
    r"param=(?P<param_index>\d+)/(?P<param_total>\d+)\s+"
    r"source=(?P<source>.*?)\s+"
    r"status=(?P<status>\S+)\s+"
    r"time=(?P<time_seconds>\S+)"
)


def load_details_from_log(run_dir: Path) -> list[dict[str, str]]:
    path = run_dir / "run.log"
    if not path.exists():
        raise FileNotFoundError(f"details.csv and run.log not found in {run_dir}")

    rows: list[dict[str, str]] = []
    group_counts: dict[tuple[str, str, str, str], int] = defaultdict(int)
    for line in path.read_text(encoding="utf-8", errors="replace").splitlines():
        match = LOG_DETAIL_RE.match(line)
        if not match:
            continue
        data = match.groupdict()
        source = data["source"]
        source_file = ""
        source_line = ""
        if source and source != ":":
            source_file, sep, source_line = source.rpartition(":")
            if not sep:
                source_file = source
                source_line = ""
        param_query = Path(source_file).stem if source_file else ""
        count_key = (data["query"], data["phase"], data["iteration"], source_file)
        group_counts[count_key] += 1
        rows.append(
            {
                "query": data["query"],
                "phase": data["phase"],
                "iteration": data["iteration"],
                "param_index": data["param_index"],
                "param_total": data["param_total"],
                "sample_index": str(group_counts[count_key]),
                "source_file": source_file,
                "source_line": source_line,
                "param_query": param_query,
                "status": data["status"],
                "time_seconds": data["time_seconds"],
                "params": "",
                "error": "",
            }
        )
    return rows


def source_group(row: dict[str, str]) -> str:
    return row.get("param_query") or row.get("source_file") or "no-params"


def source_file(row: dict[str, str]) -> str:
    return row.get("source_file") or ""


def sample_key(row: dict[str, str]) -> tuple[int, int]:
    def as_int(text: str, fallback: int) -> int:
        try:
            return int(text)
        except Exception:
            return fallback
    return (as_int(row.get("sample_index", ""), 0), as_int(row.get("param_index", ""), 0))


def summarize_run(run_dir: Path, hide_all_failed_groups: bool = False) -> tuple[dict[str, Any], list[dict[str, object]]]:
    metadata = load_metadata(run_dir)
    rows = load_details(run_dir)
    groups: dict[tuple[str, str, str], list[dict[str, str]]] = defaultdict(list)
    for row in rows:
        if row.get("phase") != "performance":
            continue
        key = (row.get("query", ""), source_group(row), source_file(row))
        groups[key].append(row)

    summary_rows: list[dict[str, object]] = []
    for (query, group, src_file), items in sorted(groups.items()):
        ok_items = [row for row in items if row.get("status") == "OK" and row.get("time_seconds") not in {"", None}]
        if hide_all_failed_groups and not ok_items and items:
            continue
        times = [float(row["time_seconds"]) for row in ok_items]
        ordered_items = sorted(items, key=sample_key)
        time_cells: list[str] = []
        for row in ordered_items:
            status = row.get("status", "")
            seconds = row.get("time_seconds", "")
            if status == "OK" and seconds != "":
                time_cells.append(f"{float(seconds):.6f}")
            else:
                time_cells.append(status or "NA")
        avg = statistics.mean(times) if times else math.nan
        median = statistics.median(times) if times else math.nan
        p95 = percentile(times, 0.95) if times else math.nan
        stdev = statistics.stdev(times) if len(times) > 1 else (0.0 if times else math.nan)
        summary_rows.append(
            {
                "query": query,
                "param_group": group,
                "source_file": src_file,
                "param_count": len({(row.get("source_file"), row.get("source_line"), row.get("sample_index"), row.get("param_index")) for row in items}),
                "ok_count": len(ok_items),
                "fail_count": len(items) - len(ok_items),
                "avg": fmt(avg),
                "min": fmt(min(times) if times else math.nan),
                "max": fmt(max(times) if times else math.nan),
                "median": fmt(median),
                "p95": fmt(p95),
                "stdev": fmt(stdev),
                "times": time_cells,
            }
        )
    return metadata, summary_rows


def render(run_dirs: list[Path], hide_all_failed_groups: bool = False) -> str:
    lines: list[str] = ["# Neo4j Baseline Timing Report", ""]
    for run_dir in run_dirs:
        metadata, rows = summarize_run(run_dir, hide_all_failed_groups=hide_all_failed_groups)
        workload = metadata.get("workload", "unknown")
        run_id = metadata.get("run_id", run_dir.name)
        command = metadata.get("command", "")
        lines.extend(
            [
                f"## {md_escape(workload)} - {md_escape(run_id)}",
                "",
                f"- Run dir: `{run_dir}`",
                (
                    "- Detail source: `details.csv`"
                    if (run_dir / "details.csv").exists()
                    else "- Detail source: `run.log` recovery; `details.csv` was not written, so this may be a partial interrupted run"
                ),
                f"- Mode: `{metadata.get('mode', '')}`",
                f"- Warmup count: `{metadata.get('warmup_count', '')}`",
                f"- Performance count: `{metadata.get('performance_count', '')}`",
                f"- Command: `{md_escape(command)}`" if command else "- Command: ``",
                "",
            ]
        )
        max_params = max((len(row["times"]) for row in rows), default=0)
        param_headers = [f"param_{idx}(s)" for idx in range(1, max_params + 1)]
        base_headers = [
            "query",
            "param_group",
            "source_file",
            "params",
            "ok",
            "fail",
            "avg(s)",
            "min(s)",
            "max(s)",
            "median(s)",
            "p95(s)",
            "stdev(s)",
        ]
        headers = base_headers + param_headers
        aligns = ["---", "---", "---", "---:", "---:", "---:", "---:", "---:", "---:", "---:", "---:", "---:"] + ["---:"] * max_params
        lines.append("| " + " | ".join(headers) + " |")
        lines.append("| " + " | ".join(aligns) + " |")
        if not rows:
            lines.append("| " + " | ".join(["_none_", "", "", "0", "0", "0", "", "", "", "", "", ""] + [""] * max_params) + " |")
        for row in rows:
            param_values = list(row["times"]) + [""] * (max_params - len(row["times"]))
            lines.append(
                "| "
                + " | ".join(
                    [
                        md_escape(row["query"]),
                        md_escape(row["param_group"]),
                        md_escape(row["source_file"]),
                        str(row["param_count"]),
                        str(row["ok_count"]),
                        str(row["fail_count"]),
                        str(row["avg"]),
                        str(row["min"]),
                        str(row["max"]),
                        str(row["median"]),
                        str(row["p95"]),
                        str(row["stdev"]),
                    ]
                    + [md_escape(value) for value in param_values]
                )
                + " |"
            )
        lines.append("")
    return "\n".join(lines)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("run_dirs", type=Path, nargs="+", help="run directories containing details.csv and metadata.json")
    parser.add_argument("--out", type=Path, default=None, help="write Markdown report here")
    parser.add_argument("--hide-all-failed-groups", action="store_true", help="hide query/parameter groups where every performance execution failed")
    args = parser.parse_args()

    markdown = render(args.run_dirs, hide_all_failed_groups=args.hide_all_failed_groups)
    if args.out is None:
        print(markdown)
    else:
        args.out.parent.mkdir(parents=True, exist_ok=True)
        args.out.write_text(markdown + "\n", encoding="utf-8")
        print(args.out)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
