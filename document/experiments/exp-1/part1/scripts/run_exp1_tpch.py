#!/usr/bin/env python3
"""Import and measure TPC-H pairs for Exp1 SF10 and Exp6 SF1/SF3/SF30."""
from __future__ import annotations

import argparse
import csv
import datetime as dt
import hashlib
import importlib.util
import json
import math
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import time
try:
    import tomllib
except ModuleNotFoundError:
    import tomli as tomllib

REPO = Path(__file__).resolve().parents[4]
MANUAL = REPO / "experiments/exp-1/part1/scripts/tpch_manual_setup.py"
NEUG = REPO / "NeuG/scripts/benchmark/run_tpch.py"
DYNAMIC = {3, 12, 13, 14, 15, 19, 20}
SYSTEMS = ("neo4j", "kuzu", "neug")
EXCLUDED_QUERIES = {1, 6, 9, 16, 17, 21, 22}
QUERIES = tuple(q for q in range(1, 23) if q not in EXCLUDED_QUERIES)


def digest(path: Path) -> str:
    value = hashlib.sha256()
    with path.open("rb") as handle:
        for block in iter(lambda: handle.read(1024 * 1024), b""):
            value.update(block)
    return value.hexdigest()


def location(args, system: str) -> Path:
    if args.purpose == "formal":
        experiment = ("exp1/part1" if args.sf == 10 and not (args.optimized_only or args.baseline_only)
                      else "exp6")
        return args.root_dir / "experiments" / experiment / system / args.dataset
    return args.root_dir / "validation" / args.dataset / system / "exp1-part1"


def parameter_rows(args) -> tuple[Path, dict[int, list[dict]]]:
    source = REPO / "parameters" / args.dataset / "experiment-benchmark.csv"
    result = {q: [] for q in range(1, 23)}
    with source.open(newline="") as handle:
        for row in csv.DictReader(handle, delimiter="|"):
            q = int(row["query"].split("-")[1])
            if q not in result or row["query"] != f"tpch-{q}":
                raise ValueError(f"unsupported parameter query {row['query']}")
            result[q].append({"sample_index": int(row["sample_index"]),
                              "parameters": json.loads(row["parameters"]),
                              "source_file": row["source_file"], "source_line": row["source_line"]})
    for q, rows in result.items():
        rows.sort(key=lambda r: r["sample_index"])
        if [r["sample_index"] for r in rows] != list(range(1, len(rows) + 1)):
            raise ValueError(f"{source}: Q{q} has missing or duplicate parameter indices")
        if args.purpose == "formal" and len(rows) != 10:
            raise ValueError(f"{source}: Q{q} requires exactly ten formal parameter groups")
        if len(rows) < args.cases:
            raise ValueError(f"{source}: Q{q} has fewer than {args.cases} requested groups")
        result[q] = rows[:args.cases]
    return source, result


def query_path(system: str, side: str, q: int, *, legacy_q5_scalar: bool = False) -> Path:
    if system == "neug":
        return REPO / "NeuG/queries" / side / "tpch" / f"q{q}.cypher"
    if side == "optimized" and q == 5 and legacy_q5_scalar:
        return REPO / system.capitalize() / "queries/legacy/tpch/q5.cypher"
    return REPO / system.capitalize() / "queries" / side / "tpch" / f"q{q}.cypher"


def selected_query_path(args, system: str, side: str, q: int) -> Path:
    return query_path(system, side, q, legacy_q5_scalar=getattr(args, "legacy_q5_scalar", False))


def normalized(value):
    if hasattr(value, "iso_format"):
        return value.iso_format()
    if isinstance(value, (dt.date, dt.datetime)):
        return value.isoformat()
    if isinstance(value, tuple):
        return [normalized(x) for x in value]
    if isinstance(value, list):
        return [normalized(x) for x in value]
    if isinstance(value, dict):
        return {k: normalized(v) for k, v in value.items()}
    try:
        from decimal import Decimal
        if isinstance(value, Decimal): return float(value)
    except ImportError:
        pass
    return value


def equal(left, right) -> bool:
    if isinstance(left, (int, float)) and isinstance(right, (int, float)):
        return math.isclose(left, right, rel_tol=1e-7, abs_tol=1e-7)
    if isinstance(left, list) and isinstance(right, list):
        return len(left) == len(right) and all(equal(a, b) for a, b in zip(left, right))
    return left == right


def equal_rows(left: list, right: list) -> bool:
    if len(left) != len(right): return False
    def key(row):
        return tuple(("number", round(float(value), 6)) if isinstance(value, (int, float))
                     else ("value", str(value)) for value in row)
    a, b = sorted(left, key=key), sorted(right, key=key)
    return all(equal(x, y) for x, y in zip(a, b))


def emit(path: Path, value: dict) -> None:
    with path.open("a") as handle:
        handle.write(json.dumps(value, sort_keys=True) + "\n")


def import_database(args, system: str, base: Path) -> None:
    if base.exists():
        raise FileExistsError(base)
    if system == "kuzu":
        command = [sys.executable, str(REPO / "Kuzu/scripts/import/import_tpch.py"),
                   "--csv-dir", str(args.source_csv), "--database", str(base),
                   "--threads", str(args.kuzu_threads),
                   "--buffer-pool-gib", str(args.kuzu_buffer_pool_gib)]
        subprocess.run(command, check=True)
    elif system == "neo4j":
        command = [sys.executable, str(REPO / "Neo4j/scripts/import/import_tpch.py"),
                   "--csv-dir", str(args.source_csv), "--target", str(base),
                   "--neo4j-home", str(args.neo4j_home), "--java-home", str(args.java_home)]
        if args.purpose == "formal" and args.sf == 10 and not args.optimized_only:
            command.extend(["--heap", args.neo4j_heap])
        subprocess.run(command, check=True)
    else:
        import yaml
        config_sf = args.sf if args.sf in (1, 10) else 1
        mapping = yaml.safe_load((REPO / f"NeuG/scripts/import/configs/tpch/import-tpch-sf{config_sf}.yaml").read_text())
        mapping["loading_config"]["data_source"]["location"] = str(args.source_csv.resolve())
        config = base.parent / "import-tpch.yaml"
        config.write_text(yaml.safe_dump(mapping, sort_keys=False))
        build_dir = args.bulk_loader.resolve().parents[2]
        env = dict(os.environ)
        env["LD_LIBRARY_PATH"] = os.pathsep.join(
            [str(build_dir / "src"), str(build_dir / "third_party/mimalloc"),
             env.get("LD_LIBRARY_PATH", "")])
        subprocess.run([str(args.bulk_loader), "-p", str(args.import_threads),
                        "-g", str(REPO / "NeuG/scripts/import/configs/tpch/graph-tpch.yaml"),
                        "-l", str(config), "-d", str(base)], env=env, check=True)


