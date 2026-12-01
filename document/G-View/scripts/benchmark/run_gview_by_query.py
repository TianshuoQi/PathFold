#!/usr/bin/env python3
"""Run one native G-View JVM per query so its views are released before the next query."""

from __future__ import annotations

import argparse
import json
import subprocess
import sys
from pathlib import Path


HERE = Path(__file__).resolve().parent
TPCH_QUERIES = (2, 3, 4, 5, 7, 8, 10, 11, 12, 13, 14, 15, 18, 19, 20)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--database", type=Path, required=True)
    parser.add_argument("--build", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--tpch-parameters", type=Path, required=True)
    parser.add_argument("--queries", default=",".join(f"Q{n}" for n in TPCH_QUERIES))
    parser.add_argument("--reps", type=int, default=3)
    parser.add_argument("--workers", type=int, default=4)
    parser.add_argument("--port", type=int, default=18878)
    parser.add_argument("--heap", default="160G")
    parser.add_argument("--pagecache", default="48G")
    parser.add_argument("--tx-memory", default="160G")
    parser.add_argument("--neo4j-home", type=Path, required=True)
    parser.add_argument("--java-home", type=Path, required=True)
    parser.add_argument("--plugin-dir", type=Path, required=True)
    args = parser.parse_args()

    allowed = {f"Q{n}" for n in TPCH_QUERIES}
    queries = args.queries.split(",")
    if not queries or len(queries) != len(set(queries)) or any(q not in allowed for q in queries):
        parser.error("--queries must contain distinct TPC-H query names")
    if args.reps < 1:
        parser.error("--reps must be positive")
    output = args.output.resolve()
    output.mkdir(parents=True, exist_ok=True)
    database = args.database.resolve()
    if not (database / "data").is_dir():
        parser.error("--database must contain a data/ directory")

    for query in queries:
        query_output = output / query.lower()
        if (query_output / "DONE").exists():
            samples = [json.loads(line) for line in (query_output / "samples.jsonl").open()]
            completed = sum(s["phase"] == "performance" for s in samples)
            if completed == 10 * args.reps and len(samples) == 10 * (args.reps + 1):
                print(f"SKIP {query}: complete ({completed} formal samples)", flush=True)
                continue
            raise RuntimeError(f"Incomplete sample count in {query_output}")
        if query_output.exists() and any(query_output.iterdir()):
            raise RuntimeError(f"Refusing to append to unfinished run: {query_output}")
        command = [
            sys.executable, str(HERE / "run_gview_all.py"),
            "--workload", "tpch", "--database", str(database),
            "--build", str(args.build.resolve()), "--output", str(query_output),
            "--tpch-parameters", str(args.tpch_parameters.resolve()),
            "--queries", query, "--reps", str(args.reps),
            "--workers", str(args.workers), "--port", str(args.port),
            "--heap", args.heap, "--pagecache", args.pagecache,
            "--tx-memory", args.tx_memory,
            "--neo4j-home", str(args.neo4j_home.resolve()),
            "--java-home", str(args.java_home.resolve()),
            "--plugin-dir", str(args.plugin_dir.resolve()),
        ]
        print(f"START {query}: one JVM, one query, ten parameter groups", flush=True)
        subprocess.run(command, check=True)
        if not (query_output / "DONE").exists():
            raise RuntimeError(f"No completion marker for {query}")
        print(f"DONE {query}", flush=True)
    print("ALL QUERIES DONE", flush=True)


if __name__ == "__main__":
    main()
