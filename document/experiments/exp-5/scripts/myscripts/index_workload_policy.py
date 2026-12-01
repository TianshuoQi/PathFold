"""Exact cost model for one frozen plan per shared parameterized query.

Measured parameter-specific plan minima are an oracle policy unless an online
cost model chooses them. This transformation instead admits only plans measured
on the same training instances and aggregates their costs with observed arrival
frequencies. Selection and held-out deployment can then use the same policy.
"""
import argparse
import copy
from fractions import Fraction
import json
from pathlib import Path


def shared_policy_problem(problem, execution_enumeration):
    if problem.get("mode", "plans") != "plans":
        raise ValueError("A frozen query policy requires complete alternative plans")
    instances = {query["id"]: query for query in execution_enumeration["input"]["queries"]
                 if query.get("role") != "computation_source"}
    grouped = {}
    for query in problem["queries"]:
        if query["id"] not in instances:
            raise ValueError("Selection cost has no execution provenance: " + query["id"])
        source = instances[query["id"]]
        shared = source.get("shared_query_id")
        if not shared or not source.get("parameter_sha256"):
            raise ValueError("Shared query and parameter provenance are required")
        if Fraction(str(query["frequency"])) > 0:
            grouped.setdefault(shared, []).append(query)
    out = copy.deepcopy(problem)
    out["queries"] = []
    coverage = {}
    for shared, rows in sorted(grouped.items()):
        frequency = sum((Fraction(str(row["frequency"])) for row in rows), Fraction())
        by_instance = [{plan["id"]: plan for plan in row["plans"]} for row in rows]
        common = set.intersection(*(set(plans) for plans in by_instance))
        alternatives = []
        for pid in sorted(common):
            plans = [plans[pid] for plans in by_instance]
            requirements = {tuple(sorted(plan["requires"])) for plan in plans}
            if len(requirements) != 1:
                raise ValueError("The same shared plan changes its physical requirements: " + pid)
            cost = sum((Fraction(str(row["frequency"])) * Fraction(str(plan["cost"]))
                        for row, plan in zip(rows, plans)), Fraction()) / frequency
            plan = copy.deepcopy(plans[0])
            plan["cost"] = str(cost)
            alternatives.append(plan)
        baseline = sum((Fraction(str(row["frequency"])) * Fraction(str(row["baseline_cost"]))
                        for row in rows), Fraction()) / frequency
        out["queries"].append({"id": shared, "frequency": str(frequency),
                               "baseline_cost": str(baseline), "plans": alternatives})
        coverage[shared] = {"training_instances": [row["id"] for row in rows],
                            "frequency": str(frequency), "common_plans": len(common),
                            "union_plans": len(set().union(*(set(p) for p in by_instance)))}
    out["execution_policy"] = {
        "kind": "one_fixed_plan_per_shared_query",
        "selection_uses_holdout_costs": False,
        "parameter_specific_oracle_minima": False,
        "costs": "Training-arrival-weighted complete-plan means over identical measured instances",
        "missing_measurements": "Excluded only by the upstream explicit partial-workload contract; never extrapolated",
        "groups": coverage,
    }
    universe = out.setdefault("plan_universe", {})
    universe["policy_restriction"] = out["execution_policy"]["kind"]
    return out


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--problem", required=True)
    parser.add_argument("--execution-enumeration", required=True)
    parser.add_argument("--output", required=True)
    args = parser.parse_args(argv)
    read = lambda path: json.loads(Path(path).read_text(), parse_float=str)
    problem = shared_policy_problem(read(args.problem), read(args.execution_enumeration))
    Path(args.output).write_text(json.dumps(problem, indent=2) + "\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