def prepare(args) -> None:
    if args.source_csv is None or not args.source_csv.is_dir():
        raise ValueError("--source-csv must be the prepared 18-file graph CSV directory")
    expected = ("region.csv", "nation.csv", "supplier.csv", "customer.csv", "part.csv",
                "partsupp.csv", "orders.csv", "lineitem.csv", "nation_region.csv",
                "supplier_nation.csv", "customer_nation.csv", "partsupp_part.csv",
                "partsupp_supplier.csv", "orders_customer.csv", "lineitem_order.csv",
                "lineitem_part.csv", "lineitem_supplier.csv", "lineitem_partsupp.csv")
    if any(not (args.source_csv / name).is_file() for name in expected):
        raise ValueError("source CSV directory is incomplete")
    inventory = {name: digest(args.source_csv / name) for name in expected}
    counts = {}
    for name in ("supplier.csv", "customer.csv", "part.csv", "partsupp.csv", "orders.csv"):
        with (args.source_csv / name).open("rb") as handle:
            counts[name] = sum(block.count(b"\n") for block in iter(lambda: handle.read(1024 * 1024), b"")) - 1
    if args.purpose == "formal":
        expected_counts = {"supplier.csv": 10000 * args.sf, "customer.csv": 150000 * args.sf,
                           "part.csv": 200000 * args.sf, "partsupp.csv": 800000 * args.sf,
                           "orders.csv": 1500000 * args.sf}
        if counts != expected_counts:
            raise ValueError(f"formal TPC-H SF{args.sf} cardinalities do not match: {counts}")
    for system in args.systems:
        root = location(args, system)
        root.mkdir(parents=True, exist_ok=True)
        base, opt = root / "baseline", root / "optimized"
        provenance_path = root / "import-provenance.json"
        if args.baseline_only:
            previous = json.loads(provenance_path.read_text()) if provenance_path.exists() else None
            if previous is not None and (previous.get("dataset") != args.dataset
                                         or previous.get("source_sha256") != inventory
                                         or previous.get("source_counts") != counts):
                raise ValueError(f"{system}: baseline import inputs differ from the optimized import")
            import_database(args, system, base)
            provenance = previous or {"dataset": args.dataset,
                "source_csv": str(args.source_csv.resolve()), "source_sha256": inventory,
                "source_counts": counts, "system": system}
            provenance["baseline"] = str(base)
            provenance_path.write_text(json.dumps(provenance, indent=2) + "\n")
            continue
        if opt.exists(): raise FileExistsError(opt)
        if args.optimized_only:
            import_database(args, system, opt)
        else:
            import_database(args, system, base)
            subprocess.run(["/usr/bin/cp", "-a", "--reflink=auto", "--sparse=always",
                            str(base), str(opt)], check=True)
        provenance = {"dataset": args.dataset,
            "source_csv": str(args.source_csv.resolve()), "source_sha256": inventory,
            "source_counts": counts, "system": system, "optimized": str(opt)}
        if not args.optimized_only:
            provenance["baseline"] = str(base)
        provenance_path.write_text(json.dumps(provenance, indent=2) + "\n")


def source_snapshot(args, run: Path, system: str, parameter_source: Path) -> None:
    previous = run / "run.json"
    if system == "neo4j" and previous.exists():
        recorded = json.loads(previous.read_text()).get("q5_workers")
        if recorded is not None and recorded != getattr(args, "q5_workers", 8):
            raise ValueError("Q5 worker count differs from the existing setup run")
    paths = {str(selected_query_path(args, system, side, q).relative_to(REPO)): digest(selected_query_path(args, system, side, q))
             for side in ("baseline", "optimized") for q in QUERIES}
    if system == "neug":
        paths[str((REPO / "NeuG/queries/index/tpch/index.cypher").relative_to(REPO))] = digest(REPO / "NeuG/queries/index/tpch/index.cypher")
        for q in DYNAMIC:
            p = REPO / f"NeuG/queries/index/tpch/q{q}/parameter.cypher"
            paths[str(p.relative_to(REPO))] = digest(p)
    else:
        paths[str(MANUAL.relative_to(REPO))] = digest(MANUAL)
        manual_static = REPO / "experiments/exp-1/part1/scripts/tpch_manual_static.cypher"
        paths[str(manual_static.relative_to(REPO))] = digest(manual_static)
        if not getattr(args, "legacy_q5_scalar", False):
            q5_relation = REPO / "NeuG/queries/index/tpch/q5/index.cypher"
            paths[str(q5_relation.relative_to(REPO))] = digest(q5_relation)
            shared_index = REPO / "NeuG/queries/index/tpch/index.cypher"
            paths[str(shared_index.relative_to(REPO))] = digest(shared_index)
        if system == "neo4j":
            for q in QUERIES:
                for filename in ("index.cypher", "parameter.cypher"):
                    path = REPO / f"Neo4j/queries/index/tpch/q{q}/{filename}"
                    if path.is_file():
                        paths[str(path.relative_to(REPO))] = digest(path)
        import tpch_manual_setup as setup
        for path in setup.cico_files(system):
            paths[str(path.relative_to(REPO))] = digest(path)
    (run / "sources.json").write_text(json.dumps(paths, indent=2) + "\n")
    shutil.copy2(parameter_source, run / "parameters.csv")
    library = args.neug_build_dir / "src/libneug.so" if system == "neug" and args.neug_build_dir else None
    if system == "neug" and previous.exists() and hasattr(args, "neug_source"):
        old = json.loads(previous.read_text())
        if (old.get("neug_source_commit") not in (None, args.neug_source["source_commit"])
                or old.get("neug_library_sha256") not in (None, digest(library))):
            raise ValueError("NeuG source or library differs from the existing run")
    (run / "run.json").write_text(json.dumps({"purpose": args.purpose, "dataset": args.dataset,
        "system": system, "cases": args.cases, "warmups": args.warmups,
        "repetitions": args.repetitions, "optimized_only": args.optimized_only,
        "baseline_only": args.baseline_only,
        "parameter_source": str(parameter_source),
        "parameter_sha256": digest(parameter_source), "query_sources": paths,
        "kuzu_threads": args.kuzu_threads if system == "kuzu" else None,
        "kuzu_buffer_pool_gib": args.kuzu_buffer_pool_gib if system == "kuzu" else None,
        "neo4j_memory": [args.neo4j_heap, args.neo4j_pagecache, args.neo4j_tx_memory] if system == "neo4j" else None,
        "q5_design": ("legacy-scalar" if system != "neug" and getattr(args, "legacy_q5_scalar", False)
                      else "orders-nation-relation"),
        "neo4j_native_indexes": bool(getattr(args, "neo4j_native_indexes", False)) if system == "neo4j" else None,
        "q5_workers": getattr(args, "q5_workers", 8) if system == "neo4j" else None,
        "neug_threads": args.neug_threads if system == "neug" else None,
        "neug_setup_threads": args.neug_setup_threads if system == "neug" else None,
        "import_threads": args.import_threads if system == "neug" else None,
        "neug_library": str(library.resolve()) if library else None,
        "neug_library_sha256": digest(library) if library else None,
        "neug_source_commit": args.neug_source["source_commit"] if system == "neug" and hasattr(args, "neug_source") else None,
        "neug_skip_fill_maintainers": True if system == "neug" else None,
        "root_dir": str(args.root_dir), "command": sys.argv}, indent=2) + "\n")


def open_engine(args, system: str, side: str, run: Path):
    root = location(args, system)
    if system == "kuzu":
        import kuzu
        db = kuzu.Database(str(root / side), read_only=side == "baseline",
                           buffer_pool_size=args.kuzu_buffer_pool_gib * 1024**3,
                           max_num_threads=args.kuzu_threads)
        conn = kuzu.Connection(db, num_threads=args.kuzu_threads)
        def execute(text, params):
            result = conn.execute(text, params)
            rows = []
            while result.has_next(): rows.append(normalized(result.get_next()))
            return rows
        def close(): conn.close(); db.close()
        return execute, close
    if system == "neo4j":
        from dataclasses import replace
        from neo4j import GraphDatabase
        sys.path.insert(0, str(REPO / "Neo4j/scripts/benchmark"))
        import run_workload as rw
        workload = replace(rw.WORKLOADS["bi-sf1"], name=f"tpch-{side}", db_dir=root / side,
                           bolt_port=args.neo4j_port, heap=args.neo4j_heap,
                           pagecache=args.neo4j_pagecache, tx_memory=args.neo4j_tx_memory)
        plugins = rw.prepare_plugins(workload, run / side, args.neo4j_home, [])
        process, _ = rw.start_neo4j(workload, run / side, args.neo4j_home, args.java_home, plugins)
        driver = GraphDatabase.driver(f"bolt://127.0.0.1:{args.neo4j_port}", auth=None)
        session = driver.session(database="neo4j")
        def execute(text, params):
            return [normalized(list(row.values())) for row in session.run(text, params)]
        def consume_setup(text):
            return session.run(text, {}).consume()
        execute.consume_setup = consume_setup
        def close(): session.close(); driver.close(); rw.stop_process(process)
        return execute, close
    raise ValueError(system)


