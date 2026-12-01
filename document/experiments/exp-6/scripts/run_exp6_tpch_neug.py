#!/usr/bin/env python3
"""Run Exp6 TPC-H on NeuG with one resource profile across scales."""

import argparse
import subprocess
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parents[3]
RUNNER = REPO / "experiments/exp-1/part1/scripts/run_exp1_tpch.py"


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--scale", choices=("sf1", "sf3", "sf10", "sf30"), required=True)
    parser.add_argument("--stage", choices=("plan", "import", "run"), required=True)
    parser.add_argument("--mode", choices=("optimized", "baseline"), default="optimized",
                        help="side to measure; baseline pairs with an existing optimized import")
    parser.add_argument("--root-dir", type=Path, required=True)
    parser.add_argument("--run-id", required=True)
    parser.add_argument("--source-csv", type=Path, help="18-file graph CSV directory for import")
    parser.add_argument("--bulk-loader", type=Path, help="NeuG bulk_loader for import")
    parser.add_argument("--neug-root", type=Path, help="NeuG source directory for run")
    parser.add_argument("--neug-build-dir", type=Path, help="NeuG Release build for run")
    parser.add_argument("--neug-python", type=Path, default=Path(sys.executable))
    parser.add_argument("--threads", type=int, default=1, help="query threads; use the same value at SF1/SF3/SF30")
    parser.add_argument("--setup-threads", type=int, default=64, help="FILL threads")
    parser.add_argument("--import-threads", type=int, default=64, help="bulk loader threads")
    args = parser.parse_args()
    if min(args.threads, args.setup_threads, args.import_threads) < 1:
        parser.error("thread counts must be positive")
    if args.stage == "import" and (args.source_csv is None or args.bulk_loader is None):
        parser.error("import requires --source-csv and --bulk-loader")
    if args.stage == "run" and (args.neug_root is None or args.neug_build_dir is None):
        parser.error("run requires --neug-root and --neug-build-dir")
    command = [sys.executable, str(RUNNER), "--root-dir", str(args.root_dir),
               "--dataset", f"tpch-{args.scale}", "--purpose", "formal",
               "--systems", "neug",
               "--optimized-only" if args.mode == "optimized" else "--baseline-only",
               "--stage", args.stage,
               "--run-id", args.run_id,
               "--neug-threads", str(args.threads),
               "--neug-setup-threads", str(args.setup_threads),
               "--import-threads", str(args.import_threads),
               "--neug-python", str(args.neug_python)]
    if args.source_csv is not None:
        command.extend(("--source-csv", str(args.source_csv)))
    if args.bulk_loader is not None:
        command.extend(("--bulk-loader", str(args.bulk_loader)))
    if args.neug_root is not None:
        command.extend(("--neug-root", str(args.neug_root)))
    if args.neug_build_dir is not None:
        command.extend(("--neug-build-dir", str(args.neug_build_dir)))
    print(f"NeuG Exp6 {args.scale} {args.mode}: query={args.threads}, FILL={args.setup_threads}, import={args.import_threads} threads", flush=True)
    subprocess.run(command, check=True)


if __name__ == "__main__":
    main()
