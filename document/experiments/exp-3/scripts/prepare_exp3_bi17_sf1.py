#!/usr/bin/env python3
"""Build seven additional BI indexes on an independent copy of the BI10 SF1 database."""
from __future__ import annotations

import argparse
import hashlib
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import time

ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(ROOT / "experiments/_shared/scripts/benchmark"))
from run_query_speedup import source_identity  # noqa: E402
ORDER = ("bi4", "bi6", "bi9", "bi10", "bi15", "bi19a", "bi20")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--source-indexed", type=Path, required=True)
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--results", type=Path, required=True)
    parser.add_argument("--neug-root", type=Path, required=True)
    parser.add_argument("--build-dir", type=Path, required=True)
    parser.add_argument("--threads", type=int, default=8)
    args = parser.parse_args()
    source, out, results = [p.resolve() for p in (args.source_indexed, args.out, args.results)]
    if not (source / "graph.yaml").is_file() or out.exists() or results.exists():
        raise ValueError("source database must exist; output database and results must be new")
    if args.threads < 1 or source == out or source in out.parents or out in source.parents:
        raise ValueError("invalid database paths or thread count")
    source = source_identity(args.neug_root)
    os.environ.update(NEUG_ROOT=str(args.neug_root.resolve()), NEUG_BUILD_DIR=str(args.build_dir.resolve()),
                      NEUG_BENCHMARK_SKIP_FILL_MAINTAINERS="1", NEUG_DISABLE_INDEX_REWRITE="1")
    sys.path.insert(0, str(ROOT / "NeuG/scripts/benchmark"))
    import run_workload as rw
    import render_bi_node_indexes as bi
    rw.ensure_local_neug_runtime()
    neug = rw.import_local_neug("")
    workload = rw.workload_for_query_set(rw.WORKLOADS["bi-sf1"], "baseline")
    rows = rw.load_experiment_rows(ROOT / "parameters/bi-sf1/experiment-benchmark.csv")
    relative = "bi-15.cypher"
    selected = rw.experiment_rows_for_query(workload, relative, rows)[0]
    params = rw.parse_experiment_params(workload, relative, selected)[0]
    bi15 = bi.render("bi15", params)
    results.mkdir(parents=True)
    shutil.copytree(source, out)
    steps = []
    db, connection = rw.open_neug_database(neug, str(out), False, args.threads, checkpoint_on_close=True)
    try:
        with (results / "setup.jsonl").open("w") as handle:
            for name in ORDER:
                started = time.monotonic()
                if name == "bi15":
                    bi.apply_setup(connection, bi15, rw.split_cypher_statements)
                    text = bi15["setup"]
                else:
                    path = ROOT / "NeuG/queries/index/ldbc-bi" / name / "index.cypher"
                    text = path.read_text()
                    for statement in rw.split_cypher_statements(text):
                        rw.materialize_rows(rw.execute_neug(connection, statement, {}, "update"), 0)
                step = {"query": name, "setup_sha256": hashlib.sha256(text.encode()).hexdigest(),
                        "seconds": time.monotonic() - started, "status": "OK"}
                handle.write(json.dumps(step) + "\n")
                handle.flush()
                steps.append(step)
                print("built", name, flush=True)
        catalog = [list(row) for row in connection.execute("CALL SHOW_INDEXES() RETURN *")]
    finally:
        rw.close_if_possible(connection)
        rw.close_if_possible(db)
    names = [str(row[1]).casefold() for row in catalog]
    required = ["bi4_message_count", "countryname", "likecount", "root_post", "windowinteractionsum", "bi20studypaircount"]
    missing = [name for name in required if not any(name in entry for entry in names)]
    if missing:
        raise ValueError(f"missing built BI index definitions: {missing}")
    (results / "acceptance.json").write_text(json.dumps({"status": "PASS", "source": str(source),
        "out": str(out), **source, "fill_indexes": len(catalog), "steps": steps}, indent=2) + "\n")
    print("PASS", len(catalog), "FILL catalog entries")


if __name__ == "__main__":
    main()