def manual_measure(args, system: str, side: str, run: Path, parameters: dict[int, list[dict]],
                   queries: tuple[int, ...] = QUERIES) -> None:
    import tpch_manual_setup as setup
    output = run / side
    output.mkdir(exist_ok=((args.resume_from_query is not None or
                            args.resume_baseline_only_from_query is not None) and side == "baseline")
                 or ((args.resume_optimized or args.resume_optimized_from_query is not None)
                     and side == "optimized"))
    execute, close = open_engine(args, system, side, run)
    try:
        def run_setup(sql):
            if system == "neo4j":
                execute.consume_setup(sql)
            else:
                execute(sql, {})
        if side == "optimized" and args.resume_optimized_from_query is None:
            for name, sql in setup.plan(system, "static",
                    legacy_q5_scalar=getattr(args, "legacy_q5_scalar", False),
                    neo4j_native_indexes=getattr(args, "neo4j_native_indexes", False)):
                started = time.perf_counter()
                if name == "fill:TPCH_Q5_LOCAL_REV" and system == "neo4j":
                    from neo4j import GraphDatabase
                    q5_workers = getattr(args, "q5_workers", 8)
                    with GraphDatabase.driver(f"bolt://127.0.0.1:{args.neo4j_port}", auth=None,
                            max_connection_pool_size=max(32, q5_workers + 2)) as q5_driver:
                        setup.neo4j_q5_parallel_fill(q5_driver, sql, q5_workers, args.sf,
                            lambda record: emit(output / "q5-parallel.jsonl", record))
                else:
                    run_setup(sql)
                emit(output / "setup.jsonl", {"step": name, "seconds": time.perf_counter()-started, "phase": "static"})
        for q in queries:
            path = selected_query_path(args, system, side, q)
            text = "\n".join(line for line in path.read_text().splitlines() if not line.lstrip().startswith("//")).strip().rstrip(";")
            names = set(re.findall(r"\$([A-Za-z_]\w*)", text))
            for row in parameters[q][:args.cases]:
                sample = row["sample_index"]
                if side == "optimized" and q in DYNAMIC:
                    all_params = {n: parameters[n][sample-1]["parameters"] for n in DYNAMIC}
                    for name, sql in setup.plan(system, "parameter", all_params, q):
                        started = time.perf_counter(); run_setup(sql)
                        emit(output / "setup.jsonl", {"step": name, "query": q, "sample": sample,
                                                       "seconds": time.perf_counter()-started, "phase": "parameter"})
                params = {k: v for k, v in row["parameters"].items() if k in names}
                for phase, count in (("warmup", args.warmups), ("performance", args.repetitions)):
                    for iteration in range(1, count + 1):
                        started = time.perf_counter(); values = execute(text, params)
                        emit(output / "samples.jsonl", {"query": q, "sample": sample, "phase": phase,
                            "iteration": iteration, "seconds": time.perf_counter()-started, "rows": values,
                            "parameters": row["parameters"], "query_sha256": digest(path)})
                        print(system, side, q, sample, phase, iteration, len(values), flush=True)
    finally:
        close()


def neug_command(args, side: str, phase: str, output: Path, extra=()) -> dict:
    env = dict(os.environ)
    env["NEUG_ROOT"] = str(args.neug_root)
    env["NEUG_BUILD_DIR"] = str(args.neug_build_dir)
    env["PYTHONPATH"] = os.pathsep.join(filter(None, (
        str(args.neug_build_dir / "tools/python_bind"),
        str(args.neug_root / "tools/python_bind"), env.get("PYTHONPATH", ""))))
    env["LD_LIBRARY_PATH"] = os.pathsep.join(filter(None, (
        str(args.neug_build_dir / "src"),
        str(args.neug_build_dir / "third_party/mimalloc"),
        str(args.neug_build_dir / "tools/python_bind"),
        str(args.neug_build_dir / "third_party/protobuf/lib"),
        str(args.neug_build_dir / "third_party/arrow/lib"),
        str(args.neug_build_dir / "third_party/libgrape-lite/lib"),
        env.get("LD_LIBRARY_PATH", ""))))
    env["NEUG_DISABLE_INDEX_REWRITE"] = "1" if side == "baseline" else "0"
    env["NEUG_BENCHMARK_SKIP_FILL_MAINTAINERS"] = "1"
    threads = args.neug_threads if phase == "run" else args.neug_setup_threads
    command = [str(args.neug_python), str(NEUG), "--db", str(location(args, "neug") / side),
               "--phase", phase, "--sf", str(args.sf), "--threads", str(threads),
               "--out", str(output), *extra]
    subprocess.run(command, env=env, check=True)
    return env


def neug_measure(args, side: str, run: Path, parameters: dict[int, list[dict]]) -> None:
    output = run / side
    output.mkdir(exist_ok=(
        (side == "baseline" and args.resume_neug_baseline_from_query is not None)
        or (side == "optimized" and (args.resume_neug_optimized_after_static
                                      or args.resume_neug_optimized_from_query is not None))))
    if side == "baseline":
        start = args.resume_neug_baseline_from_query
        prefix = ([json.loads(line) for line in (output / "batch.jsonl").read_text().splitlines()]
                  if start is not None else [])
        queries = tuple(q for q in QUERIES if start is None or q >= start)
        result_file = output / (f"batch-from-q{start}.jsonl" if start is not None else "batch.jsonl")
        if result_file.exists():
            raise ValueError(f"{result_file}: replay output already exists")
        neug_command(args, side, "run", result_file,
                     ("--samples", ",".join(str(i) for i in range(1, args.cases + 1)),
                      "--query-set", side, "--queries", ",".join(str(q) for q in queries),
                      "--warmups", str(args.warmups), "--reps", str(args.repetitions)))
        seen = set()
        if start is not None:
            (output / "samples.jsonl").write_text("")
        for entry in prefix + [json.loads(line) for line in result_file.read_text().splitlines()]:
            q, sample = entry["q"], entry["sample"]
            if entry["status"] != "OK" or q not in QUERIES or not 1 <= sample <= args.cases:
                raise ValueError(f"NeuG baseline Q{q}/sample{sample} failed")
            if (q, sample) in seen:
                raise ValueError(f"NeuG baseline Q{q}/sample{sample} duplicated")
            seen.add((q, sample))
            row = parameters[q][sample - 1]
            for item in entry["iterations"]:
                emit(output / "samples.jsonl", {"query": q, "sample": sample,
                    "phase": item["phase"], "iteration": item["iteration"],
                    "seconds": item["seconds"], "rows": item["rows"],
                    "parameters": row["parameters"], "query_sha256": digest(query_path("neug", side, q))})
            print("neug", side, q, sample, "PASS", flush=True)
        if seen != {(q, sample) for q in QUERIES for sample in range(1, args.cases + 1)}:
            raise ValueError("NeuG baseline batch is incomplete")
        return
    if side == "optimized":
        if not (args.resume_neug_optimized_after_static
                or args.resume_neug_optimized_from_query is not None):
            neug_command(args, side, "static", output / "static.jsonl")
        start = args.resume_neug_optimized_from_query or QUERIES[0]
        queries = tuple(q for q in QUERIES if q >= start)
        stem = "paired-batch" if start == QUERIES[0] else f"paired-from-q{start}"
        attempt = 1
        result_file = output / f"{stem}.jsonl"
        while result_file.exists():
            attempt += 1
            result_file = output / f"{stem}-attempt{attempt}.jsonl"
        neug_command(args, side, "paired", result_file,
                     ("--samples", ",".join(str(i) for i in range(1, args.cases + 1)),
                      "--query-set", side, "--queries", ",".join(str(q) for q in queries),
                      "--warmups", str(args.warmups), "--reps", str(args.repetitions)))
        entries = [json.loads(line) for line in result_file.read_text().splitlines()]
        if any(entry.get("status") != "OK" for entry in entries):
            raise ValueError("NeuG optimized batch setup or query failed")
        measured = [entry for entry in entries if "q" in entry]
        expected = {(q, sample) for q in queries for sample in range(1, args.cases + 1)}
        if len(measured) != len(expected) or {(e["q"], e["sample"]) for e in measured} != expected:
            raise ValueError("NeuG optimized batch is incomplete or duplicated")
        for entry in measured:
            q, sample = entry["q"], entry["sample"]
            row = parameters[q][sample - 1]
            for item in entry["iterations"]:
                emit(output / "samples.jsonl", {"query": q, "sample": sample,
                    "phase": item["phase"], "iteration": item["iteration"],
                    "seconds": item["seconds"], "rows": item["rows"],
                    "parameters": row["parameters"], "query_sha256": digest(query_path("neug", side, q))})
            print("neug", side, q, sample, "PASS", flush=True)
        return


