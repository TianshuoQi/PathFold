#!/usr/bin/env python3
"""Measure one verified, uncached rewrite per SF1 query on prepared NeuG databases.

The input manifest lists already rendered Cypher, one parameter set per query.
Correctness evidence must come from executing that exact SQL with rewriting off
and on against independent baseline/optimized databases. The runner refuses to
publish timings if that evidence or the intended index hit is missing.
"""
from __future__ import annotations

import argparse
import csv
import hashlib
import json
import math
import os
from pathlib import Path
import re
import statistics
import subprocess
import sys
import tempfile

WORKLOADS = {"bi", "lsqb", "finbench", "hetionet", "tpch"}
FLOAT_REL_TOL = 1e-9
FLOAT_ABS_TOL = 1e-9
DB_NAMES = {"bi": "bi-sf1", "lsqb": "lsqb-sf1", "finbench": "finbench-sf1",
            "hetionet": "hetionet", "tpch": "tpch-sf1"}
TIMER = re.compile(r"NEUG_INDEX_REWRITE_PROFILE label=(\S+) elapsed_us=(\S+)")
SUCCESS = re.compile(r"Successfully applied .*?(?:index rewrite|index read|index existence filter|index guard|count presence index|count index|aggregate SET|online window aggregate index|online weight aggregate index|shared endpoint key index).*?: (.+?)(?: \([^()]*\))?\s*$")
BEGIN = re.compile(r"^COMPILE_BEGIN (\S+)$")
END = re.compile(r"^COMPILE_OK (\S+)$")


