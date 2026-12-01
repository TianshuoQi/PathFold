#!/usr/bin/env python3
"""Render per-parameter timing tables from Neo4j benchmark results CSV files."""

from __future__ import annotations

import argparse
import csv
import json
import math
import statistics
import sys
from collections import defaultdict
from pathlib import Path


def fmt_seconds(value: float | None, precision: int) -> str:
    if value is None or math.isnan(value):
        return ""
    return f"{value:.{precision}f}"


def md_escape(value: object) -> str:
    return str(value).replace("|", "\\|").replace("\n", " ")


def read_rows(path: Path) -> list[dict[str, str]]:
    with path.open("r", encoding="utf-8-sig", newline="") as handle:
        return list(
            csv.DictReader(
                handle,
                quotechar="'",
                doublequote=False,
                escapechar="\\",
            )
        )


def result_status(row: dict[str, str]) -> str:
    """Infer status from the results column written by scripts/benchmark/run_workload.py."""
    text = row.get("results", "").strip()
    if not text:
        return "OK" if row.get("time_seconds") else "UNKNOWN"
    try:
        value = json.loads(text)
    except json.JSONDecodeError:
        return "UNKNOWN"
    if isinstance(value, list) and value and isinstance(value[0], dict):
        status = value[0].get("status")
        if status in {"SKIP", "TIMEOUT", "FAIL", "ERROR"}:
            return str(status)
    return "OK"


def as_int(text: str, fallback: int = 0) -> int:
    try:
        return int(text)
    except Exception:
        return fallback


def as_float(text: str) -> float | None:
    try:
        return float(text)
    except Exception:
        return None


def natural_query_key(query: str) -> tuple[str, int, str]:
    prefix = "".join(ch for ch in query if not ch.isdigit())
    digits = "".join(ch for ch in query if ch.isdigit())
    return (prefix, int(digits) if digits else -1, query)


def summarize(
    paths: list[Path],
    phase: str,
    rounds: set[int] | None,
    queries: set[str] | None,
    precision: int,
) -> list[dict[str, object]]:
    grouped: dict[tuple[str, int], dict[int, list[float]]] = defaultdict(lambda: defaultdict(list))
    statuses: dict[tuple[str, int], dict[int, list[str]]] = defaultdict(lambda: defaultdict(list))

    for path in paths:
        for row in read_rows(path):
            if row.get("phase") != phase:
                continue
            query = row.get("query", "")
            if queries is not None and query not in queries:
                continue
            sample_round = as_int(row.get("sample_round", ""), 0)
            if rounds is not None and sample_round not in rounds:
                continue
            param_index = as_int(row.get("parameter_index", ""), 0)
            if not query or sample_round <= 0 or param_index <= 0:
                continue
            status = result_status(row)
            statuses[(query, sample_round)][param_index].append(status)
            seconds = as_float(row.get("time_seconds", ""))
            if status == "OK" and seconds is not None:
                grouped[(query, sample_round)][param_index].append(seconds)

    summary_rows: list[dict[str, object]] = []
    for (query, sample_round), by_param in sorted(grouped.items(), key=lambda item: (natural_query_key(item[0][0]), item[0][1])):
        param_indices = sorted(set(by_param) | set(statuses[(query, sample_round)]))
        param_values: dict[int, float | None] = {}
        param_cells: dict[int, str] = {}
        for param_index in param_indices:
            values = by_param.get(param_index, [])
            if values:
                mean_value = statistics.mean(values)
                param_values[param_index] = mean_value
                param_cells[param_index] = fmt_seconds(mean_value, precision)
            else:
                param_values[param_index] = None
                cell_statuses = statuses[(query, sample_round)].get(param_index, [])
                param_cells[param_index] = ",".join(sorted(set(cell_statuses))) if cell_statuses else ""
        ok_values = [value for value in param_values.values() if value is not None]
        summary_rows.append(
            {
                "query": query,
                "sample_round": sample_round,
                "avg": statistics.mean(ok_values) if ok_values else math.nan,
                "min": min(ok_values) if ok_values else math.nan,
                "max": max(ok_values) if ok_values else math.nan,
                "param_cells": param_cells,
            }
        )
    return summary_rows


