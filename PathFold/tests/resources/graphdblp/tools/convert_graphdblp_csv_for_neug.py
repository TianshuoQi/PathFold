#!/usr/bin/env python3
"""Rewrite GraphDBLP core CSV files into NeuG-friendly pipe-separated CSV.

The XML-to-CSV preparation script emits standard RFC4180 comma CSV. NeuG's
bulk loader is most reliable with the same simple pipe-separated format used by
the existing LDBC/FinBench imports, so this script rewrites the files and
sanitizes pipe/newline characters inside string fields.
"""

from __future__ import annotations

import argparse
import csv
from pathlib import Path
from typing import Iterable, Optional, Sequence


GRAPH_DBLP_CORE_FILES = (
    "authors.csv",
    "publications.csv",
    "venues.csv",
    "keywords.csv",
    "authored.csv",
    "contains.csv",
    "contributed_to.csv",
)


def sanitize(value: str, delimiter: str) -> str:
    return value.replace(delimiter, " ").replace("\r", " ").replace("\n", " ")


def rewrite_file(src: Path, dst: Path, delimiter: str) -> int:
    rows = 0
    with src.open(newline="", encoding="utf-8") as in_fh, dst.open(
        "w", newline="", encoding="utf-8"
    ) as out_fh:
        reader = csv.reader(in_fh)
        writer = csv.writer(
            out_fh,
            delimiter=delimiter,
            quoting=csv.QUOTE_NONE,
            escapechar="\\",
            lineterminator="\n",
        )
        for row in reader:
            writer.writerow([sanitize(value, delimiter) for value in row])
            rows += 1
    return rows


def convert(input_dir: Path, output_dir: Path, files: Iterable[str], delimiter: str) -> None:
    output_dir.mkdir(parents=True, exist_ok=True)
    for name in files:
        src = input_dir / name
        dst = output_dir / name
        if not src.exists():
            raise FileNotFoundError(f"missing input CSV: {src}")
        rows = rewrite_file(src, dst, delimiter)
        print(f"{name}: {rows:,} rows")


def parse_args(argv: Optional[Sequence[str]] = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Convert GraphDBLP core CSV files to NeuG pipe CSV."
    )
    parser.add_argument("--input-dir", required=True, type=Path)
    parser.add_argument("--output-dir", required=True, type=Path)
    parser.add_argument("--delimiter", default="|")
    return parser.parse_args(argv)


def main(argv: Optional[Sequence[str]] = None) -> int:
    args = parse_args(argv)
    if len(args.delimiter) != 1:
        raise SystemExit("--delimiter must be a single character")
    convert(args.input_dir, args.output_dir, GRAPH_DBLP_CORE_FILES, args.delimiter)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
