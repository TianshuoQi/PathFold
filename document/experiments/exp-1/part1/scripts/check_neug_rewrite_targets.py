#!/usr/bin/env python3
"""Check that NeuG applies every index selected for a query in the Exp-1 manifest.

The manifest lists the selected index targets of a NeuG query in
`rewrite_targets`; the Exp-1 runner passes them to the engine in
NEUG_INDEX_REWRITE_ALLOW_TARGETS. This check copies an index-free baseline
store, builds the workload setup of the manifest exactly as the runner does,
runs each query once with its selection (parameter-dependent indexes are built
for the first parameter group), and reads the rewriter's log. It records the
applied indexes of every query and fails if a selected target is not applied.
It is a separate check: it does not take part in, or change, any measurement.
"""
from __future__ import annotations

import argparse
import importlib.util
import json
import os
from pathlib import Path
import re
import shutil
import sys
import tempfile

DOCS = Path(__file__).resolve().parents[4]
RUNNER = DOCS / "experiments/_shared/scripts/benchmark/run_query_speedup.py"
APPLIED = re.compile(r"Successfully applied (.*)$")


def load_runner():
    spec = importlib.util.spec_from_file_location("run_query_speedup", RUNNER)
    runner = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(runner)
    return runner


# Columns that hold the same value with the KNOWS edge read from its other end
# (NeuG/queries/index/ldbc-bi/bi14): case1_fwd(pA, pB) counts pA's comments that
# reply to pB's messages, as does case2_rev. The rewriter reads one of each pair
# for both edge directions, so a selected column counts as applied when its
# mirror is.
MIRROR = {}
for a, b in (("case1_fwd", "case2_rev"), ("case1_rev", "case2_fwd"),
             ("case3_fwd", "case4_rev"), ("case3_rev", "case4_fwd")):
    MIRROR[f"KNOWS.bi14_{a}"], MIRROR[f"KNOWS.bi14_{b}"] = f"KNOWS.bi14_{b}", f"KNOWS.bi14_{a}"
INDEX_NAME = re.compile(r"\bfill_\w+")
MULTI_LABEL = re.compile(r"multi-label index rewrite with (\d+) physical indexes")


def target_applied(target, lines):
    """`TABLE.property` or `TABLE` (a derived relationship) in an applied-rewrite line.

    The engine names an index `fill_<TABLE>_<column>_..._<column>_<suffix>`. A
    multi-label rewrite logs only its first physical index (e.g. COMMENT) and the
    number of physical indexes; it covers the same column on the other labels.
    """
    table, _, prop = target.partition(".")
    for line in lines:
        for name in INDEX_NAME.findall(line):
            if prop and (f"_{prop}_" in name + "_") and (
                    name.startswith(f"fill_{table}_") or MULTI_LABEL.search(line)):
                return True
            if not prop and name.startswith(f"fill_{table}_"):
                return True
    return False


def run_with_log(engine, text, params, targets, log_path):
    """Execute once, keep the engine log in log_path, and return its applied-rewrite lines."""
    sys.stderr.flush()
    saved = os.dup(2)
    with tempfile.TemporaryFile(mode="w+") as log:
        try:
            os.dup2(log.fileno(), 2)
            engine.execute(text, params, targets=targets)
        finally:
            sys.stderr.flush()
            os.dup2(saved, 2)
            os.close(saved)
        log.seek(0)
        text = log.read()
    log_path.write_text(text)
    return [m[1].strip() for line in text.splitlines() if (m := APPLIED.search(line))]


def main():
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--manifest", type=Path, default=DOCS / "experiments/exp-1/manifest.json")
    parser.add_argument("--workload", default="bi", help="manifest workload (default: bi)")
    parser.add_argument("--baseline", type=Path, required=True, help="closed, index-free NeuG store")
    parser.add_argument("--engine-src", type=Path, required=True)
    parser.add_argument("--build-dir", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True, help="new directory")
    parser.add_argument("--threads", type=int, default=64, help="FILL threads")
    parser.add_argument("--queries", help="comma-separated query IDs (default: all with a selection)")
    args = parser.parse_args()

    # The binding reads DEBUG once at load time; INFO logs then go to stderr.
    os.environ.update(DEBUG="ON", GLOG_logtostderr="1")
    runner = load_runner()
    output = args.output.expanduser().resolve()
    database = output / "database"
    config = {"paths": {"neug_root": str(args.engine_src.expanduser().resolve()),
                        "neug_build_dir": str(args.build_dir.expanduser().resolve()),
                        "database_root": str(output)},
              "databases": {"neug": {f"{args.workload}_optimized": str(database)}},
              "neug_fill_threads": args.threads}
    # Loading the runtime may restart this process; do it before any side effect.
    os.environ["NEUG_ROOT"] = config["paths"]["neug_root"]
    os.environ["NEUG_BUILD_DIR"] = config["paths"]["neug_build_dir"]
    runner.module("speedup_neug", "NeuG/scripts/benchmark/run_workload.py").ensure_local_neug_runtime()

    manifest = json.loads(args.manifest.read_text())
    wanted = set(args.queries.split(",")) if args.queries else None
    queries = [q for q in manifest["queries"] if q["workload"] == args.workload
               and "rewrite_targets" in q["engines"].get("neug", {})
               and (wanted is None or q["query"] in wanted)]
    if not queries:
        parser.error("no query with a rewrite_targets selection")
    if output.exists():
        parser.error(f"output exists: {output}")
    if not (args.baseline / "graph.yaml").is_file():
        parser.error(f"not a NeuG store: {args.baseline}")
    output.mkdir(parents=True)
    shutil.copytree(args.baseline, database)

    report, failed = [], []
    with runner.Engine("neug", args.workload, "optimized", config, output) as engine:
        built = set()
        for source in manifest["setup"]["neug"][args.workload]:
            targets = runner.fill_targets(source)
            if targets and targets <= built:
                continue  # shared structure already built, as in the runner
            engine.setup(source)
            built |= targets
        for query in queries:
            entry = query["engines"]["neug"]
            case = entry["cases"][0]
            if entry.get("parameter_setup"):
                runner.parameter_setup(engine, query, case)
            text, params = runner.prepare_case(engine, query, case, "optimized")
            lines = run_with_log(engine, text, params, entry["rewrite_targets"],
                                 output / f"{query['query']}.log")
            selected = entry["rewrite_targets"].split(",")
            missing = [t for t in selected if not target_applied(t, lines)
                       and not (t in MIRROR and target_applied(MIRROR[t], lines))]
            report.append({"query": query["query"], "selected": selected, "applied": lines,
                           "missing": missing, "status": "FAIL" if missing else "PASS"})
            print(f"{query['query']}: {'FAIL missing ' + ','.join(missing) if missing else 'PASS'}", flush=True)
            if missing:
                failed.append(query["query"])
    (output / "rewrite-targets.json").write_text(json.dumps(report, indent=2) + "\n")
    shutil.rmtree(database)
    print(f"{len(report) - len(failed)}/{len(report)} queries apply every selected index; "
          f"report: {output / 'rewrite-targets.json'}")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
