#!/usr/bin/env python3
"""Adapt the archived upstream Hetionet workload to the generic view selector.

Query text, execution counts, schema and carrier declarations come from the
upstream benchmark. Only complete proper-subpath witnesses are admitted. The
history has no timestamps: frequencies are normalized counts, never observed QPS.
"""
import argparse
import copy
import hashlib
import importlib.util
import json
from pathlib import Path
import subprocess
from collections import defaultdict

import yaml

from myscripts.enumerate_bi_history import annotate_workload, render
from myscripts.index_candidate_refinements import assign_candidate_ids
from myscripts.index_native_materialization import native_realizations
from myscripts.estimate_joint_index_plans import prepare_joint_jobs
from .check_automatic_rewrites import DEFAULT_PROBE, check, require_automatic_witnesses


ROOT = Path(__file__).resolve().parents[1]
ARCHIVE = ROOT / "experiments/hetionet-index-enumeration"


def upstream_adapter():
    source = ARCHIVE / "NeuG/scripts/index/enumerate_hetionet_history.py"
    spec = importlib.util.spec_from_file_location("upstream_hetionet_history", source)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def prepare_job(history):
    adapter = upstream_adapter()
    job = adapter.prepare(Path(history))
    # The upstream experiment admits only proper subpaths, not whole queries.
    job["limits"].update(complete=False, prefixes=False)
    total = job["history_metadata"]["execution_count"]
    if not total:
        raise ValueError("The workload must contain at least one execution")
    job["history_metadata"].update(
        parameter_mode="shared", candidate_generation_allowed=True,
        frequency_semantics="normalized benchmark counts; no observed timestamps or QPS",
        arrival_summary={"window_count": 1, "window_seconds": total,
                         "normalization_only": True})
    for query in job["queries"]:
        query["templates"] = query["names"]
        query["role"] = "workload"
        query["structural_parameters"] = []
        for execution in query["executions"]:
            execution["template"] = query["names"][0]
    return job


def restrict_scope(result):
    adapter = upstream_adapter()
    original_candidates = len(result["candidates"])
    original_uses = len(result["uses"])
    result["uses"] = [use for use in result["uses"] if adapter.proper_subpaths(use)]
    definitions = {key for use in result["uses"] for key in use["definitions"]}
    result["candidates"] = [c for c in result["candidates"] if c["definition_key"] in definitions]
    per_stage = {}
    for use in result["uses"]:
        per_stage.setdefault(use["source"], set()).update(use["definitions"])
    for row in result["coverage"]:
        row["engine_status"] = row["status"]
        row["engine_candidates"] = row.get("candidates")
        if row["status"] == "candidates":
            row["candidates"] = len(per_stage.get(row["source"], set()))
            row["status"] = "candidates" if row["candidates"] else "no_candidate"
    assign_candidate_ids(result)
    annotate_workload(result)
    ids = {c["definition_key"]: c["id"] for c in result["candidates"]}
    for row in result["candidate_workload"]:
        row["candidate_id"] = ids[row["definition_key"]]
    result["benchmark_scope"] = {
        "dataset": "hetionet", "scope": "proper_subpaths",
        "engine_candidate_count": original_candidates,
        "engine_usage_count": original_uses,
        "candidate_count": len(result["candidates"]), "usage_count": len(result["uses"]),
        "frequency_semantics": "count / total benchmark executions, not real arrival rate",
        "parameter_holdout_available": False,
    }
    return result


def save(path, value):
    path.write_text(json.dumps(value, indent=2, ensure_ascii=False) + "\n")