def accept(args, run: Path) -> None:
    sides = {}
    for side in ("baseline", "optimized"):
        records = [json.loads(line) for line in (run / side / "samples.jsonl").read_text().splitlines()]
        sides[side] = {(r["query"], r["sample"], r["phase"], r["iteration"]): r for r in records}
    expected = {(q, sample, phase, i) for q in QUERIES for sample in range(1,args.cases+1)
                for phase, n in (("warmup", args.warmups), ("performance", args.repetitions)) for i in range(1,n+1)}
    if any(set(rows) != expected for rows in sides.values()):
        raise ValueError("incomplete or duplicate TPC-H samples")
    result = []
    for q in QUERIES:
        for key in sorted(k for k in expected if k[0] == q):
            a, b = sides["baseline"][key], sides["optimized"][key]
            if a["parameters"] != b["parameters"] or not equal_rows(a["rows"], b["rows"]):
                raise ValueError(f"Q{q}/sample{key[1]} {key[2]}: baseline/optimized result mismatch")
        mean = {side: sum(row["seconds"] for key,row in sides[side].items()
                  if key[0] == q and key[2] == "performance") / (args.cases * args.repetitions)
                for side in sides}
        result.append({"query": f"Q{q}", "baseline_seconds": mean["baseline"],
                       "optimized_seconds": mean["optimized"],
                       "speedup": mean["baseline"] / mean["optimized"],
                       "correctness": "PASS", "formal_comparison_eligible": args.purpose == "formal"})
    (run / "acceptance.json").write_text(json.dumps(result, indent=2) + "\n")
    with (run / "query-times.csv").open("w", newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=list(result[0])); writer.writeheader(); writer.writerows(result)


def accept_optimized_only(args, run: Path) -> None:
    records = [json.loads(line) for line in (run / "optimized/samples.jsonl").open()]
    expected = {(q, sample, phase, iteration) for q in QUERIES
                for sample in range(1, args.cases + 1)
                for phase, count in (("warmup", args.warmups), ("performance", args.repetitions))
                for iteration in range(1, count + 1)}
    keyed = {(r["query"], r["sample"], r["phase"], r["iteration"]): r for r in records}
    if len(records) != len(expected) or set(keyed) != expected:
        raise ValueError("incomplete or duplicate optimized TPC-H samples")
    result = []
    for q in QUERIES:
        for sample in range(1, args.cases + 1):
            group = [r for key, r in keyed.items() if key[0] == q and key[1] == sample]
            if any(r["parameters"] != group[0]["parameters"] or
                   not equal_rows(r["rows"], group[0]["rows"]) for r in group[1:]):
                raise ValueError(f"Q{q}/sample{sample}: optimized repetitions differ")
        values = [r["seconds"] for key, r in keyed.items()
                  if key[0] == q and key[2] == "performance"]
        result.append({"query": f"Q{q}", "optimized_seconds": sum(values) / len(values),
                       "correctness": "REPETITION_PASS", "baseline_comparison": "NOT_RUN",
                       "formal_optimized_eligible": args.purpose == "formal"})
    (run / "acceptance.json").write_text(json.dumps(result, indent=2) + "\n")
    with (run / "query-times.csv").open("w", newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=list(result[0])); writer.writeheader(); writer.writerows(result)


def accept_baseline_only(args, run: Path) -> None:
    records = [json.loads(line) for line in (run / "baseline/samples.jsonl").open()]
    expected = {(q, sample, phase, iteration) for q in QUERIES
                for sample in range(1, args.cases + 1)
                for phase, count in (("warmup", args.warmups), ("performance", args.repetitions))
                for iteration in range(1, count + 1)}
    keyed = {(r["query"], r["sample"], r["phase"], r["iteration"]): r for r in records}
    if len(records) != len(expected) or set(keyed) != expected:
        raise ValueError("incomplete or duplicate baseline TPC-H samples")
    result = []
    for q in QUERIES:
        for sample in range(1, args.cases + 1):
            group = [r for key, r in keyed.items() if key[0] == q and key[1] == sample]
            if any(r["parameters"] != group[0]["parameters"] or
                   not equal_rows(r["rows"], group[0]["rows"]) for r in group[1:]):
                raise ValueError(f"Q{q}/sample{sample}: baseline repetitions differ")
        values = [r["seconds"] for key, r in keyed.items()
                  if key[0] == q and key[2] == "performance"]
        result.append({"query": f"Q{q}", "baseline_seconds": sum(values) / len(values),
                       "correctness": "REPETITION_PASS", "optimized_comparison": "NOT_RUN",
                       "formal_baseline_eligible": args.purpose == "formal"})
    (run / "acceptance.json").write_text(json.dumps(result, indent=2) + "\n")
    with (run / "query-times.csv").open("w", newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=list(result[0])); writer.writeheader(); writer.writerows(result)


def resume_baseline(args, run: Path, system: str, parameter_source: Path,
                    preserve_optimized: bool = False) -> None:
    """Keep complete earlier query samples and discard the interrupted query tail."""
    previous = json.loads((run / "run.json").read_text())
    if any(previous.get(key) != value for key, value in {
            "purpose": args.purpose, "dataset": args.dataset, "system": system,
            "cases": args.cases, "warmups": args.warmups,
            "repetitions": args.repetitions, "parameter_sha256": digest(parameter_source)}.items()):
        raise ValueError("resume metadata differs from the existing run")
    if (run / "optimized").exists() and not preserve_optimized:
        raise ValueError("resume requires the optimized side to be unstarted")
    start = (args.resume_baseline_only_from_query if preserve_optimized
             else args.resume_from_query)
    samples = run / "baseline/samples.jsonl"
    lines = samples.read_text().splitlines()
    records = [json.loads(line) for line in lines]
    prefix = [r for r in records if r["query"] < start]
    expected = {(q, sample, phase, iteration)
                for q in QUERIES if q < start
                for sample in range(1, args.cases + 1)
                for phase, count in (("warmup", args.warmups), ("performance", args.repetitions))
                for iteration in range(1, count + 1)}
    keys = [(r["query"], r["sample"], r["phase"], r["iteration"]) for r in prefix]
    if len(keys) != len(expected) or set(keys) != expected:
        raise ValueError("existing baseline prefix is incomplete or duplicated")
    for q in QUERIES:
        if q >= start:
            continue
        for side in ("baseline", "optimized"):
            path = selected_query_path(args, system, side, q)
            if previous["query_sources"].get(str(path.relative_to(REPO))) != digest(path):
                raise ValueError(f"Q{q} source changed before resume")
    if preserve_optimized:
        if system == "kuzu" and previous.get("kuzu_threads") != args.kuzu_threads:
            raise ValueError("Kuzu query threads changed before baseline replay")
        optimized = [json.loads(line) for line in (run / "optimized/samples.jsonl").read_text().splitlines()]
        keys = [(r["query"], r["sample"], r["phase"], r["iteration"]) for r in optimized]
        full = {(q, sample, phase, iteration) for q in QUERIES
                for sample in range(1, args.cases + 1)
                for phase, count in (("warmup", args.warmups), ("performance", args.repetitions))
                for iteration in range(1, count + 1)}
        if len(keys) != len(full) or set(keys) != full:
            raise ValueError("optimized side is incomplete or duplicated")
        for q in QUERIES:
            path = selected_query_path(args, system, "optimized", q)
            if previous["query_sources"].get(str(path.relative_to(REPO))) != digest(path):
                raise ValueError(f"Q{q} optimized source changed before baseline replay")
    kept = [line for line, r in zip(lines, records) if r["query"] < start]
    samples.write_text("\n".join(kept) + ("\n" if kept else ""))


