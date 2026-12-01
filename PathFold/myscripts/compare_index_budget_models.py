#!/usr/bin/env python3
"""Select fixed query policies for comparable measured index pools and budgets.

This produces training-model curves, not held-out deployment speedups. Inputs
must share data, engine, physical backend and parameter provenance. Only their
common measured parameter instances are compared; missing costs are never zero.
"""
import argparse
import copy
from fractions import Fraction
import json
from pathlib import Path

if __package__:
    from .index_runtime_batches import INDEX_REWRITE_POLICY
    from .index_selection import optimize
    from .index_workload_policy import shared_policy_problem
else:
    from index_runtime_batches import INDEX_REWRITE_POLICY
    from index_selection import optimize
    from index_workload_policy import shared_policy_problem


def comparable_problems(sources):
    if not sources:
        raise ValueError("At least one training pool is required")
    contexts = [source["evaluation"]["context"] for source in sources.values()]
    for field in ("dataset", "engine", "parameters", "resources"):
        if len({context["fingerprints"][field] for context in contexts}) != 1:
            raise ValueError("Comparison contexts differ: " + field)
    if len({context["physical_access_context"] for context in contexts}) != 1:
        raise ValueError("Physical backends require separate comparisons")
    if any(context.get("index_rewrite_policy") != INDEX_REWRITE_POLICY for context in contexts):
        raise ValueError("Comparison requires isolated explicit reads without implicit FILL rewrites")
    indexed = {}
    for name, source in sources.items():
        evaluation = source["evaluation"]
        if evaluation.get("status") != "ready":
            raise ValueError("Training pool lacks a ready cost model: " + name)
        for field, expected in (("cost_unit", "seconds"),
                                ("objective_policy", "query_only"),
                                ("frequency_unit", "queries/second"),
                                ("objective_unit", "seconds/second")):
            if evaluation.get(field) != expected:
                raise ValueError("Training comparison requires " + field + "=" + expected + ": " + name)
        if evaluation["context"].get("cost_model") != "measured_complete_query_median_v1":
            raise ValueError("Training comparison requires validated complete-query measured costs: " + name)
        indexed[name] = {query["id"]: query for query in evaluation["problem"]["queries"]}
    common = set.intersection(*(set(rows) for rows in indexed.values()))
    if not common:
        raise ValueError("No common measured parameter instances")
    frequencies = {}
    for qid in common:
        values = {Fraction(str(rows[qid]["frequency"])) for rows in indexed.values()}
        if len(values) != 1:
            raise ValueError("Arrival frequencies differ for instance: " + qid)
        frequencies[qid] = next(iter(values))
    problems, coverage = {}, {}
    for name, source in sources.items():
        problem = copy.deepcopy(source["evaluation"]["problem"])
        problem["queries"] = [indexed[name][qid] for qid in sorted(common)]
        problems[name] = shared_policy_problem(problem, source["execution_enumeration"])
        coverage[name] = {
            "measured_instances_before_intersection": len(indexed[name]),
            "excluded_measured_instances": sorted(set(indexed[name]) - common),
            "upstream_coverage": source.get("runtime_report", {}).get("coverage"),
        }
    return problems, {"common_instances": len(common), "common_query_ids": sorted(common),
        "common_arrivals_per_second": str(sum(frequencies.values(), Fraction())),
        "policy": "One training-weighted plan per shared query over identical measured parameter instances",
        "missing_costs_imputed": False, "pools": coverage}


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--training", action="append", required=True, help="NAME=collector-output-directory")
    parser.add_argument("--budgets", default="0,1048576,4194304,16777216,67108864,134217728,268435456")
    parser.add_argument("--output", required=True)
    parser.add_argument("--max-nodes", type=int, default=10000)
    parser.add_argument("--max-heuristic-evaluations", type=int, default=10000)
    args = parser.parse_args(argv)
    read = lambda path: json.loads(Path(path).read_text(), parse_float=str)
    sources = {}
    for declaration in args.training:
        name, separator, path = declaration.partition("=")
        if not separator or not name or name in sources or Path(name).name != name:
            parser.error("Training declarations require distinct simple NAME=PATH labels")
        directory = Path(path)
        sources[name] = {"evaluation": read(directory / "evaluation.json"),
                         "execution_enumeration": read(directory / "execution-enumeration.json"),
                         "runtime_report": read(directory / "runtime-report.json")}
    budgets = sorted({int(value) for value in args.budgets.split(",")})
    if not budgets or min(budgets) < 0:
        parser.error("Budgets must be nonnegative integer bytes")
    problems, coverage = comparable_problems(sources)
    output = Path(args.output)
    output.mkdir(parents=True, exist_ok=True)
    rows = []
    for name, problem in problems.items():
        baseline = sum((Fraction(query["frequency"]) * Fraction(query["baseline_cost"])
                        for query in problem["queries"]), Fraction())
        for budget in budgets:
            model = copy.deepcopy(problem)
            model["budget_bytes"] = budget
            result = optimize(model, max_nodes=args.max_nodes,
                              max_heuristic_evaluations=args.max_heuristic_evaluations)
            # Deployment must freeze the same plan on the same measured
            # training support, not re-optimize on each pool's larger support.
            result["execution_policy"] = copy.deepcopy(model["execution_policy"])
            result["comparison_common_query_ids"] = coverage["common_query_ids"]
            directory = output / name / str(budget)
            directory.mkdir(parents=True, exist_ok=True)
            for filename, value in (("problem.json", model), ("selection.json", result)):
                (directory / filename).write_text(json.dumps(value, indent=2) + "\n")
            policy_cost = baseline - Fraction(result["cost_breakdown"]["gross_query_saving"])
            rows.append({"pool": name, "budget_bytes": budget, "selected": result["selected"],
                "size_bytes": result["size_bytes"], "baseline_service_seconds_per_second": str(baseline),
                "policy_service_seconds_per_second": str(policy_cost),
                "saved_service_seconds_per_second": result["objective"],
                "training_model_speedup": str(baseline / policy_cost) if policy_cost else None,
                "model_upper_bound": result["upper_bound"],
                "certified_model_ratio": result["guarantee"]["certified_ratio"],
                "optimal_for_supplied_policy_plans": result["optimal_for_supplied_plans"],
                "selection_file": str((directory / "selection.json").resolve())})
    summary = {"coverage": coverage, "rows": rows,
               "scope": "Training model on common measured instances; selected-only held-out deployment remains required"}
    (output / "summary.json").write_text(json.dumps(summary, indent=2) + "\n")
    lines = ["# Training model results at different space budgets", "", summary["scope"], "",
             f"Common measured parameter instances: {coverage['common_instances']}; arrival weight per second: {coverage['common_arrivals_per_second']}. Unmeasured costs are neither set to zero nor extrapolated.", "",
             "| Design pool | Budget MiB | Selected | Storage MiB | Training model speedup | Service seconds saved per second | Model L/U |",
             "|---|---:|---:|---:|---:|---:|---:|"]
    for row in rows:
        ratio = f"{float(Fraction(row['training_model_speedup'])):.4f}×" if row['training_model_speedup'] else "undefined"
        lines.append(f"| {row['pool']} | {row['budget_bytes']/1048576:g} | {len(row['selected'])} | "
                     f"{float(Fraction(row['size_bytes']))/1048576:.4f} | {ratio} | "
                     f"{float(Fraction(row['saved_service_seconds_per_second'])):.6f} | {row['certified_model_ratio']} |")
    (output / "report.md").write_text("\n".join(lines) + "\n")
    print(json.dumps({"common_instances": coverage["common_instances"], "budget_results": len(rows)}))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
