#!/usr/bin/env python3
"""Measure one query with selected rewrite candidates in an existing SF1 catalog."""
from __future__ import annotations

import argparse
import hashlib
import json
import os
from pathlib import Path
import re
import subprocess
import sys


HERE = Path(__file__).resolve().parent
DOCS = HERE.parents[2]
TOKEN = re.compile(r"[A-Za-z_][A-Za-z_0-9]*(?:\.[A-Za-z_][A-Za-z_0-9]*)?")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", type=Path, required=True)
    parser.add_argument("--case", required=True)
    parser.add_argument("--allow-targets", required=True,
                        help="comma-separated table or table.column targets")
    parser.add_argument("--expected-commit", required=True)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--resume", action="store_true")
    args = parser.parse_args()

    targets = [item.strip() for item in args.allow_targets.split(",")]
    if not targets or len(set(targets)) != len(targets) or any(
            not TOKEN.fullmatch(item) for item in targets):
        parser.error("--allow-targets needs distinct table or table.column names")
    output = args.output.expanduser().resolve()
    if output == DOCS or DOCS in output.parents:
        parser.error("--output must be outside the repository")
    config = args.config.expanduser().resolve(strict=True)
    selected = ",".join(targets)
    metadata = {
        "case": args.case,
        "allow_targets": targets,
        "config_sha256": hashlib.sha256(config.read_bytes()).hexdigest(),
        "expected_commit": args.expected_commit,
        "catalog_policy": "reuse existing optimized database; filter rewrite candidates",
    }
    metadata_file = output / "candidate-selection.json"
    if metadata_file.exists() and json.loads(metadata_file.read_text()) != metadata:
        raise ValueError("candidate selection changed; use a new output directory")
    if not args.dry_run:
        output.mkdir(parents=True, exist_ok=True)
        metadata_file.write_text(json.dumps(metadata, indent=2) + "\n")
    command = [sys.executable, str(HERE / "measure_sf1.py"),
               "--config", str(config), "--case", args.case,
               "--expected-commit", args.expected_commit,
               "--output", str(output / "measurement"),
               "--dry-run" if args.dry_run else "--run"]
    if args.resume:
        command.append("--resume")
    environment = dict(os.environ, NEUG_INDEX_REWRITE_ALLOW_TARGETS=selected)
    raise SystemExit(subprocess.call(command, cwd=DOCS, env=environment))


if __name__ == "__main__":
    main()