def resume_neug_baseline(args, run: Path, parameter_source: Path) -> None:
    """Keep complete NeuG baseline query groups before a failed batch query."""
    previous = json.loads((run / "run.json").read_text())
    if any(previous.get(key) != value for key, value in {
            "purpose": args.purpose, "dataset": args.dataset, "system": "neug",
            "cases": args.cases, "warmups": args.warmups,
            "repetitions": args.repetitions, "parameter_sha256": digest(parameter_source),
            "neug_threads": args.neug_threads,
            "neug_setup_threads": args.neug_setup_threads}.items()):
        raise ValueError("NeuG baseline resume metadata differs from the existing run")
    if (run / "optimized").exists():
        raise ValueError("NeuG baseline resume requires the optimized side to be unstarted")
    start = args.resume_neug_baseline_from_query
    records = [json.loads(line) for line in (run / "baseline/batch.jsonl").read_text().splitlines()]
    expected = {(q, sample) for q in QUERIES if q < start
                for sample in range(1, args.cases + 1)}
    keys = [(r["q"], r["sample"]) for r in records]
    if len(keys) != len(expected) or set(keys) != expected or any(r["status"] != "OK" for r in records):
        raise ValueError("NeuG baseline prefix is incomplete or duplicated")
    for q in QUERIES:
        if q >= start:
            continue
        for side in ("baseline", "optimized"):
            path = query_path("neug", side, q)
            if previous["query_sources"].get(str(path.relative_to(REPO))) != digest(path):
                raise ValueError(f"{path}: source changed before NeuG baseline resume")


def resume_neug_optimized_after_static(args, run: Path, parameter_source: Path) -> None:
    """Keep a complete NeuG baseline and recovered static setup before Q2 timing."""
    previous = json.loads((run / "run.json").read_text())
    if any(previous.get(key) != value for key, value in {
            "purpose": args.purpose, "dataset": args.dataset, "system": "neug",
            "cases": args.cases, "warmups": args.warmups,
            "repetitions": args.repetitions, "parameter_sha256": digest(parameter_source),
            "neug_threads": args.neug_threads,
            "neug_setup_threads": args.neug_setup_threads}.items()):
        raise ValueError("NeuG optimized resume metadata differs from the existing run")
    expected = {(q, sample, phase, iteration)
                for q in QUERIES for sample in range(1, args.cases + 1)
                for phase, count in (("warmup", args.warmups),
                                     ("performance", args.repetitions))
                for iteration in range(1, count + 1)}
    records = [json.loads(line) for line in (run / "baseline/samples.jsonl").read_text().splitlines()]
    keys = [(r["query"], r["sample"], r["phase"], r["iteration"]) for r in records]
    if len(keys) != len(expected) or set(keys) != expected:
        raise ValueError("NeuG baseline is incomplete or duplicated")
    for side in ("baseline", "optimized"):
        for q in QUERIES:
            path = query_path("neug", side, q)
            if previous["query_sources"].get(str(path.relative_to(REPO))) != digest(path):
                raise ValueError(f"{path}: query source changed before optimized resume")
    verify_neug_static_rebuild(run)
    optimized = run / "optimized"
    samples = optimized / "samples.jsonl"
    if samples.exists() and samples.stat().st_size:
        raise ValueError("NeuG optimized timing has already started")
    if any(optimized.glob("paired*.jsonl")):
        raise ValueError("NeuG optimized batch output already exists")
    original = run / "run-before-optimized-recovery.json"
    if original.exists():
        raise ValueError(f"{original}: optimized recovery already started")
    shutil.copy2(run / "run.json", original)


def verify_neug_static_rebuild(run: Path) -> None:
    rebuilt = [json.loads(line) for line in
               (run / "optimized/static-rebuild.jsonl").read_text().splitlines()]
    static_plan = [statement for statement in
                   (REPO / "NeuG/queries/index/tpch/index.cypher").read_text().split(";")
                   if statement.strip()]
    if (len(rebuilt) != len(static_plan)
            or [row.get("file") for row in rebuilt] !=
            [f"index.cypher#{i}" for i in range(1, len(static_plan) + 1)]
            or any(row.get("status") != "OK" for row in rebuilt)):
        raise ValueError("NeuG rebuilt static setup is incomplete")


def resume_neug_optimized_query(args, run: Path, parameter_source: Path,
                                parameters: dict[int, list[dict]]) -> None:
    """Recover complete query prefixes from raw NeuG paired batches."""
    previous = json.loads((run / "run.json").read_text())
    if any(previous.get(key) != value for key, value in {
            "purpose": args.purpose, "dataset": args.dataset, "system": "neug",
            "cases": args.cases, "warmups": args.warmups,
            "repetitions": args.repetitions, "parameter_sha256": digest(parameter_source),
            "neug_threads": args.neug_threads,
            "neug_setup_threads": args.neug_setup_threads}.items()):
        raise ValueError("NeuG optimized query resume metadata differs")
    full = {(q, sample, phase, iteration)
            for q in QUERIES for sample in range(1, args.cases + 1)
            for phase, count in (("warmup", args.warmups),
                                 ("performance", args.repetitions))
            for iteration in range(1, count + 1)}
    baseline = [json.loads(line) for line in (run / "baseline/samples.jsonl").read_text().splitlines()]
    baseline_keys = [(r["query"], r["sample"], r["phase"], r["iteration"]) for r in baseline]
    if len(baseline_keys) != len(full) or set(baseline_keys) != full:
        raise ValueError("NeuG baseline is incomplete or duplicated")
    verify_neug_static_rebuild(run)
    start = args.resume_neug_optimized_from_query
    for side in ("baseline", "optimized"):
        for q in QUERIES:
            if side == "optimized" and q >= start:
                continue
            path = query_path("neug", side, q)
            if previous["query_sources"].get(str(path.relative_to(REPO))) != digest(path):
                raise ValueError(f"{path}: query source changed before optimized resume")
    wanted = {(q, sample) for q in QUERIES if q < start
              for sample in range(1, args.cases + 1)}
    def batch_order(path: Path) -> tuple[int, int]:
        match = re.fullmatch(r"paired-from-q(\d+)(?:-attempt(\d+))?\.jsonl", path.name)
        if match:
            return int(match.group(1)), int(match.group(2) or 1)
        match = re.fullmatch(r"paired-batch(?:-attempt(\d+))?\.jsonl", path.name)
        if match:
            return 0, int(match.group(1) or 1)
        raise ValueError(f"unexpected NeuG paired batch: {path}")

    entries = []
    prefix_by_key = {}
    for path in sorted((run / "optimized").glob("paired*.jsonl"), key=batch_order):
        batch = [json.loads(line) for line in path.read_text().splitlines()]
        seen_in_batch = set()
        for entry in batch:
            if entry.get("q") in QUERIES and entry["q"] < start:
                key = (entry["q"], entry["sample"])
                if key in seen_in_batch:
                    raise ValueError(f"{path}: duplicate NeuG optimized Q{key[0]}/sample{key[1]}")
                seen_in_batch.add(key)
                prefix_by_key[key] = entry
        entries.extend(batch)
    for entry in entries:
        if entry.get("status") == "OK":
            continue
        match = re.match(r"q(\d+)/", entry.get("file", ""))
        failed_query = entry.get("q", int(match.group(1)) if match else None)
        if failed_query is not None and failed_query < start:
            if "q" in entry and prefix_by_key.get((entry["q"], entry.get("sample"))) is not entry:
                continue
            raise ValueError(f"NeuG optimized Q{failed_query} setup or query failed")
    prefix = list(prefix_by_key.values())
    keys = [(entry["q"], entry["sample"]) for entry in prefix]
    if (len(keys) != len(wanted) or set(keys) != wanted
            or any(entry.get("status") != "OK" for entry in prefix)):
        raise ValueError("NeuG optimized raw query prefix is incomplete or duplicated")
    formal = []
    for entry in sorted(prefix, key=lambda item: (item["q"], item["sample"])):
        q, sample = entry["q"], entry["sample"]
        items = entry["iterations"]
        expected_items = {(phase, iteration)
                          for phase, count in (("warmup", args.warmups),
                                               ("performance", args.repetitions))
                          for iteration in range(1, count + 1)}
        item_keys = [(item["phase"], item["iteration"]) for item in items]
        if len(item_keys) != len(expected_items) or set(item_keys) != expected_items:
            raise ValueError(f"NeuG optimized Q{q}/sample{sample} iterations incomplete")
        row = parameters[q][sample - 1]
        for item in items:
            formal.append({"query": q, "sample": sample, "phase": item["phase"],
                           "iteration": item["iteration"], "seconds": item["seconds"],
                           "rows": item["rows"], "parameters": row["parameters"],
                           "query_sha256": digest(query_path("neug", "optimized", q))})
    samples = run / "optimized/samples.jsonl"
    if samples.exists() and samples.stat().st_size:
        existing = [json.loads(line) for line in samples.read_text().splitlines()]
        if [row for row in existing if row["query"] < start] != formal:
            raise ValueError("NeuG optimized formal prefix differs from raw batches")
        if existing != formal:
            raise ValueError("NeuG optimized formal prefix differs from raw batches")
    else:
        samples.write_text("".join(json.dumps(row, sort_keys=True) + "\n" for row in formal))


