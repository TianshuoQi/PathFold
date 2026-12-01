#!/usr/bin/env python3
"""Extract every measured DELETE/INSERT round from a special-index benchmark log."""
from __future__ import annotations

import argparse
import csv
from decimal import Decimal
from pathlib import Path
import re

POINT_BEGIN = re.compile(r"^BENCHMARK_POINT_BEGIN index=(\S+) percentage=([0-9.]+) ")
MUTATION = re.compile(r"^  Mutation: (\S+)$")
ROUND = re.compile(r"^    round (\d+)(?: \(warmup\))?$")


def fields(line: str) -> dict[str, str]:
    return dict(part.split("=", 1) for part in line.split() if "=" in part)


def extract(index: str, path: Path) -> list[dict]:
    percentage = group = round_no = None
    fills: dict[str, Decimal] = {}
    points: dict[tuple[str, str, str, str, int], Decimal] = {}
    order: list[tuple[str, str, str, int]] = []
    for line in path.read_text(errors="replace").splitlines():
        match = POINT_BEGIN.match(line)
        if match:
            if match[1] != index:
                raise ValueError(f"{path}: index {match[1]} != {index}")
            percentage, group, round_no = match[2], None, None
            continue
        match = MUTATION.match(line)
        if match:
            group, round_no = match[1], None
            continue
        match = ROUND.match(line)
        if match:
            round_no = int(match[1])
            continue
        if line.startswith("SESSION_FILL_BASELINE "):
            data = fields(line)
            if data.get("samples") != "1" or data.get("coverage") != "1":
                raise ValueError(f"{path}: incomplete FILL baseline")
            fills[data["target"]] = Decimal(data["seconds"])
            continue
        if line.startswith(("PATH ", "MAINTENANCE ")):
            if percentage is None or group is None or round_no not in (1, 2):
                raise ValueError(f"{path}: point outside a measured round")
            data = fields(line)
            key = percentage, group, data["target"], data["operation"], round_no
            value = Decimal(data["callback_seconds"]) + Decimal(data["source_seconds"])
            if key in points:
                raise ValueError(f"{path}: duplicate point {key}")
            points[key] = value
            order_key = percentage, group, data["target"], round_no
            if order_key not in order:
                order.append(order_key)
    rows = []
    for pct, group, target, round_no in order:
        if target not in fills:
            raise ValueError(f"{path}: missing FILL baseline for {target}")
        delete = points.get((pct, group, target, "DELETE", round_no))
        insert = points.get((pct, group, target, "INSERT", round_no))
        if delete is None or insert is None:
            raise ValueError(f"{path}: incomplete DELETE/INSERT pair for {pct}/{group}/{target}/{round_no}")
        rows.append(dict(index=index, end_date="", mutation=group, fill_target=target,
                         percentage=pct, round=round_no, warmup=round_no == 1,
                         fill_seconds=str(fills[target]),
                         delete_maintenance_seconds=str(delete),
                         insert_maintenance_seconds=str(insert)))
    return rows


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--log", action="append", required=True,
                        help="INDEX=bench.log; repeat for each index")
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    rows = []
    for item in args.log:
        index, path = item.split("=", 1)
        rows.extend(extract(index, Path(path)))
    args.output.parent.mkdir(parents=True, exist_ok=True)
    with args.output.open("w", newline="") as stream:
        writer = csv.DictWriter(stream, fieldnames=list(rows[0]), lineterminator="\n")
        writer.writeheader()
        writer.writerows(rows)
    print(f"{len(rows)} rows -> {args.output}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
