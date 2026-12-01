#!/usr/bin/env python3
"""Render baseline-versus-optimized comparison details as Markdown."""

from __future__ import annotations

import argparse
import json
import re
import statistics
from pathlib import Path
from typing import Any


def query_number(name: str) -> int:
    match = re.search(r"(\d+)$", name)
    if match is None:
        raise ValueError(f"cannot infer query number from {name}")
    return int(match.group(1))


def fmt(value: float | None) -> str:
    return "" if value is None else f"{value:.6f}"


def stats(values: list[float]) -> tuple[float | None, float | None, float | None]:
    if not values:
        return None, None, None
    return statistics.mean(values), min(values), max(values)


def parameter_seconds(item: dict[str, Any], variant: str) -> float | None:
    raw = item.get(f"{variant}_seconds")
    if isinstance(raw, list):
        values = [float(value) for value in raw]
        return statistics.fmean(values) if values else None
    return float(raw) if raw is not None else None


def render(paths: list[Path]) -> str:
    selected: dict[str, list[dict[str, Any]]] = {}
    for path in paths:
        report = json.loads(path.read_text(encoding="utf-8"))
        grouped: dict[str, list[dict[str, Any]]] = {}
        for item in report.get("comparisons", []):
            grouped.setdefault(item["query"], []).append(item)
        selected.update(grouped)

    max_params = max((len(items) for items in selected.values()), default=0)
    headers = [
        "query",
        "variant",
        "params",
        "equal",
        "avg(s)",
        "min(s)",
        "max(s)",
        "speedup",
    ] + [f"param_{index}(s)" for index in range(1, max_params + 1)]
    lines = [
        "# Neo4j Baseline vs Optimized",
        "",
        "- Timing scope: performance execution only; warmup and setup excluded.",
        "- Each later input file replaces earlier data for the same query.",
        "- Sources:",
    ]
    lines.extend(f"  - `{path}`" for path in paths)
    lines.extend(
        [
            "",
            "| " + " | ".join(headers) + " |",
            "| "
            + " | ".join(
                ["---", "---", "---:", "---:", "---:", "---:", "---:", "---:"]
                + ["---:"] * max_params
            )
            + " |",
        ]
    )

    for query in sorted(selected, key=query_number):
        items = sorted(selected[query], key=lambda item: item["parameter_index"])
        equal_count = sum(bool(item.get("results_equal")) for item in items)
        variant_values: dict[str, list[float]] = {}
        for variant in ("baseline", "optimized"):
            variant_values[variant] = [
                value
                for item in items
                if item.get(f"{variant}_status") == "OK"
                and (value := parameter_seconds(item, variant)) is not None
            ]
        baseline_avg, _, _ = stats(variant_values["baseline"])
        optimized_avg, _, _ = stats(variant_values["optimized"])
        speedup = (
            baseline_avg / optimized_avg
            if baseline_avg is not None
            and optimized_avg not in (None, 0)
            else None
        )
        for variant in ("baseline", "optimized"):
            values = variant_values[variant]
            avg, minimum, maximum = stats(values)
            cells = [
                query,
                variant,
                str(len(items)),
                f"{equal_count}/{len(items)}",
                fmt(avg),
                fmt(minimum),
                fmt(maximum),
                f"{speedup:.3f}x" if variant == "optimized" and speedup else "",
            ]
            times = [
                (
                    fmt(parameter_seconds(item, variant))
                    if item.get(f"{variant}_status") == "OK"
                    and parameter_seconds(item, variant) is not None
                    else item.get(f"{variant}_status", "NA")
                )
                for item in items
            ]
            cells.extend(times + [""] * (max_params - len(times)))
            lines.append("| " + " | ".join(cells) + " |")
    lines.append("")
    return "\n".join(lines)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("details", type=Path, nargs="+")
    parser.add_argument("--out", type=Path)
    args = parser.parse_args()

    markdown = render(args.details)
    if args.out is None:
        print(markdown)
    else:
        args.out.parent.mkdir(parents=True, exist_ok=True)
        args.out.write_text(markdown, encoding="utf-8")
        print(args.out)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