def resume_optimized(args, run: Path, system: str, parameter_source: Path) -> None:
    """Restart idempotent setup when no optimized timing sample has been recorded."""
    previous = json.loads((run / "run.json").read_text())
    if any(previous.get(key) != value for key, value in {
            "purpose": args.purpose, "dataset": args.dataset, "system": system,
            "cases": args.cases, "warmups": args.warmups,
            "repetitions": args.repetitions, "parameter_sha256": digest(parameter_source)}.items()):
        raise ValueError("resume metadata differs from the existing run")
    expected = {(q, sample, phase, iteration)
                for q in QUERIES for sample in range(1, args.cases + 1)
                for phase, count in (("warmup", args.warmups), ("performance", args.repetitions))
                for iteration in range(1, count + 1)}
    baseline = [json.loads(line) for line in (run / "baseline/samples.jsonl").read_text().splitlines()]
    keys = [(r["query"], r["sample"], r["phase"], r["iteration"]) for r in baseline]
    if len(keys) != len(expected) or set(keys) != expected:
        raise ValueError("baseline is incomplete or duplicated")
    for side in ("baseline", "optimized"):
        for q in QUERIES:
            path = selected_query_path(args, system, side, q)
            if previous["query_sources"].get(str(path.relative_to(REPO))) != digest(path):
                raise ValueError(f"{path}: source changed before resume")
    optimized = run / "optimized"
    if not optimized.is_dir() or ((optimized / "samples.jsonl").exists()
                                  and (optimized / "samples.jsonl").stat().st_size):
        raise ValueError("optimized timing has started; setup restart is unavailable")
    (optimized / "setup.jsonl").write_text("")


def resume_optimized_query(args, run: Path, system: str, parameter_source: Path) -> None:
    """Retain complete optimized query prefixes and their setup records."""
    previous = json.loads((run / "run.json").read_text())
    if any(previous.get(key) != value for key, value in {
            "purpose": args.purpose, "dataset": args.dataset, "system": system,
            "cases": args.cases, "warmups": args.warmups,
            "repetitions": args.repetitions, "parameter_sha256": digest(parameter_source)}.items()):
        raise ValueError("resume metadata differs from the existing run")
    start = args.resume_optimized_from_query
    expected = {(q, sample, phase, iteration)
                for q in QUERIES if q < start for sample in range(1, args.cases + 1)
                for phase, count in (("warmup", args.warmups), ("performance", args.repetitions))
                for iteration in range(1, count + 1)}
    baseline = [json.loads(line) for line in (run / "baseline/samples.jsonl").read_text().splitlines()]
    baseline_keys = [(r["query"], r["sample"], r["phase"], r["iteration"]) for r in baseline]
    baseline_expected = {(q, sample, phase, iteration)
                         for q in QUERIES for sample in range(1, args.cases + 1)
                         for phase, count in (("warmup", args.warmups), ("performance", args.repetitions))
                         for iteration in range(1, count + 1)}
    if len(baseline_keys) != len(baseline_expected) or set(baseline_keys) != baseline_expected:
        raise ValueError("baseline is incomplete or duplicated")
    samples = run / "optimized/samples.jsonl"
    lines = samples.read_text().splitlines()
    records = [json.loads(line) for line in lines]
    prefix = [r for r in records if r["query"] < start]
    keys = [(r["query"], r["sample"], r["phase"], r["iteration"]) for r in prefix]
    if len(keys) != len(expected) or set(keys) != expected:
        raise ValueError("optimized prefix is incomplete or duplicated")
    for q in QUERIES:
        if q >= start:
            continue
        for side in ("baseline", "optimized"):
            path = selected_query_path(args, system, side, q)
            if previous["query_sources"].get(str(path.relative_to(REPO))) != digest(path):
                raise ValueError(f"{path}: source changed before resume")
    import tpch_manual_setup as setup
    setup_file = run / "optimized/setup.jsonl"
    setup_lines = setup_file.read_text().splitlines()
    setup_records = [json.loads(line) for line in setup_lines]
    static = [r for r in setup_records if r["phase"] == "static"]
    if [r["step"] for r in static] != [name for name, _ in setup.plan(system, "static",
            legacy_q5_scalar=getattr(args, "legacy_q5_scalar", False),
            neo4j_native_indexes=getattr(args, "neo4j_native_indexes", False))]:
        raise ValueError("optimized static setup is incomplete")
    samples.write_text("\n".join(line for line, r in zip(lines, records) if r["query"] < start) + "\n")
    setup_file.write_text("\n".join(line for line, r in zip(setup_lines, setup_records)
                                    if r["phase"] == "static" or r["query"] < start) + "\n")


def summarize(args, parameter_source: Path) -> Path:
    """Validate and combine the three complete system runs by query."""
    if set(args.systems) != set(SYSTEMS) or len(args.systems) != len(SYSTEMS):
        raise ValueError("TPC-H comparison requires neo4j,kuzu,neug together")
    if args.purpose != "formal":
        raise ValueError("TPC-H comparison requires the formal protocol")
    parameter_sha = digest(parameter_source)
    expected = {(q, sample, phase, iteration)
                for q in QUERIES for sample in range(1, 11)
                for phase, count in (("warmup", 1), ("performance", 3))
                for iteration in range(1, count + 1)}
    accepted: dict[str, dict[str, dict]] = {}
    samples: dict[str, dict[str, dict]] = {}
    source_inventory = None
    for system in SYSTEMS:
        root = location(args, system)
        run = root / "runs" / args.run_id
        metadata = json.loads((run / "run.json").read_text())
        if (metadata.get("purpose") != "formal" or metadata.get("dataset") != args.dataset
                or metadata.get("system") != system or metadata.get("cases") != 10
                or metadata.get("warmups") != 1 or metadata.get("repetitions") != 3
                or metadata.get("parameter_sha256") != parameter_sha
                or digest(run / "parameters.csv") != parameter_sha):
            raise ValueError(f"{system}: formal run inputs differ")
        provenance = json.loads((root / "import-provenance.json").read_text())
        inventory = provenance.get("source_sha256")
        if provenance.get("dataset") != args.dataset or not inventory:
            raise ValueError(f"{system}: import provenance is incomplete")
        if source_inventory is None:
            source_inventory = inventory
        elif inventory != source_inventory:
            raise ValueError(f"{system}: imported CSV sources differ across systems")
        rows = json.loads((run / "acceptance.json").read_text())
        if (len(rows) != len(QUERIES) or {r["query"] for r in rows} != {f"Q{q}" for q in QUERIES}
                or any(r.get("correctness") != "PASS" or not r.get("formal_comparison_eligible")
                       for r in rows)):
            raise ValueError(f"{system}: complete accepted query results are missing")
        accepted[system] = {r["query"]: r for r in rows}
        samples[system] = {}
        for side in ("baseline", "optimized"):
            path = run / side / "samples.jsonl"
            records = [json.loads(line) for line in path.open()]
            keyed = {(r["query"], r["sample"], r["phase"], r["iteration"]): r
                     for r in records}
            if len(records) != len(expected) or set(keyed) != expected:
                raise ValueError(f"{system}/{side}: incomplete or duplicate samples")
            samples[system][side] = keyed
    for side in ("baseline", "optimized"):
        reference = samples["neo4j"][side]
        for system in ("kuzu", "neug"):
            actual = samples[system][side]
            for key in expected:
                if (reference[key]["parameters"] != actual[key]["parameters"]
                        or not equal_rows(reference[key]["rows"], actual[key]["rows"])):
                    raise ValueError(f"{system}/{side}: Q{key[0]} group {key[1]} result differs from Neo4j")
    result = []
    for q in QUERIES:
        row = {"dataset": args.dataset, "query": f"Q{q}"}
        for system in SYSTEMS:
            accepted_row = accepted[system][f"Q{q}"]
            for field in ("baseline_seconds", "optimized_seconds", "speedup"):
                row[f"{system}_{field}"] = accepted_row[field]
        row["correctness"] = "PASS"
        result.append(row)
    experiment = "exp1/part1" if args.sf == 10 else "exp6"
    output = args.root_dir / "experiments" / experiment / args.dataset / "comparison" / args.run_id
    output.mkdir(parents=True, exist_ok=False)
    with (output / "results.csv").open("w", newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=list(result[0]), lineterminator="\n")
        writer.writeheader(); writer.writerows(result)
    lines = [f"# {'Exp1 Part1' if args.sf == 10 else 'Exp6'}: TPC-H SF{args.sf} results of three systems", "",
             "Each of the 15 optimized queries uses ten parameter groups, each with one warm-up and three timed runs. Times are in seconds; "
             "displayed values keep three decimals, and speedups use full precision.", "",
             "| Query | Neo4j baseline | Neo4j optimized | Neo4j speedup | "
             "Kuzu baseline | Kuzu optimized | Kuzu speedup | "
             "NeuG baseline | NeuG optimized | NeuG speedup |",
             "| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |"]
    for row in result:
        values = [row["query"]]
        for system in SYSTEMS:
            values += [f"{row[f'{system}_baseline_seconds']:.3f}",
                       f"{row[f'{system}_optimized_seconds']:.3f}",
                       f"{row[f'{system}_speedup']:.3f}×"]
        lines.append("| " + " | ".join(values) + " |")
    (output / "summary.md").write_text("\n".join(lines) + "\n")
    (output / "acceptance.json").write_text(json.dumps({
        "status": "PASS", "dataset": args.dataset, "systems": list(SYSTEMS),
        "queries": [f"Q{q}" for q in QUERIES], "parameter_sha256": parameter_sha,
        "import_source_sha256": source_inventory, "samples_per_side_per_system": len(expected),
        "cross_system_baseline_outputs_equal": True,
        "cross_system_optimized_outputs_equal": True,
        "system_runs": {system: str(location(args, system) / "runs" / args.run_id)
                        for system in SYSTEMS}}, indent=2) + "\n")
    return output