def stratify_plans(prepared, enumeration, max_plans):
    """Budget whole proposals across proved path lengths and read counts.

    This only schedules measurements. No measured reward, reference selection,
    or benchmark query name participates. Narrower keys break within-stratum
    ties before the stable plan ID; no storage or latency claim is made.
    """
    candidates = {c["id"]: c for c in enumeration["candidates"]}
    buckets = defaultdict(lambda: defaultdict(list))
    for plan in prepared["pending_plans"]:
        uses = [enumeration["uses"][i] for i in plan["evidence"]["use_indices"]]
        depth = max(len(read["covered_relationships"]) for use in uses for read in use["reads"])
        arity = len(plan["explicit_views"])
        width = sum(len(candidates[cid]["keys"]) for cid in plan["explicit_views"])
        buckets[plan["query_id"]][(-depth, arity)].append((width, plan["id"], plan))
    selected, coverage = [], {}
    for qid, strata in sorted(buckets.items()):
        queues = [(key, sorted(rows)) for key, rows in sorted(strata.items())]
        chosen, layer = [], 0
        while len(chosen) < max_plans:
            batch = [rows[layer][2] for _, rows in queues if layer < len(rows)]
            if not batch:
                break
            chosen.extend(batch[:max_plans - len(chosen)])
            layer += 1
        selected.extend(chosen)
        coverage[qid] = {"available": sum(len(rows) for rows in strata.values()),
                         "scheduled": len(chosen),
                         "strata": [{"max_path_edges": -key[0], "views": key[1],
                                     "available": len(rows)} for key, rows in queues]}
    out = dict(prepared)
    out["pending_plans"] = selected
    out["measurement_schedule"] = {"policy": "round_robin_path_length_and_view_count",
                                   "max_plans_per_query": max_plans, "queries": coverage,
                                   "uses_cost_or_reference_labels": False}
    out["queries"] = copy.deepcopy(prepared.get("queries", {}))
    for qid, record in coverage.items():
        row = out["queries"].setdefault(qid, {})
        row["measurement_schedule"] = record
        if record["scheduled"] < record["available"]:
            row["truncated"] = True
            row.setdefault("truncation_reasons", []).append("measurement_schedule_limit")
    out["limits"] = dict(prepared.get("limits", {}), measurement_max_plans_per_query=max_plans)
    return out


