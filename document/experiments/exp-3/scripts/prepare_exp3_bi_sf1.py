#!/usr/bin/env python3
"""Create the complete indexed Exp3 BI SF1 database from a pristine baseline."""
from __future__ import annotations

import argparse
import datetime as dt
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import time

ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(ROOT / "experiments/_shared/scripts/benchmark"))
from run_query_speedup import source_identity  # noqa: E402
ORDER = ("bi13", "bi3", "bi5", "bi11", "bi14a", "bi17", "bi2", "bi8", "bi12", "bi16")


def sha(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def parameter(rw, name: str, sample: int) -> dict:
    workload = rw.workload_for_query_set(rw.WORKLOADS["bi-sf1"], "baseline")
    rows = rw.load_experiment_rows(ROOT / "parameters/bi-sf1/experiment-benchmark.csv")
    query_number = int(re.search(r'\d+', name).group())
    query_name = f"bi-{query_number}.cypher"
    matching = rw.experiment_rows_for_query(workload, query_name, rows)
    chosen = next((row for row in matching if row["sample_index"] == sample), None)
    if chosen is None:
        raise ValueError(f"missing BI {name} sample {sample}")
    return rw.parse_experiment_params(workload, query_name, chosen)[0]


def setup_sql(rw, node_indexes, render_dollars, name: str) -> tuple[str, int | None]:
    folder = ROOT / "NeuG/queries/index/ldbc-bi" / ("bi14" if name == "bi14a" else name)
    if name in {"bi2", "bi8", "bi16"}:
        sample = 10 if name == "bi2" else 1
        values = parameter(rw, name, sample)
        if name == "bi16":
            for key in ("dateA", "dateB"):
                values[key] = values[key].date().isoformat()
        return node_indexes.render(name, values)["setup"], sample
    if name == "bi12":
        return render_dollars((folder / "index.cypher").read_text(), parameter(rw, name, 1)), 1
    if name == "bi13":
        values = parameter(rw, name, 10)
        date = values["endDate"]
        day = date.date().isoformat() if isinstance(date, dt.datetime) else str(date)
        text = (folder / "index.cypher").read_text() + "\n" + (folder / "parameter.cypher").read_text()
        if text.count("{}") != 1:
            raise ValueError("BI13 parameter setup shape changed")
        return text.replace("{}", day), 10
    return (folder / "index.cypher").read_text(), None


def catalog(connection) -> list[list]:
    return [list(row) for row in connection.execute("CALL SHOW_INDEXES() RETURN *")]


def check_catalog(rows: list[list], cases: list[dict]) -> None:
    names = [str(row[1]).casefold() for row in rows]
    missing = [case["id"] for case in cases if not any(
        target.casefold() in name for target in case["expected_indexes"] for name in names)]
    if missing:
        raise ValueError(f"missing intended FILL catalog targets: {missing}")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--baseline", type=Path, required=True)
    parser.add_argument("--optimized", type=Path, required=True)
    parser.add_argument("--manifest", type=Path, required=True)
    parser.add_argument("--results", type=Path, required=True)
    parser.add_argument("--neug-root", type=Path, required=True)
    parser.add_argument("--build-dir", type=Path, required=True)
    parser.add_argument("--threads", type=int, default=8)
    args = parser.parse_args()
    if args.threads < 1:
        parser.error("--threads must be positive")
    baseline, optimized, results = (path.expanduser().resolve() for path in
                                    (args.baseline, args.optimized, args.results))
    if not (baseline / "graph.yaml").is_file() or optimized.exists() or results.exists():
        raise ValueError("baseline must exist; optimized and results must be new paths")
    if baseline == optimized or baseline in optimized.parents or optimized in baseline.parents:
        raise ValueError("baseline and optimized paths overlap")
    source = source_identity(args.neug_root)
    manifest = json.loads(args.manifest.read_text())
    cases = [case for case in manifest["cases"] if case["workload"] == "bi"]
    if {case["id"] for case in cases} != {"bi-" + name for name in ORDER}:
        raise ValueError("manifest must contain the ten expected BI indexed queries")
    for case in cases:
        sql_path = (args.manifest.parent / case["sql_path"]).resolve()
        if sha(sql_path) != case["sql_sha256"]:
            raise ValueError(f"changed query: {case['id']}")
    os.environ["NEUG_ROOT"] = str(args.neug_root.resolve())
    os.environ["NEUG_BUILD_DIR"] = str(args.build_dir.resolve())
    os.environ["NEUG_BENCHMARK_SKIP_FILL_MAINTAINERS"] = "1"
    os.environ["NEUG_DISABLE_INDEX_REWRITE"] = "1"
    sys.path.insert(0, str(ROOT / "NeuG/scripts/benchmark"))
    import run_workload as rw
    import render_bi_node_indexes as node_indexes
    from make_exp3_sf1_manifest import render_dollars
    rw.ensure_local_neug_runtime()
    neug = rw.import_local_neug("")
    db, connection = rw.open_neug_database(neug, str(baseline), True, args.threads)
    try:
        if catalog(connection):
            raise ValueError("baseline already contains FILL indexes")
        baseline_nodes = rw.materialize_rows(connection.execute("MATCH (n) RETURN count(n)"), 0)
        baseline_edges = rw.materialize_rows(connection.execute("MATCH ()-[r]->() RETURN count(r)"), 0)
    finally:
        rw.close_if_possible(connection)
        rw.close_if_possible(db)
    steps = [(name, *setup_sql(rw, node_indexes, render_dollars, name)) for name in ORDER]
    for name, sql, _sample in steps:
        if re.search(r"\{\}|\$[A-Za-z_]\w*", sql):
            raise ValueError(f"unrendered setup parameter: {name}")
    results.mkdir(parents=True)
    shutil.copytree(baseline, optimized)
    log = results / "setup.jsonl"
    db, connection = rw.open_neug_database(neug, str(optimized), False, args.threads,
                                            checkpoint_on_close=True)
    try:
        with log.open("w") as handle:
            for name, sql, sample in steps:
                statements = rw.split_cypher_statements(sql)
                start = time.monotonic()
                print(f"building {name}: {len(statements)} statements", flush=True)
                for index, statement in enumerate(statements, 1):
                    try:
                        rw.materialize_rows(rw.execute_neug(connection, statement, {}, "update"), 0)
                    except Exception as error:
                        handle.write(json.dumps({"query": name, "statement": index,
                                                 "status": "FAIL", "error": str(error)}) + "\n")
                        handle.flush()
                        raise
                handle.write(json.dumps({"query": name, "parameter_sample": sample,
                                         "setup_sha256": hashlib.sha256(sql.encode()).hexdigest(),
                                         "statements": len(statements), "seconds": time.monotonic() - start,
                                         "status": "OK"}) + "\n")
                handle.flush()
        final_catalog = catalog(connection)
        check_catalog(final_catalog, cases)
    finally:
        rw.close_if_possible(connection)
        rw.close_if_possible(db)
    (results / "acceptance.json").write_text(json.dumps({"status": "PASS",
        **source, "source_database": str(baseline), "indexed_database": str(optimized),
        "baseline_nodes": baseline_nodes, "baseline_edges": baseline_edges,
        "fill_indexes": len(final_catalog), "catalog": final_catalog,
        "queries": len(cases)}, ensure_ascii=False, indent=2) + "\n")
    print(f"PASS: {len(cases)} BI query targets in {len(final_catalog)} FILL catalog entries")


if __name__ == "__main__":
    main()