def main() -> None:
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--root-dir", type=Path, required=True)
    p.add_argument("--config", type=Path,
                   help="Exp1 Part1 machine TOML; required for formal SF10 three-system runs")
    p.add_argument("--dataset", choices=("tpch-sf1", "tpch-sf3", "tpch-sf10", "tpch-sf30"), required=True)
    p.add_argument("--purpose", choices=("validation", "formal"), required=True)
    p.add_argument("--optimized-only", action="store_true",
                   help="NeuG Exp6 optimized-only timing and repetition consistency")
    p.add_argument("--baseline-only", action="store_true",
                   help="NeuG Exp6 baseline-only timing and repetition consistency")
    p.add_argument("--systems", default="neo4j,kuzu,neug")
    p.add_argument("--stage", choices=("plan", "import", "run", "summary"), required=True)
    p.add_argument("--source-csv", type=Path)
    p.add_argument("--run-id", default=dt.datetime.now().strftime("%Y%m%dT%H%M%S"))
    p.add_argument("--cases", type=int, default=10)
    p.add_argument("--warmups", type=int, default=1)
    p.add_argument("--repetitions", type=int, default=3)
    p.add_argument("--kuzu-threads", type=int, default=8)
    p.add_argument("--kuzu-buffer-pool-gib", type=int, default=0)
    p.add_argument("--neug-threads", type=int, default=1)
    p.add_argument("--neug-setup-threads", type=int, default=64)
    p.add_argument("--import-threads", type=int, default=8)
    p.add_argument("--neo4j-home", type=Path)
    p.add_argument("--java-home", type=Path)
    p.add_argument("--neo4j-port", type=int, default=17791)
    p.add_argument("--neo4j-heap", default="8G")
    p.add_argument("--neo4j-pagecache", default="4G")
    p.add_argument("--neo4j-tx-memory", default="4G")
    p.add_argument("--neo4j-native-indexes", action="store_true",
                   help="reproduce historical Neo4j secondary indexes; off in the aligned protocol")
    p.add_argument("--q5-workers", type=int, default=8,
                   help="Neo4j parallel workers for the shared Q5 Orders-to-Nation relation FILL")
    p.add_argument("--legacy-q5-scalar", action="store_true",
                   help="reproduce the historical Neo4j/Kuzu Q5 scalar materialization")
    p.add_argument("--neug-root", type=Path)
    p.add_argument("--neug-build-dir", type=Path)
    p.add_argument("--neug-python", type=Path, default=Path(sys.executable))
    p.add_argument("--bulk-loader", type=Path)
    p.add_argument("--resume-from-query", type=int, choices=QUERIES)
    p.add_argument("--resume-baseline-only-from-query", type=int, choices=QUERIES)
    p.add_argument("--resume-neug-baseline-from-query", type=int, choices=QUERIES)
    p.add_argument("--resume-neug-optimized-after-static", action="store_true")
    p.add_argument("--resume-neug-optimized-from-query", type=int, choices=QUERIES)
    p.add_argument("--resume-optimized", action="store_true")
    p.add_argument("--resume-optimized-from-query", type=int, choices=QUERIES)
    args = p.parse_args()
    args.root_dir = args.root_dir.expanduser().resolve()
    args.systems = tuple(args.systems.split(","))
    if args.purpose == "formal" and args.dataset == "tpch-sf10" and not args.optimized_only:
        if args.config is None:
            p.error("formal Exp1 Part1 TPC-H requires --config")
        cfg = tomllib.loads(args.config.read_text())
        root = Path(cfg["paths"]["database_root"]).expanduser().resolve()
        if root != args.root_dir / "experiments/exp1/part1":
            p.error("--root-dir and config paths.database_root differ")
        memory = cfg["neo4j_memory"]
        if len(memory) != 3 or any(not isinstance(value, str) for value in memory):
            p.error("config neo4j_memory requires heap, page cache and transaction limit")
        args.neo4j_heap, args.neo4j_pagecache, args.neo4j_tx_memory = memory
        args.kuzu_threads = cfg["kuzu_threads"]
        args.kuzu_buffer_pool_gib = cfg["kuzu_buffer_pool_gib"]
        args.neug_threads = cfg["neug_query_threads"]
        args.neug_setup_threads = cfg["neug_fill_threads"]
        args.q5_workers = cfg["tpch_q5_workers"]
        args.import_threads = cfg["tpch_import_threads"]
        args.neo4j_home = Path(cfg["paths"]["neo4j_home"]).expanduser().resolve()
        args.java_home = Path(cfg["paths"]["java_home"]).expanduser().resolve()
        args.neug_root = Path(cfg["paths"]["neug_root"]).expanduser().resolve()
        args.neug_build_dir = Path(cfg["paths"]["neug_build_dir"]).expanduser().resolve()
        loader = args.neug_build_dir / "tools/utils/bulk_loader"
        if args.bulk_loader is not None and args.bulk_loader.expanduser().resolve() != loader:
            p.error("--bulk-loader must come from config paths.neug_build_dir")
        args.bulk_loader = loader
        if cfg.get("neug_skip_fill_maintainers") is not True:
            p.error("formal Exp1 Part1 requires neug_skip_fill_maintainers=true")
    if (type(args.kuzu_threads) is not int or args.kuzu_threads < 1
            or type(args.kuzu_buffer_pool_gib) is not int or args.kuzu_buffer_pool_gib < 0):
        p.error("Kuzu threads must be positive and buffer pool nonnegative")
    if any(type(value) is not int or value < 1 for value in
           (args.neug_threads, args.neug_setup_threads, args.import_threads)):
        p.error("NeuG query, setup and import threads must be positive")
    if not args.systems or len(set(args.systems)) != len(args.systems) or any(s not in SYSTEMS for s in args.systems):
        p.error("--systems must list distinct neo4j,kuzu,neug names")
    if args.purpose == "formal" and (args.cases,args.warmups,args.repetitions) != (10,1,3):
        p.error("formal TPC-H requires ten cases, one warmup and three timed runs")
    if args.optimized_only and args.systems != ("neug",):
        p.error("--optimized-only is for NeuG Exp6 TPC-H")
    if args.baseline_only and args.systems != ("neug",):
        p.error("--baseline-only is for NeuG Exp6 TPC-H")
    if args.optimized_only and args.baseline_only:
        p.error("--optimized-only and --baseline-only are mutually exclusive")
    if args.cases < 1 or args.warmups < 0 or args.repetitions < 1:
        p.error("invalid measurement counts")
    if not 1 <= args.q5_workers <= 64:
        p.error("--q5-workers must be between 1 and 64")
    if args.resume_from_query is not None and (args.stage != "run" or len(args.systems) != 1
                                                or args.systems[0] == "neug"):
        p.error("resume requires one Neo4j or Kuzu run")
    if args.resume_optimized and (args.resume_from_query is not None or args.stage != "run"
                                  or len(args.systems) != 1 or args.systems[0] == "neug"):
        p.error("optimized setup resume requires one Neo4j or Kuzu run")
    if args.resume_optimized_from_query is not None and (
            args.resume_optimized or args.resume_from_query is not None or args.stage != "run"
            or len(args.systems) != 1 or args.systems[0] == "neug"):
        p.error("optimized query resume requires one Neo4j or Kuzu run")
    if args.resume_baseline_only_from_query is not None and (
            args.resume_from_query is not None or args.resume_optimized or
            args.resume_optimized_from_query is not None or args.stage != "run" or
            len(args.systems) != 1 or args.systems[0] == "neug"):
        p.error("baseline-only replay requires one Neo4j or Kuzu run")
    if args.resume_neug_baseline_from_query is not None and (
            args.resume_from_query is not None or args.resume_baseline_only_from_query is not None
            or args.resume_optimized or args.resume_optimized_from_query is not None
            or args.stage != "run" or args.systems != ("neug",)):
        p.error("NeuG baseline resume requires one NeuG run")
    if args.resume_neug_optimized_after_static and (
            args.resume_from_query is not None or args.resume_baseline_only_from_query is not None
            or args.resume_neug_baseline_from_query is not None or args.resume_optimized
            or args.resume_optimized_from_query is not None
            or args.resume_neug_optimized_from_query is not None or args.stage != "run"
            or args.systems != ("neug",)):
        p.error("NeuG optimized static resume requires one NeuG run")
    if args.resume_neug_optimized_from_query is not None and (
            args.resume_from_query is not None or args.resume_baseline_only_from_query is not None
            or args.resume_neug_baseline_from_query is not None or args.resume_optimized
            or args.resume_optimized_from_query is not None or args.stage != "run"
            or args.systems != ("neug",)):
        p.error("NeuG optimized query resume requires one NeuG run")
    args.sf = int(args.dataset.removeprefix("tpch-sf"))
    if (args.purpose == "formal" and args.dataset == "tpch-sf10"
            and not args.optimized_only and "neug" in args.systems
            and args.stage in ("import", "run")):
        from run_query_speedup import validate_prepared_neug
        build = json.loads((REPO / "experiments/exp-1/manifest.json").read_text())["neug_build"]
        args.neug_source = validate_prepared_neug(cfg, build)
    source, parameters = parameter_rows(args)
    for system in args.systems:
        for side in ("baseline", "optimized"):
            for q in QUERIES:
                if not selected_query_path(args, system, side, q).is_file():
                    raise FileNotFoundError(selected_query_path(args, system, side, q))
        print(system, location(args, system), flush=True)
    if args.stage == "plan":
        print("queries", ",".join(f"Q{q}" for q in QUERIES), flush=True)
        sides = ("optimized only" if args.optimized_only
                 else "baseline only" if args.baseline_only else "baseline and optimized")
        print(f"per system: 15 queries x 10 groups x (1 warmup + 3 timed) x {sides}", flush=True)
        return
    if args.stage == "summary":
        print("PASS", summarize(args, source), flush=True)
        return
    if args.stage == "import":
        if "neo4j" in args.systems and (not args.neo4j_home or not args.java_home):
            p.error("Neo4j import requires --neo4j-home and --java-home")
        if "neug" in args.systems and not args.bulk_loader:
            p.error("NeuG import requires --bulk-loader")
        prepare(args); return
    if "neo4j" in args.systems and (not args.neo4j_home or not args.java_home):
        p.error("Neo4j run requires --neo4j-home and --java-home")
    if "neug" in args.systems and (not args.neug_root or not args.neug_build_dir):
        p.error("NeuG run requires --neug-root and --neug-build-dir")
    sys.path.insert(0, str(REPO / "experiments/_shared/scripts/benchmark"))
    for system in args.systems:
        root = location(args, system)
        required_sides = (("baseline",) if args.baseline_only
                          else ("optimized",) if args.optimized_only else ("baseline", "optimized"))
        if any(not (root / side).exists() for side in required_sides):
            raise FileNotFoundError(f"{root}: import {', '.join(required_sides)} first")
        if args.purpose == "formal":
            provenance = json.loads((root / "import-provenance.json").read_text())
            if provenance.get("dataset") != args.dataset:
                raise ValueError(f"{root}: import provenance is missing")
        run = root / "runs" / args.run_id
        if (args.purpose == "formal" and args.dataset == "tpch-sf10"
                and not args.optimized_only and (run / "run.json").exists()):
            old = json.loads((run / "run.json").read_text())
            if system == "neo4j" and old.get("neo4j_memory") != [
                    args.neo4j_heap, args.neo4j_pagecache, args.neo4j_tx_memory]:
                raise ValueError("Neo4j memory differs from the existing Part1 run")
            if system == "kuzu" and (old.get("kuzu_threads") != args.kuzu_threads
                                     or old.get("kuzu_buffer_pool_gib") != args.kuzu_buffer_pool_gib):
                raise ValueError("Kuzu resources differ from the existing Part1 run")
            if system == "neug" and (old.get("neug_source_commit") != args.neug_source["source_commit"]
                                     or old.get("neug_library_sha256") != digest(args.neug_build_dir / "src/libneug.so")):
                raise ValueError("NeuG build differs from the existing Part1 run")
        if (args.resume_from_query is None and args.resume_baseline_only_from_query is None
                and args.resume_neug_baseline_from_query is None
                and not args.resume_neug_optimized_after_static
                and args.resume_neug_optimized_from_query is None
                and not args.resume_optimized and args.resume_optimized_from_query is None):
            run.mkdir(parents=True, exist_ok=False)
        elif args.resume_from_query is not None:
            resume_baseline(args, run, system, source)
        elif args.resume_baseline_only_from_query is not None:
            resume_baseline(args, run, system, source, preserve_optimized=True)
        elif args.resume_neug_baseline_from_query is not None:
            resume_neug_baseline(args, run, source)
        elif args.resume_neug_optimized_after_static:
            resume_neug_optimized_after_static(args, run, source)
        elif args.resume_neug_optimized_from_query is not None:
            resume_neug_optimized_query(args, run, source, parameters)
        elif args.resume_optimized_from_query is not None:
            resume_optimized_query(args, run, system, source)
        else:
            resume_optimized(args, run, system, source)
        source_snapshot(args, run, system, source)
        for side in ("baseline", "optimized"):
            if args.optimized_only and side == "baseline":
                continue
            if args.baseline_only and side == "optimized":
                continue
            if (args.resume_optimized or args.resume_optimized_from_query is not None
                    or args.resume_neug_optimized_after_static
                    or args.resume_neug_optimized_from_query is not None) and side == "baseline":
                continue
            if args.resume_baseline_only_from_query is not None and side == "optimized":
                continue
            if system == "neug": neug_measure(args, side, run, parameters)
            else:
                start = ((args.resume_baseline_only_from_query or args.resume_from_query)
                         if side == "baseline" else args.resume_optimized_from_query)
                queries = tuple(q for q in QUERIES if start is None or q >= start)
                manual_measure(args, system, side, run, parameters, queries)
        if digest(source) != json.loads((run / "run.json").read_text())["parameter_sha256"]:
            raise ValueError("authoritative parameters changed during the run")
        if args.optimized_only:
            accept_optimized_only(args, run)
        elif args.baseline_only:
            accept_baseline_only(args, run)
        else:
            accept(args, run)
        print("PASS", system, run, flush=True)


if __name__ == "__main__":
    main()