def digest(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def has_unrendered_parameters(sql: str, case: dict) -> bool:
    if "{}" in sql:
        return True
    names = set(re.findall(r"\$([A-Za-z_]\w*)", sql))
    if case.get("allow_pattern_agg_variables"):
        if case["id"] != "bi-bi15" or "pattern_agg(" not in sql:
            raise ValueError("pattern_agg variable exception is only valid for BI15")
        names -= {"s", "t", "arg0", "arg1"}
    if case.get("allow_weighted_path_variables"):
        if case["id"] not in {"bi-bi19", "bi-bi20"} or "WSHORTEST" not in sql:
            raise ValueError("weighted path variable exception is only valid for BI19/BI20")
        names -= {"s", "t"}
    return bool(names)


def load_cases(path: Path) -> list[dict]:
    manifest = json.loads(path.read_text())
    cases = manifest["cases"]
    seen = set()
    for case in cases:
        key = (case["workload"], case["query"])
        if key in seen or case["workload"] not in WORKLOADS:
            raise ValueError(f"duplicate or unknown query: {key}")
        seen.add(key)
        if not re.fullmatch(r"[A-Za-z0-9_.-]+", case["id"]):
            raise ValueError(f"invalid case id: {case['id']}")
        if not case.get("expected_indexes") or not all(
            re.fullmatch(r"[A-Za-z0-9_.-]+", name) for name in case["expected_indexes"]
        ):
            raise ValueError(f"missing intended index names: {key}")
        sql = (path.parent / case["sql_path"]).resolve()
        if digest(sql) != case["sql_sha256"]:
            raise ValueError(f"changed query SQL: {key}")
        if has_unrendered_parameters(sql.read_text(), case):
            raise ValueError(f"unrendered query parameters: {key}")
        if "baseline_sql_path" in case or "baseline_sql_sha256" in case:
            if not case.get("baseline_sql_path") or not case.get("baseline_sql_sha256"):
                raise ValueError(f"incomplete baseline SQL reference: {key}")
            baseline_sql = (path.parent / case["baseline_sql_path"]).resolve()
            if digest(baseline_sql) != case["baseline_sql_sha256"]:
                raise ValueError(f"changed baseline SQL: {key}")
            if has_unrendered_parameters(baseline_sql.read_text(), case):
                raise ValueError(f"unrendered baseline query parameters: {key}")
    if len({c["id"] for c in cases}) != len(cases):
        raise ValueError("duplicate case id")
    if not cases:
        raise ValueError("empty manifest")
    return cases


def check_correctness(case: dict, evidence: dict) -> None:
    row = evidence.get(case["id"])
    if not row or row.get("sql_sha256") != case["sql_sha256"]:
        raise ValueError(f"missing correctness evidence for {case['id']}")
    if row.get("baseline_sql_sha256", case["sql_sha256"]) != case.get("baseline_sql_sha256", case["sql_sha256"]):
        raise ValueError(f"baseline query changed: {case['id']}")
    if row.get("baseline_database") == row.get("optimized_database"):
        raise ValueError(f"baseline and optimized databases overlap: {case['id']}")
    if row.get("baseline_status") != "OK" or row.get("optimized_status") != "OK":
        raise ValueError(f"query execution failed: {case['id']}")
    if not row.get("baseline_result_sha256") or not row.get("optimized_result_sha256"):
        raise ValueError(f"missing result digests: {case['id']}")
    if row["baseline_result_sha256"] != row["optimized_result_sha256"]:
        comparison = row.get("comparison", {})
        if (comparison.get("passed") is not True or comparison.get("mode") != "numeric_tolerance"
                or comparison.get("rel_tol") != FLOAT_REL_TOL
                or comparison.get("abs_tol") != FLOAT_ABS_TOL
                or comparison.get("rows_compared") != row.get("baseline_rows")
                or row.get("baseline_rows") != row.get("optimized_rows")
                or not isinstance(comparison.get("float_values_compared"), int)
                or comparison["float_values_compared"] < 1
                or not all(isinstance(comparison.get(key), (int, float))
                           and math.isfinite(comparison[key]) and comparison[key] >= 0
                           for key in ("max_abs_difference", "max_rel_difference"))):
            raise ValueError(f"query results differ: {case['id']}")
    if row.get("optimized_rewrite_index") not in case["expected_indexes"]:
        raise ValueError(f"intended index was not confirmed during execution: {case['id']}")


def canonical_result(rows: list, ordered: bool) -> str:
    values = [json.dumps(row, sort_keys=True, ensure_ascii=False, separators=(",", ":")) for row in rows]
    if not ordered:
        values.sort()
    return hashlib.sha256(("\n".join(values) + "\n").encode()).hexdigest()


def canonical_rows(rows: list, ordered: bool) -> list:
    if ordered:
        return rows
    return sorted(rows, key=lambda row: json.dumps(row, sort_keys=True, ensure_ascii=False,
                                                   separators=(",", ":"), allow_nan=False))


def compare_results(left: list, right: list, ordered: bool) -> dict:
    """Compare complete rows, permitting only finite float roundoff."""
    if len(left) != len(right):
        raise ValueError(f"row count differs: {len(left)} versus {len(right)}")
    stats = {"passed": True, "mode": "numeric_tolerance", "rel_tol": FLOAT_REL_TOL,
             "abs_tol": FLOAT_ABS_TOL, "rows_compared": len(left),
             "float_values_compared": 0, "max_abs_difference": 0.0,
             "max_rel_difference": 0.0}

    def equal(a, b, path):
        if type(a) is float and type(b) is float:
            if not (math.isfinite(a) and math.isfinite(b)):
                raise ValueError(f"nonfinite float at {path}")
            difference = abs(a - b)
            relative = difference / max(abs(a), abs(b)) if a or b else 0.0
            stats["float_values_compared"] += 1
            stats["max_abs_difference"] = max(stats["max_abs_difference"], difference)
            stats["max_rel_difference"] = max(stats["max_rel_difference"], relative)
            if not math.isclose(a, b, rel_tol=FLOAT_REL_TOL, abs_tol=FLOAT_ABS_TOL):
                raise ValueError(f"float differs at {path}: {a!r} versus {b!r}")
            return
        if type(a) is not type(b):
            raise ValueError(f"type differs at {path}: {type(a).__name__} versus {type(b).__name__}")
        if isinstance(a, dict):
            if a.keys() != b.keys():
                raise ValueError(f"columns differ at {path}")
            for key in a:
                equal(a[key], b[key], f"{path}.{key}")
        elif isinstance(a, list):
            if len(a) != len(b):
                raise ValueError(f"list length differs at {path}")
            for index, (value_a, value_b) in enumerate(zip(a, b)):
                equal(value_a, value_b, f"{path}[{index}]")
        elif a != b:
            raise ValueError(f"value differs at {path}: {a!r} versus {b!r}")

    for index, (row_a, row_b) in enumerate(zip(canonical_rows(left, ordered),
                                                canonical_rows(right, ordered))):
        equal(row_a, row_b, f"row[{index}]")
    return stats


def select_cases(cases: list[dict], case_ids: list[str], workloads: list[str]) -> list[dict]:
    known_ids = {case["id"] for case in cases}
    if set(case_ids) - known_ids:
        raise ValueError(f"unknown cases: {sorted(set(case_ids) - known_ids)}")
    if set(workloads) - WORKLOADS:
        raise ValueError(f"unknown workloads: {sorted(set(workloads) - WORKLOADS)}")
    selected = [case for case in cases if (not case_ids or case["id"] in case_ids)
                and (not workloads or case["workload"] in workloads)]
    if not selected:
        raise ValueError("selection has no queries")
    return selected


def evidence_path_check(case: dict, row: dict, baseline_root: Path, db_root: Path) -> None:
    db_name = DB_NAMES[case["workload"]]
    if (Path(row["baseline_database"]).resolve() != (baseline_root / db_name).resolve()
            or Path(row["optimized_database"]).resolve() != (db_root / db_name).resolve()):
        raise ValueError(f"database paths changed for {case['id']}")


def database_inventory(path: Path) -> str:
    """Detect changes to database files between correctness and timing runs."""
    if not (path / "graph.yaml").is_file():
        raise ValueError(f"missing database: {path}")
    summary = hashlib.sha256()
    for file in sorted(path.rglob("*")):
        if not file.is_file() or file.name.endswith(".lock"):
            continue
        stat = file.stat()
        summary.update(f"{file.relative_to(path)}\t{stat.st_size}\t{stat.st_mtime_ns}\n".encode())
    summary.update(digest(path / "graph.yaml").encode())
    return summary.hexdigest()


def evidence_inventory_check(case: dict, row: dict) -> None:
    for side in ("baseline", "optimized"):
        path = Path(row[side + "_database"])
        if row.get(side + "_inventory_sha256") != database_inventory(path):
            raise ValueError(f"{side} database changed since validation: {case['id']}")


def save_evidence(path: Path, evidence: dict) -> None:
    content = json.dumps(evidence, ensure_ascii=False, indent=2) + "\n"
    with tempfile.NamedTemporaryFile("w", dir=path.parent, prefix=path.name + ".",
                                     suffix=".tmp", delete=False) as handle:
        temporary = Path(handle.name)
        handle.write(content)
        handle.flush()
        os.fsync(handle.fileno())
    try:
        os.replace(temporary, path)
    finally:
        temporary.unlink(missing_ok=True)


def validation_worker(args: argparse.Namespace) -> None:
    # A fresh process is essential: the disable flag is read at bind time and
    # neither a plan cache nor a prior connection may leak between variants.
    root = Path(__file__).resolve().parents[3]
    sys.path.insert(0, str(root / "NeuG/scripts/benchmark"))
    import run_workload as rw
    neug = rw.import_local_neug("")
    db, conn = rw.open_neug_database(neug, str(args.worker_db), True, args.threads)
    try:
        sql = args.worker_sql.read_text()
        tagged = f"// exp3-{os.getpid()}\n" + sql
        try:
            result = conn.execute(tagged, access_mode="read", parameters={},
                                  num_threads=args.threads)
        except TypeError:
            result = rw.execute_neug(conn, tagged, {}, "read")
        rows = rw.materialize_rows(result, 0)
        ordered = bool(re.search(r"\bORDER\s+BY\b", sql, re.I))
        print(json.dumps({"status": "OK", "result_sha256": canonical_result(rows, ordered),
                          "rows": len(rows), "ordered": ordered, "result_rows": rows},
                         ensure_ascii=False, allow_nan=False))
    finally:
        rw.close_if_possible(conn)
        rw.close_if_possible(db)


def produce_correctness(args: argparse.Namespace) -> None:
    all_cases = load_cases(args.manifest)
    cases = select_cases(all_cases, args.case, args.workload)
    args.correctness.parent.mkdir(parents=True, exist_ok=True)
    library = [args.build_dir / p for p in ("src", "lib", "third_party/protobuf/lib",
                                             "third_party/arrow/lib", "third_party/libgrape-lite/lib")]
    env = dict(os.environ)
    env["PYTHONPATH"] = os.pathsep.join([str(args.neug_root / "tools/python_bind"),
                                         str(args.build_dir / "tools/python_bind")])
    env["LD_LIBRARY_PATH"] = os.pathsep.join(map(str, library))
    env["GLOG_logtostderr"] = "1"
    env["NEUG_BENCHMARK_SKIP_FILL_MAINTAINERS"] = "1"
    evidence = json.loads(args.correctness.read_text()) if args.correctness.exists() else {}
    if not isinstance(evidence, dict):
        raise ValueError("correctness evidence must be a JSON object")
    case_by_id = {case["id"]: case for case in all_cases}
    for identifier, row in evidence.items():
        if identifier not in case_by_id:
            raise ValueError(f"unknown existing evidence case: {identifier}")
        check_correctness(case_by_id[identifier], {identifier: row})
        evidence_path_check(case_by_id[identifier], row, args.baseline_root, args.db_root)
        evidence_inventory_check(case_by_id[identifier], row)
    for case in cases:
        if case["id"] in evidence:
            print(f"reused {case['id']}", flush=True)
            continue
        sql = (args.manifest.parent / case["sql_path"]).resolve()
        baseline_sql = (args.manifest.parent / case.get("baseline_sql_path", case["sql_path"])).resolve()
        outcomes = {}
        db_name = DB_NAMES[case["workload"]]
        inventories = {side: database_inventory(database) for side, database in
                       (("baseline", args.baseline_root / db_name),
                        ("optimized", args.db_root / db_name))}
        for side, database in (("baseline", args.baseline_root / db_name),
                               ("optimized", args.db_root / db_name)):
            if not (database / "graph.yaml").is_file():
                raise ValueError(f"missing {side} database: {database}")
            local_env = dict(env)
            if side == "baseline":
                local_env["NEUG_DISABLE_INDEX_REWRITE"] = "1"
            else:
                local_env.pop("NEUG_DISABLE_INDEX_REWRITE", None)
            side_sql = baseline_sql if side == "baseline" else sql
            completed = subprocess.run([sys.executable, str(Path(__file__).resolve()), "--worker",
                                        "--worker-db", str(database), "--worker-sql", str(side_sql),
                                        "--threads", str(args.threads)], env=local_env,
                                       capture_output=True, text=True,
                                       timeout=getattr(args, "timeout_seconds", 600))
            if completed.returncode:
                raise RuntimeError(f"{case['id']} {side} failed: {completed.stderr[-2000:]}")
            outcomes[side] = json.loads(completed.stdout.strip().splitlines()[-1])
            outcomes[side + "_log"] = completed.stderr
        hits = set()
        for line in outcomes["optimized_log"].splitlines():
            match = SUCCESS.search(line)
            if match:
                hits.update(re.findall(r"[A-Za-z0-9_.-]+", match[1]))
        intended = next((name for name in case["expected_indexes"]
                         if any(name.casefold() in hit.casefold() for hit in hits)), None)
        if outcomes["baseline"]["ordered"] != outcomes["optimized"]["ordered"]:
            raise ValueError(f"result ordering mode differs: {case['id']}")
        comparison = compare_results(outcomes["baseline"]["result_rows"],
                                     outcomes["optimized"]["result_rows"],
                                     outcomes["baseline"]["ordered"])
        if outcomes["baseline"]["result_sha256"] == outcomes["optimized"]["result_sha256"]:
            comparison["mode"] = "exact"
        row = {"sql_sha256": case["sql_sha256"],
               "baseline_sql_sha256": case.get("baseline_sql_sha256", case["sql_sha256"]),
               "baseline_database": str((args.baseline_root / db_name).resolve()),
               "optimized_database": str((args.db_root / db_name).resolve()),
               "baseline_inventory_sha256": inventories["baseline"],
               "optimized_inventory_sha256": inventories["optimized"],
               "baseline_status": outcomes["baseline"]["status"],
               "optimized_status": outcomes["optimized"]["status"],
               "baseline_result_sha256": outcomes["baseline"]["result_sha256"],
               "optimized_result_sha256": outcomes["optimized"]["result_sha256"],
               "baseline_rows": outcomes["baseline"]["rows"],
               "optimized_rows": outcomes["optimized"]["rows"],
               "comparison": comparison,
               "optimized_rewrite_index": intended}
        check_correctness(case, {case["id"]: row})
        evidence_inventory_check(case, row)
        evidence[case["id"]] = row
        save_evidence(args.correctness, evidence)
        print(f"validated {case['id']} ({row['optimized_rows']} rows)", flush=True)
    print(f"correctness evidence: {len(evidence)}/{len(all_cases)} queries", flush=True)


def parse_profile(log: str, compiled: list[dict], cases: list[dict]) -> list[dict]:
    expected = [(case, phase, sample) for case in cases for phase, sample in
                [("warmup", 0), ("formal", 0), ("formal", 1), ("formal", 2)]]
    if len(compiled) != len(expected):
        raise ValueError("missing compile samples")
    for actual, (case, phase, sample) in zip(compiled, expected):
        if (actual["label"], actual["phase"], actual["sample"], actual["compiled"]) != (
            case["id"], phase, str(sample), "1"
        ):
            raise ValueError("failed, missing, or reordered compilation")
    results = []
    active = None
    passes = []
    hits = set()
    for line in log.splitlines():
        start = BEGIN.match(line)
        if start:
            if active is not None or len(results) >= len(expected):
                raise ValueError("nested or extra compilation")
            case, phase, sample = expected[len(results)]
            active = f"{case['id']}:{phase}:{sample}"
            if start[1] != active:
                raise ValueError("compilation boundary mismatch")
            passes, hits = [], set()
        timer = TIMER.search(line)
        if timer and timer[1] != "unlabeled":
            if active != timer[1]:
                raise ValueError("orphan rewrite timer")
            value = float(timer[2])
            if not math.isfinite(value) or value < 0:
                raise ValueError("invalid native timer")
            passes.append(value)
        success = SUCCESS.search(line)
        if success and active is not None:
            hits.update(re.findall(r"[A-Za-z0-9_.-]+", success[1]))
        end = END.match(line)
        if end:
            if end[1] != active:
                raise ValueError("completion boundary mismatch")
            case, phase, sample = expected[len(results)]
            if not passes or sum(passes) <= 0:
                raise ValueError(f"missing rewrite timing: {active}")
            if not any(any(name.casefold() in hit.casefold() for hit in hits)
                       for name in case["expected_indexes"]):
                raise ValueError(f"intended index rewrite missing: {active}")
            results.append({"case": case["id"], "phase": phase, "sample": sample,
                            "rewrite_us": sum(passes), "passes": len(passes),
                            "indexes": sorted(hits)})
            active = None
    if active is not None or len(results) != len(expected):
        raise ValueError("incomplete native profile")
    return results


def run(args: argparse.Namespace) -> None:
    all_cases = load_cases(args.manifest)
    cases = select_cases(all_cases, args.case, args.workload)
    if not args.case and not args.workload and {case["workload"] for case in cases} != WORKLOADS:
        raise ValueError("formal Exp3 requires BI, LSQB, FinBench, Hetionet and TPC-H")
    evidence = json.loads(args.correctness.read_text())
    for case in cases:
        check_correctness(case, evidence)
        actual = Path(evidence[case["id"]]["optimized_database"]).resolve()
        expected = (args.db_root / DB_NAMES[case["workload"]]).resolve()
        if actual != expected:
            raise ValueError(f"correctness evidence used another optimized database: {case['id']}")
        evidence_inventory_check(case, evidence[case["id"]])
    if args.results.exists():
        raise ValueError("use a fresh results directory")
    for workload in {case["workload"] for case in cases}:
        if not (args.db_root / DB_NAMES[workload] / "graph.yaml").is_file():
            raise ValueError(f"missing indexed database: {workload}")
    args.results.mkdir(parents=True)
    metadata = {
        "manifest_sha256": digest(args.manifest),
        "correctness_sha256": digest(args.correctness),
        "probe_sha256": digest(args.probe),
        "engine_library_sha256": digest(args.build_dir / "src/libneug.so") if args.build_dir else None,
        "threads": args.threads,
        "warmups_per_query": 1,
        "formal_compilations_per_query": 3,
        "timing_boundary": "sum of native index rewrite visits in uncached compilePlan",
        "database_paths": {
            workload: str((args.db_root / DB_NAMES[workload]).resolve())
            for workload in sorted({case["workload"] for case in cases})
        },
        "database_inventories": {
            workload: database_inventory(args.db_root / DB_NAMES[workload])
            for workload in sorted({case["workload"] for case in cases})
        },
    }
    (args.results / "run.json").write_text(json.dumps(metadata, indent=2) + "\n")
    all_samples = []
    rows = []
    for workload in sorted({case["workload"] for case in cases}):
        selected = [case for case in cases if case["workload"] == workload]
        directory = args.results / workload
        directory.mkdir()
        tsv = directory / "queries.tsv"
        tsv.write_text("".join(f"{c['id']}\t{(args.manifest.parent / c['sql_path']).resolve()}\t\n" for c in selected))
        probe_env = dict(os.environ)
        probe_env["NEUG_BENCHMARK_SKIP_FILL_MAINTAINERS"] = "1"
        with (directory / "compiled.csv").open("w") as stdout, (directory / "profile.log").open("w") as stderr:
            subprocess.run([str(args.probe), str(args.db_root / DB_NAMES[workload]), str(tsv), "1", "3", str(args.threads)],
                           stdout=stdout, stderr=stderr, env=probe_env, check=True)
        with (directory / "compiled.csv").open(newline="") as handle:
            compiled = list(csv.DictReader(handle))
        samples = parse_profile((directory / "profile.log").read_text(), compiled, selected)
        all_samples.extend(samples)
        for case in selected:
            formal = [s["rewrite_us"] for s in samples if s["case"] == case["id"] and s["phase"] == "formal"]
            rows.append({"workload": workload, "query": case["query"], "parameter": case.get("parameter", ""),
                         "rewrite_mean_ms": f"{statistics.mean(formal) / 1000:.3f}",
                         "rewrite_max_ms": f"{max(formal) / 1000:.3f}",
                         "under_1ms": str(max(formal) < 1000).lower(),
                         "correct": "true", "rewritten": "true", "formal_samples": len(formal)})
    with (args.results / "samples.jsonl").open("w") as handle:
        for sample in all_samples:
            handle.write(json.dumps(sample) + "\n")
    with (args.results / "rewrite-times.csv").open("w", newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=list(rows[0]))
        writer.writeheader()
        writer.writerows(rows)
    within = sum(row["under_1ms"] == "true" for row in rows)
    scope = "partial" if len(cases) != len(all_cases) else "full"
    print(f"PASS ({scope}): {len(rows)} correctly executed and intended-index-rewritten queries; "
          f"{within}/{len(rows)} have every formal rewrite below 1 ms")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--manifest", type=Path)
    parser.add_argument("--correctness", type=Path)
    parser.add_argument("--db-root", type=Path)
    parser.add_argument("--baseline-root", type=Path)
    parser.add_argument("--neug-root", type=Path)
    parser.add_argument("--build-dir", type=Path)
    parser.add_argument("--probe", type=Path)
    parser.add_argument("--results", type=Path)
    parser.add_argument("--worker-db", type=Path)
    parser.add_argument("--worker-sql", type=Path)
    parser.add_argument("--threads", type=int, default=8)
    parser.add_argument("--timeout-seconds", type=int, default=600,
                        help="maximum wall time for each correctness execution")
    parser.add_argument("--case", action="append", default=[], help="select one case ID; repeatable")
    parser.add_argument("--workload", action="append", default=[], help="select one workload; repeatable")
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--validate", action="store_true")
    mode.add_argument("--measure", action="store_true")
    mode.add_argument("--worker", action="store_true")
    args = parser.parse_args()
    if args.threads < 1 or args.timeout_seconds < 1:
        parser.error("--threads and --timeout-seconds must be positive")
    needed = (["worker_db", "worker_sql"] if args.worker else
              ["manifest", "correctness", "db_root", "baseline_root", "neug_root", "build_dir"] if args.validate else
              ["manifest", "correctness", "db_root", "probe", "results"])
    for name in needed:
        if getattr(args, name) is None:
            parser.error(f"--{name.replace('_', '-')} is required")
    if args.worker:
        validation_worker(args)
    elif args.validate:
        produce_correctness(args)
    else:
        run(args)


if __name__ == "__main__":
    main()
