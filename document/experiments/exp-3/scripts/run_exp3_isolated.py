#!/usr/bin/env python3
"""Measure Exp3 with a fresh baseline copy and only one query's index setup at a time."""
from __future__ import annotations
import sys

import argparse
import csv
import hashlib
import json
import os
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parents[3] / "experiments/_shared/scripts/benchmark"))
import re
import shutil
import subprocess
import tempfile
from unittest.mock import patch

import neug_experiment as exp
import run_exp3_sf1 as shared

ROOT = Path(__file__).resolve().parents[3]
SETUP_SCRIPT = {
    "bi": "exp3_bi_isolated_setup.py",
    "lsqb": "prepare_exp3_isolated_other.py",
    "finbench": "prepare_exp3_isolated_other.py",
    "hetionet": "prepare_exp3_isolated_other.py",
    "tpch": "prepare_exp3_tpch_case.py",
}
EXPECTED_COUNTS = {"bi": 17, "lsqb": 7, "finbench": 6, "hetionet": 26, "tpch": 15}


def digest(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def run_worker(db: Path, sql: Path, env: dict[str, str], threads: int) -> tuple[dict, str]:
    process = subprocess.run([sys.executable, str(ROOT / "experiments/exp-3/scripts/run_exp3_sf1.py"),
                              "--worker", "--worker-db", str(db), "--worker-sql", str(sql),
                              "--threads", str(threads)], env=env, text=True, capture_output=True,
                             timeout=600)
    if process.returncode:
        raise RuntimeError(f"query worker failed on {db}: exit={process.returncode}; {process.stderr[-2000:]}")
    return json.loads(process.stdout.strip().splitlines()[-1]), process.stderr


def one_case(case: dict, args: argparse.Namespace, base_env: dict[str, str], identity: dict,
             case_dir: Path) -> dict:
    baseline = args.baseline_root / shared.DB_NAMES[case["workload"]]
    if not (baseline / "graph.yaml").is_file():
        raise ValueError(f"missing SF1 baseline: {baseline}")
    setup_script = ROOT / "experiments/_shared/scripts/benchmark" / SETUP_SCRIPT[case["workload"]]
    if not setup_script.is_file():
        raise ValueError(f"missing setup generator: {setup_script}")
    with tempfile.TemporaryDirectory(prefix=case["id"] + "-", dir=args.work_root) as temporary:
        temp = Path(temporary)
        db = temp / "indexed"
        setup = temp / "setup.cypher"
        subprocess.run([sys.executable, str(setup_script), "--case-id", case["id"],
                        "--manifest", str(args.manifest), "--out-sql", str(setup)], check=True)
        if not setup.read_text().strip():
            raise ValueError(f"empty setup: {case['id']}")
        shutil.copytree(baseline, db)
        # A copied database must not inherit a stale lock from its source.
        (db / "neugdb.lock").unlink(missing_ok=True)
        # A private database is built, measured, and removed for each case.
        # The next case begins from the original unindexed baseline again.
        original_environment = exp.environment
        def static_environment(current_identity, *, build=False):
            env = original_environment(current_identity, build=build)
            env["NEUG_BENCHMARK_SKIP_FILL_MAINTAINERS"] = "1"
            return env
        try:
            with patch.object(exp, "environment", static_environment):
                exp.native(identity, db, setup.read_text(), temp / "construction")
        except subprocess.CalledProcessError as error:
            log_path = temp / "construction/stderr.log"
            detail = log_path.read_text()[-4000:] if log_path.is_file() else ""
            raise RuntimeError(f"index setup failed for {case['id']}: exit={error.returncode}; {detail}") from error
        sql = (args.manifest.parent / case["sql_path"]).resolve()
        baseline_sql = (args.manifest.parent / case.get("baseline_sql_path", case["sql_path"])).resolve()
        indexed, log = run_worker(db, sql, base_env, args.validation_threads)
        prior = args.baseline_evidence.get(case["id"]) if args.baseline_evidence else None
        if prior:
            shared.check_correctness(case, {case["id"]: prior})
            if prior["baseline_database"] != str(baseline.resolve()) or prior["baseline_inventory_sha256"] != shared.database_inventory(baseline):
                raise ValueError(f"baseline evidence does not match database: {case['id']}")
            if indexed["result_sha256"] == prior["optimized_result_sha256"]:
                comparison = prior["comparison"]
            elif indexed["result_sha256"] == prior["baseline_result_sha256"]:
                comparison = {"passed": True, "mode": "exact"}
            else:
                prior = None
        if not prior:
            disabled = dict(base_env, NEUG_DISABLE_INDEX_REWRITE="1")
            original, _ = run_worker(baseline, baseline_sql, disabled, args.validation_threads)
            if original["ordered"] != indexed["ordered"]:
                raise ValueError(f"ordering mode differs: {case['id']}")
            comparison = shared.compare_results(original["result_rows"], indexed["result_rows"], original["ordered"])
            baseline_rows, baseline_sha = original["rows"], original["result_sha256"]
        else:
            baseline_rows, baseline_sha = prior["baseline_rows"], prior["baseline_result_sha256"]
        if not comparison["passed"]:
            raise ValueError(f"results differ: {case['id']}")
        hits = set()
        for line in log.splitlines():
            found = shared.SUCCESS.search(line)
            if found:
                hits.update(re.findall(r"[A-Za-z0-9_.-]+", found[1]))
        if not any(any(target.casefold() in hit.casefold() for hit in hits)
                   for target in case["expected_indexes"]):
            raise ValueError(f"target index not hit: {case['id']}")
        tsv = temp / "query.tsv"
        tsv.write_text(f"{case['id']}\t{sql}\t\n")
        profile = temp / "profile.log"
        compiled = temp / "compiled.csv"
        with compiled.open("w") as stdout, profile.open("w") as stderr:
            subprocess.run([str(args.probe), str(db), str(tsv), "1", "3", str(args.timing_threads)],
                           env=base_env, stdout=stdout, stderr=stderr, check=True, timeout=600)
        with compiled.open(newline="") as handle:
            samples = shared.parse_profile(profile.read_text(), list(csv.DictReader(handle)), [case])
        formal = [sample["rewrite_us"] for sample in samples if sample["phase"] == "formal"]
        record = {"case": case["id"], "workload": case["workload"], "query": case["query"],
                  "parameter": case.get("parameter", ""), "setup_sha256": digest(setup),
                  "baseline_database": str(baseline.resolve()), "isolated_database_removed": True,
                  "baseline_rows": baseline_rows, "optimized_rows": indexed["rows"],
                  "baseline_result_sha256": baseline_sha,
                  "optimized_result_sha256": indexed["result_sha256"],
                  "comparison": comparison, "target_hits": sorted(hits),
                  "rewrite_mean_ms": round(sum(formal) / len(formal) / 1000, 6),
                  "rewrite_max_ms": round(max(formal) / 1000, 6), "samples": samples}
    # The temporary directory (and its only-index database) has been removed.
    case_dir.write_text(json.dumps(record, ensure_ascii=False, indent=2) + "\n")
    return record


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ("manifest", "baseline_root", "work_root", "results", "neug_root", "build_dir", "probe"):
        parser.add_argument("--" + name.replace("_", "-"), type=Path, required=True)
    parser.add_argument("--case", action="append", default=[])
    parser.add_argument("--continue-on-error", action="store_true")
    parser.add_argument("--baseline-evidence", type=Path)
    parser.add_argument("--validation-threads", type=int, default=64)
    parser.add_argument("--timing-threads", type=int, default=8)
    args = parser.parse_args()
    baseline_evidence_sha256 = digest(args.baseline_evidence) if args.baseline_evidence else None
    args.baseline_evidence = json.loads(args.baseline_evidence.read_text()) if args.baseline_evidence else None
    cases = shared.select_cases(shared.load_cases(args.manifest), args.case, [])
    if not args.case:
        counts = {workload: sum(case["workload"] == workload for case in cases)
                  for workload in EXPECTED_COUNTS}
        if counts != EXPECTED_COUNTS:
            raise ValueError(f"incomplete Exp3 workload: {counts} != {EXPECTED_COUNTS}")
    args.work_root.mkdir(parents=True, exist_ok=True)
    args.results.mkdir(parents=True, exist_ok=True)
    library = [args.build_dir / p for p in ("src", "lib", "third_party/protobuf/lib",
                                            "third_party/arrow/lib", "third_party/libgrape-lite/lib")]
    env = dict(os.environ)
    env["PYTHONPATH"] = os.pathsep.join([str(args.build_dir / "tools/python_bind"),
                                         str(args.neug_root / "tools/python_bind")])
    env["LD_LIBRARY_PATH"] = os.pathsep.join(map(str, library))
    env["GLOG_logtostderr"] = "1"
    env["NEUG_BENCHMARK_SKIP_FILL_MAINTAINERS"] = "1"
    env.pop("NEUG_DISABLE_INDEX_REWRITE", None)
    identity = {"root": str(args.neug_root), "build_dir": str(args.build_dir),
                "runner": str(args.build_dir / "examples/cpp/query_runner")}
    metadata = {"manifest_sha256": digest(args.manifest), "engine_library_sha256": digest(args.build_dir / "src/libneug.so"),
                "probe_sha256": digest(args.probe), "validation_threads": args.validation_threads,
                "baseline_evidence_sha256": baseline_evidence_sha256,
                "timing_threads": args.timing_threads, "warmups_per_query": 1,
                "formal_compilations_per_query": 3, "database_policy": "fresh baseline copy; one query setup; delete copy before next case"}
    metadata_file = args.results / "run.json"
    if metadata_file.exists() and json.loads(metadata_file.read_text()) != metadata:
        raise ValueError("resume metadata differs; use a fresh results directory")
    metadata_file.write_text(json.dumps(metadata, indent=2) + "\n")
    failures = []
    for case in cases:
        output = args.results / (case["id"] + ".json")
        if output.exists():
            print("reused", case["id"], flush=True)
            continue
        try:
            record = one_case(case, args, env, identity, output)
            (args.results / (case["id"] + ".error.json")).unlink(missing_ok=True)
            print("validated", case["id"], f"{record['rewrite_mean_ms']:.3f} ms", flush=True)
        except Exception as error:
            failures.append(case["id"])
            (args.results / (case["id"] + ".error.json")).write_text(
                json.dumps({"case": case["id"], "error": str(error)}, ensure_ascii=False, indent=2) + "\n")
            print("FAILED", case["id"], str(error)[-500:], flush=True)
            if not args.continue_on_error:
                raise
    if failures:
        raise RuntimeError(f"{len(failures)} isolated cases failed: {', '.join(failures)}")


if __name__ == "__main__":
    main()