def render_markdown(rows: list[dict[str, object]], precision: int, include_round: bool, param_count: int | None) -> str:
    max_param = param_count or max(
        (max(row["param_cells"].keys()) for row in rows if row["param_cells"]),
        default=0,
    )
    headers = ["query"]
    if include_round:
        headers.append("round")
    headers.extend(["avg(s)", "min(s)", "max(s)"])
    headers.extend(f"param_{idx}(s)" for idx in range(1, max_param + 1))

    aligns = ["---"]
    if include_round:
        aligns.append("---:")
    aligns.extend(["---:", "---:", "---:"])
    aligns.extend(["---:"] * max_param)

    lines = [
        "| " + " | ".join(headers) + " |",
        "| " + " | ".join(aligns) + " |",
    ]
    for row in rows:
        cells = [md_escape(row["query"])]
        if include_round:
            cells.append(str(row["sample_round"]))
        cells.extend(
            [
                fmt_seconds(row["avg"], precision),
                fmt_seconds(row["min"], precision),
                fmt_seconds(row["max"], precision),
            ]
        )
        param_cells: dict[int, str] = row["param_cells"]
        cells.extend(param_cells.get(idx, "") for idx in range(1, max_param + 1))
        lines.append("| " + " | ".join(cells) + " |")
    return "\n".join(lines)


def render_csv(rows: list[dict[str, object]], precision: int, include_round: bool, param_count: int | None) -> str:
    max_param = param_count or max(
        (max(row["param_cells"].keys()) for row in rows if row["param_cells"]),
        default=0,
    )
    headers = ["query"]
    if include_round:
        headers.append("round")
    headers.extend(["avg(s)", "min(s)", "max(s)"])
    headers.extend(f"param_{idx}(s)" for idx in range(1, max_param + 1))

    output = sys.stdout
    # csv.writer needs a real file object; use an in-memory list to keep this
    # function side-effect free for callers that want to write to --out.
    import io

    handle = io.StringIO()
    writer = csv.writer(handle)
    writer.writerow(headers)
    for row in rows:
        cells: list[str] = [str(row["query"])]
        if include_round:
            cells.append(str(row["sample_round"]))
        cells.extend(
            [
                fmt_seconds(row["avg"], precision),
                fmt_seconds(row["min"], precision),
                fmt_seconds(row["max"], precision),
            ]
        )
        param_cells: dict[int, str] = row["param_cells"]
        cells.extend(param_cells.get(idx, "") for idx in range(1, max_param + 1))
        writer.writerow(cells)
    _ = output
    return handle.getvalue().rstrip("\r\n")


def parse_int_set(text: str | None) -> set[int] | None:
    if text is None or text.strip() == "":
        return None
    values: set[int] = set()
    for part in text.split(","):
        token = part.strip()
        if not token:
            continue
        if "-" in token:
            start_text, end_text = token.split("-", 1)
            start = int(start_text)
            end = int(end_text)
            if start > end:
                raise ValueError(f"invalid range: {token}")
            values.update(range(start, end + 1))
        else:
            values.add(int(token))
    return values


def parse_query_set(text: str | None) -> set[str] | None:
    if text is None or text.strip() == "":
        return None
    return {item.strip() for item in text.split(",") if item.strip()}


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("results_csv", type=Path, nargs="+", help="Neo4j *-results.csv file(s)")
    parser.add_argument("--rounds", default=None, help="sample rounds to include, for example 1 or 1,3 or 1-3")
    parser.add_argument("--queries", default=None, help="comma-separated query names to include, for example ic1,ic3")
    parser.add_argument("--phase", default="performance", help="phase to summarize; default: performance")
    parser.add_argument("--param-count", type=int, default=None, help="force number of param_N columns")
    parser.add_argument("--precision", type=int, default=6, help="decimal places for seconds")
    parser.add_argument("--format", choices=["markdown", "csv"], default="markdown")
    parser.add_argument("--include-round", action="store_true", help="always include a round column")
    parser.add_argument("--out", type=Path, default=None, help="write output to this file")
    args = parser.parse_args()

    rounds = parse_int_set(args.rounds)
    queries = parse_query_set(args.queries)
    rows = summarize(args.results_csv, args.phase, rounds, queries, args.precision)
    if not rows:
        print("no matching performance rows found", file=sys.stderr)
        return 1

    actual_rounds = {int(row["sample_round"]) for row in rows}
    include_round = args.include_round or len(actual_rounds) > 1
    if args.format == "markdown":
        rendered = render_markdown(rows, args.precision, include_round, args.param_count)
    else:
        rendered = render_csv(rows, args.precision, include_round, args.param_count)

    if args.out is None:
        print(rendered)
    else:
        args.out.parent.mkdir(parents=True, exist_ok=True)
        args.out.write_text(rendered + "\n", encoding="utf-8")
        print(args.out)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
