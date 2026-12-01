#!/usr/bin/env python3
"""Prepare an independent TPC-H SF1 database and its fixed-sample Exp3 indexes."""
from __future__ import annotations
import sys

import argparse
import os
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parents[3] / "experiments/_shared/scripts/benchmark"))
import re
import subprocess

import neug_experiment as exp

ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(ROOT / "NeuG/scripts/benchmark"))
import run_tpch as tpch

PARAMETER_QUERIES = (3, 12, 13, 14, 15, 19, 20)


def run_logged(command: list[str], log: Path, *, env: dict | None = None) -> None:
    log.parent.mkdir(parents=True, exist_ok=True)
    if log.exists():
        raise ValueError(f"refusing to overwrite setup log: {log}")
    with log.open("w") as output:
        subprocess.run(command, stdout=output, stderr=subprocess.STDOUT, env=env, check=True)


def index_sql(source: str, tag: str) -> str:
    prepared = []
    for number, statement in enumerate(exp.statements(source), 1):
        statement = exp.runner_statement(statement)
        clean = re.sub(r"(?s)/\*.*?\*/|//[^\n]*", "", statement).strip()
        mode = "update" if re.match(r"(?i)(FILL|MATCH|CALL)\b", clean) else "schema"
        prepared.append(f"/* index_step: {tag}_s{number:03d} */\n"
                        f"/* access_mode: {mode} */\n{statement};")
    if not prepared or "{}" in "\n".join(prepared) or re.search(r"\$[A-Za-z_]\w*", "\n".join(prepared)):
        raise ValueError(f"unresolved or empty index setup: {tag}")
    return "\n\n".join(prepared) + "\n"


def runtime_env(build: Path) -> dict:
    env = dict(os.environ)
    env["LD_LIBRARY_PATH"] = os.pathsep.join(str(build / name) for name in
        ("src", "lib", "third_party/protobuf/lib", "third_party/arrow/lib",
         "third_party/libgrape-lite/lib"))
    env["NEUG_DISABLE_INDEX_REWRITE"] = "1"
    # Static Exp3 databases never receive updates during measurement.
    env["NEUG_BENCHMARK_SKIP_FILL_MAINTAINERS"] = "1"
    return env


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root-dir", type=Path, required=True)
    parser.add_argument("--build-dir", type=Path, required=True)
    parser.add_argument("--threads", type=int, default=64)
    parser.add_argument("--sample", type=int, default=1)
    parser.add_argument("--stage", required=True,
                        choices=("generate", "import-baseline", "clone-optimized",
                                 "shared-indexes", "parameter-indexes"))
    args = parser.parse_args()
    root, build = args.root_dir.resolve(), args.build_dir.resolve()
    if root == ROOT or ROOT in root.parents:
        parser.error("database and generated data must be outside the checkout")
    if args.threads <= 0 or args.sample <= 0:
        parser.error("threads and sample must be positive")
    input_dir = root / "input/tpch-sf1"
    baseline = root / "baseline/tpch-sf1"
    optimized = root / "databases/tpch-sf1"
    results = root / "results/setup-tpch"
    generator = ROOT / "NeuG/scripts/import/generate_tpch_tbl.py"
    converter = ROOT / "NeuG/scripts/import/prepare_tpch.py"
    config = ROOT / "NeuG/scripts/import/configs/tpch"
    if args.stage == "generate":
        if input_dir.exists():
            raise ValueError(f"use an empty SF1 input directory: {input_dir}")
        input_dir.mkdir(parents=True)
        run_logged([sys.executable, str(generator), "--sf", "1", "--out-dir",
                    str(input_dir / "tbl"), "--duckdb", str(input_dir / "duck.db")],
                   results / "generate.log")
        run_logged([sys.executable, str(converter), "--tbl-dir", str(input_dir / "tbl"),
                    "--out-dir", str(input_dir / "csv")], results / "convert.log")
    elif args.stage == "import-baseline":
        if baseline.exists() or not (input_dir / "csv/lineitem.csv").is_file():
            raise ValueError("baseline exists or SF1 CSV input is missing")
        resolved = results / "import-tpch-sf1.yaml"
        resolved.parent.mkdir(parents=True, exist_ok=True)
        if resolved.exists():
            raise ValueError(f"refusing to overwrite import config: {resolved}")
        source = (config / "import-tpch-sf1.yaml").read_text()
        resolved_text, count = re.subn(r"(?m)^(\s*location:\s*).*$",
                                       lambda m: m.group(1) + str(input_dir / "csv"), source)
        if count != 1:
            raise ValueError("expected one location entry in import-tpch-sf1.yaml")
        resolved.write_text(resolved_text)
        loader = build / "tools/utils/bulk_loader"
        run_logged([str(loader), "-d", str(baseline), "-g", str(config / "graph-tpch.yaml"),
                    "-l", str(resolved), "-p", str(args.threads), "--build-csr-in-mem"],
                   results / "import-baseline.log", env=runtime_env(build))
        if not (baseline / "graph.yaml").is_file():
            raise RuntimeError("bulk loader did not create graph.yaml")
    elif args.stage == "clone-optimized":
        if optimized.exists() or not (baseline / "graph.yaml").is_file():
            raise ValueError("optimized destination exists or pristine baseline is missing")
        optimized.parent.mkdir(parents=True, exist_ok=True)
        run_logged(["cp", "-a", "--reflink=auto", str(baseline), str(optimized)],
                   results / "clone-optimized.log")
    else:
        if not (optimized / "graph.yaml").is_file():
            raise ValueError("missing optimized SF1 database")
        if args.stage == "shared-indexes":
            source = (ROOT / "NeuG/queries/index/tpch/index.cypher").read_text()
            sql = index_sql(source, "shared")
        else:
            parameters = tpch.load_params("1", args.sample)
            sql = "".join(index_sql(tpch.fill_template(q,
                (ROOT / f"NeuG/queries/index/tpch/q{q}/parameter.cypher").read_text(),
                parameters[q]), f"q{q}") for q in PARAMETER_QUERIES)
        query = results / f"{args.stage}-sample{args.sample}.cypher"
        query.parent.mkdir(parents=True, exist_ok=True)
        if query.exists():
            raise ValueError(f"refusing to repeat index setup: {query}")
        query.write_text(sql)
        runner = build / "examples/cpp/query_runner"
        run_logged([str(runner), "--db", str(optimized), "--query-file", str(query),
                    "--access-mode", "schema", "--db-mode", "read-write", "--threads",
                    str(args.threads), "--memory-level", "1", "--runs", "1", "--warmup", "0",
                    "--checkpoint-on-close", "--output", str(results / f"{args.stage}-timing.csv"),
                    "--statement-output", str(results / f"{args.stage}-statements.csv")],
                   results / f"{args.stage}.log", env=runtime_env(build))
    print(f"PASS: {args.stage}: {root}")


if __name__ == "__main__":
    main()