def prepare_measurement_plans(result, max_plans=4, *, max_views=2):
    schema = yaml.safe_load(Path(result["input"]["schema"]).read_text())
    primary = {v["type_name"]: v["primary_keys"][0]
               for v in schema["schema"]["vertex_types"] if len(v.get("primary_keys", [])) == 1}
    native, accesses, _, rejected = native_realizations(result, primary)
    candidates = {c["id"]: c for c in native["candidates"]}
    prepared = prepare_joint_jobs(native, candidates, accesses,
        {q["id"]: {"work": 1} for q in native["input"]["queries"]},
        max_views=max_views, max_plans=100000, max_combinations=1000000)
    if max_plans is None:
        scheduled = copy.deepcopy(prepared)
        scheduled["measurement_schedule"] = {
            "policy": "all_generated_complete_plans", "max_plans_per_query": None,
            "uses_cost_or_reference_labels": False}
    else:
        scheduled = stratify_plans(prepared, native, max_plans)
    scheduled["native_realization_rejections"] = rejected
    return prepared, scheduled


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--history", type=Path,
                        default=ROOT / "selection/workloads/hetionet-uniform.json")
    parser.add_argument("--engine", type=Path, default=ROOT / "build/examples/cpp/enumerate_bi_history")
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--rewrite-probe", type=Path, default=DEFAULT_PROBE)
    parser.add_argument("--rewrite-timeout", type=float, default=60)
    parser.add_argument("--verify-automatic-rewrites", action="store_true",
                        help="Developer check only: test raw candidates with the implicit rewriter")
    parser.add_argument("--max-measurement-plans", type=int, default=None)
    parser.add_argument("--all-measurements", action="store_true",
                        help="Measure every generated plan; no per-query scheduling cap")
    parser.add_argument("--max-query-views", type=int, default=4,
                        help="Maximum views in an enumerator-proved query rewrite (4 exhausts Hetionet path length)")
    parser.add_argument("--paper-mode", action="store_true",
                        help="Enumerate simple paths with L=4, r=3 and one predicate choice")
    args = parser.parse_args(argv)
    if args.max_measurement_plans is not None and args.max_measurement_plans <= 0:
        parser.error("--max-measurement-plans must be positive")
    if args.max_query_views <= 0:
        parser.error("--max-query-views must be positive")
    output = args.output.resolve()
    output.mkdir(parents=True, exist_ok=True)
    if any((output / name).exists() for name in ("raw-enumeration.json", "result.json")):
        parser.error("Use a fresh output directory; existing enumeration is immutable")
    job = prepare_job(args.history)
    job["limits"]["views"] = args.max_query_views
    if args.paper_mode:
        if any(query.get("parameter_types") for query in job.get("queries", [])):
            parser.error("--paper-mode requires complete literal queries; prepare literal history first")
        job["limits"].update(paper_mode=True, path=4, views=3,
                             predicate_subsets=1)
    if args.all_measurements or args.max_measurement_plans is None:
        job["limits"].update(max_generated=1000000, max_combinations=1000000)
    save(output / "prepared-history.json", job)
    with (output / "engine.log").open("w") as log:
        subprocess.run([str(args.engine.resolve()), str(output / "prepared-history.json"),
                        str(output / "raw-result.json")], stdout=log, stderr=subprocess.STDOUT,
                       check=True)
    result = json.loads((output / "raw-result.json").read_text())
    result["input"] = job
    # The engine emits definition keys; attach the public stable IDs before
    # certification. Benchmark scope selection must not hide an unsupported
    # raw candidate from the automatic-discovery denominator.
    assign_candidate_ids(result)
    annotate_workload(result)
    ids = {c["definition_key"]: c["id"] for c in result["candidates"]}
    for row in result["candidate_workload"]:
        row["candidate_id"] = ids[row["definition_key"]]
    raw_enumeration = output / "raw-enumeration.json"
    save(raw_enumeration, result)
    raw_ids = [candidate['id'] for candidate in result['candidates']]
    rewrite_readiness = {'status': 'not_run', 'purpose': 'optional_development_validation'}
    rewrite_report_path = None
    if args.verify_automatic_rewrites:
        rewrite_report = check(raw_enumeration, job['schema'], output / 'automatic-rewrites',
                               probe=args.rewrite_probe, timeout=args.rewrite_timeout)
        rewrite_readiness = require_automatic_witnesses(rewrite_report)
        rewrite_report_path = str(output / 'automatic-rewrites/report.json')
    result = restrict_scope(result)
    # The generic renderer also refreshes workload accounting.
    report, _ = render(result, max_uses=2)
    report = report.replace("# BI history index candidate report", "# Hetionet history index candidate report", 1)
    (output / "report.md").write_text(report)
    ids = {c["definition_key"]: c["id"] for c in result["candidates"]}
    for row in result["candidate_workload"]:
        row["candidate_id"] = ids[row["definition_key"]]
    save(output / "result.json", result)
    prepared, scheduled = prepare_measurement_plans(result,
        None if args.all_measurements else args.max_measurement_plans,
        max_views=args.max_query_views)
    save(output / "all-proposals.json", prepared)
    save(output / "measurement-plans.json", scheduled)
    save(output / "provenance.json", {
        "history": str(args.history.resolve()),
        "history_sha256": hashlib.sha256(args.history.read_bytes()).hexdigest(),
        "engine": str(args.engine.resolve()),
        "engine_sha256": hashlib.sha256(args.engine.read_bytes()).hexdigest(),
        "upstream_commit": subprocess.check_output(
            ["git", "rev-parse", "upstream/feat/workload-index-enumeration"], cwd=ROOT, text=True).strip(),
        "benchmark_scope": result["benchmark_scope"],
        "automatic_rewrite_scope": {
            "scope": "all_engine_candidates_before_benchmark_scope_filter",
            "raw_enumeration": str(raw_enumeration),
            "raw_enumeration_sha256": hashlib.sha256(raw_enumeration.read_bytes()).hexdigest(),
            "raw_candidate_count": len(raw_ids),
            "raw_candidate_ids": raw_ids,
            "selected_candidate_count": len(result['candidates']),
            "selected_candidate_ids": [candidate['id'] for candidate in result['candidates']],
        },
        "automatic_rewrite_readiness": rewrite_readiness,
        "automatic_rewrite_report": rewrite_report_path,
        "implicit_rewriter_used_for_generation": False,
        "development_rewrite_validation_requested": args.verify_automatic_rewrites,
        "budgets_bytes": [32000000, 128000000],
    })
    print(json.dumps(result["benchmark_scope"], indent=2))


if __name__ == "__main__":
    main()
