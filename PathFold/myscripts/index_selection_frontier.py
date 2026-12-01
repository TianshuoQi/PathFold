"""Provisional selection over explicit candidate and workload universes.

This module does not convert costs, invent missing baselines or filter objects
by whether they have been measured. Its caller supplies a normalized finite
complete-plan model, estimated or measured in one declared common unit. Every
candidate in the declared universe must remain in that model, with an explicit
size; unpriced alternatives remain separate unresolved metadata.

Bounds concern frozen input coefficients and declared model contracts. They
are never runtime guarantees or evidence of exhaustive legal rewrite coverage.
"""
import copy
from fractions import Fraction

if __package__:
    from .index_selection import optimize
else:
    from index_selection import optimize


_CEILING_CONTRACT = ("units_consistent", "costs_nonnegative", "workload_universe_complete")
_RATIO_CONTRACT = _CEILING_CONTRACT + (
    "candidate_universe_complete", "dependencies_complete", "conflicts_complete", "storage_additive",
)
_SCOPE = (
    "Declared candidate/workload universes, fixed normalized complete-plan costs and frequencies, "
    "and any nonnegative completion of unresolved alternatives; no guarantee for actual runtime, "
    "uncertain cardinalities/storage, or benchmark-wide universes not explicitly declared complete"
)


def _identifiers(values, name):
    if not isinstance(values, (list, tuple, set)):
        raise ValueError(name + " must explicitly list unique identifiers")
    if any(not isinstance(value, str) or not value for value in values):
        raise ValueError(name + " identifiers must be nonempty strings")
    if len(set(values)) != len(values):
        raise ValueError(name + " contains duplicate identifiers")
    return set(values)


def _metadata(values, name):
    """Preserve caller evidence while checking identifiers; never assign costs."""
    if not isinstance(values, (list, tuple)):
        raise ValueError(name + " must be a list of IDs or records containing id")
    rows, identifiers = copy.deepcopy(list(values)), []
    for row in rows:
        identifier = row if isinstance(row, str) else row.get("id") if isinstance(row, dict) else None
        if not isinstance(identifier, str) or not identifier:
            raise ValueError(name + " records require a nonempty id")
        identifiers.append(identifier)
    if len(set(identifiers)) != len(identifiers):
        raise ValueError(name + " contains duplicate identifiers")
    return rows, set(identifiers)


def _fraction(value, name):
    if isinstance(value, bool):
        raise ValueError(name + " must be an exact finite number")
    try:
        return Fraction(str(value))
    except (ValueError, TypeError, ZeroDivisionError) as error:
        raise ValueError(name + " must be an exact finite number") from error


def analyze_frontier(problem, *, candidate_universe, workload_universe, cost_unit,
                     unresolved_baseline_queries=(), unresolved_candidates=(), unresolved_plans=(),
                     contract=None, target_ratio="0.95", max_nodes=10000,
                     max_heuristic_evaluations=10000):
    """Return a known-model incumbent and a conservative full-universe frontier.

    ``problem`` uses index_selection's ``mode=plans`` schema. Candidate IDs must
    exactly equal ``candidate_universe``. Known query IDs and explicitly unknown
    baseline IDs must be disjoint and together equal ``workload_universe``.
    Unknown baselines must therefore remain outside the normalized known-query
    model, rather than appearing as zero-valued query rows. Candidate sizes are
    mandatory even when their benefits are unresolved; this helper cannot turn
    unknown storage into a valid normalized model.

    ``contract`` flags explicitly assert: units_consistent, costs_nonnegative,
    workload_universe_complete, candidate_universe_complete,
    dependencies_complete, conflicts_complete, storage_additive. Missing/None
    flags mean unknown. Complete workload baselines and the first three flags
    permit the universal gain ceiling sum(frequency * baseline_cost). A ratio
    additionally needs all flags because its incumbent must be feasible under
    the declared physical model. Unresolved alternatives do not invalidate that
    loose ceiling: none may save more than the complete baseline query cost.

    For estimated coefficients, every certificate is an estimate-model result.
    An unmeasured but estimated complete plan remains selectable. Unpriced
    plans receive no fabricated cost and are never offered to the optimizer.
    """
    if not isinstance(problem, dict) or problem.get("mode", "plans") != "plans":
        raise ValueError("A normalized complete-plan problem is required")
    candidate_ids = _identifiers(candidate_universe, "candidate_universe")
    workload_ids = _identifiers(workload_universe, "workload_universe")
    model = copy.deepcopy(problem)
    rows = model.get("candidates")
    queries = model.get("queries")
    if not isinstance(rows, list) or any(not isinstance(row, dict) for row in rows):
        raise ValueError("problem.candidates must be explicit normalized records")
    if not isinstance(queries, list) or any(not isinstance(row, dict) for row in queries):
        raise ValueError("problem.queries must explicitly list known complete-query costs")
    model_candidate_ids = _identifiers([row.get("id") for row in rows], "problem.candidates")
    if model_candidate_ids != candidate_ids:
        raise ValueError("Normalized candidate IDs must exactly match candidate_universe; missing=" +
                         repr(sorted(candidate_ids - model_candidate_ids)) + "; extra=" +
                         repr(sorted(model_candidate_ids - candidate_ids)))
    if any("size_bytes" not in row or row["size_bytes"] is None for row in rows):
        raise ValueError("Every declared candidate needs a normalized explicit size; unknown storage is not zero")
    if any("baseline_cost" not in row or row["baseline_cost"] is None or
           "frequency" not in row or row["frequency"] is None for row in queries):
        raise ValueError("Known query rows require explicit baseline_cost and frequency; missing values are not inferred")
    known_queries = _identifiers([row.get("id") for row in queries], "problem.queries")
    missing_baselines, missing_ids = _metadata(unresolved_baseline_queries, "unresolved_baseline_queries")
    candidate_metadata, unresolved_ids = _metadata(unresolved_candidates, "unresolved_candidates")
    if known_queries & missing_ids:
        raise ValueError("Unknown baseline queries must not also have known normalized baseline costs")
    if known_queries | missing_ids != workload_ids:
        raise ValueError("Known query IDs plus unresolved baseline IDs must exactly match workload_universe")
    if not unresolved_ids <= candidate_ids:
        raise ValueError("Unresolved candidates must belong to candidate_universe")
    if not isinstance(unresolved_plans, (list, tuple)):
        raise ValueError("unresolved_plans must be an explicit list of plan metadata")
    plan_metadata, unresolved_pairs = copy.deepcopy(list(unresolved_plans)), set()
    known_pairs = {(q["id"], p.get("id", "plan-" + str(i)))
                   for q in queries for i, p in enumerate(q.get("plans", []))}
    for plan in plan_metadata:
        if (not isinstance(plan, dict) or not isinstance(plan.get("id"), str) or not plan["id"] or
                plan.get("query_id") not in workload_ids):
            raise ValueError("Unresolved plans require id and query_id in workload_universe")
        pair = plan["query_id"], plan["id"]
        if pair in unresolved_pairs or pair in known_pairs:
            raise ValueError("Unresolved plan identity is duplicate or already has a known cost")
        unresolved_pairs.add(pair)
        if "requires" in plan and not _identifiers(plan["requires"], "unresolved plan requires") <= candidate_ids:
            raise ValueError("Unresolved plan requires an object outside candidate_universe")
    if contract is None:
        contract = {}
    if not isinstance(contract, dict):
        raise ValueError("contract must explicitly declare the model assumptions")
    declared = copy.deepcopy(contract)
    for flag in _RATIO_CONTRACT:
        if flag in declared and declared[flag] is not None and type(declared[flag]) is not bool:
            raise ValueError("Contract flags must be booleans or unknown: " + flag)
    if cost_unit is not None and (not isinstance(cost_unit, str) or not cost_unit.strip()):
        raise ValueError("cost_unit must be a named common unit, or None when unknown")
    if "cost_unit" in model and model["cost_unit"] != cost_unit:
        raise ValueError("Declared cost unit differs from normalized problem.cost_unit")
    target = _fraction(target_ratio, "target_ratio")
    if not 0 < target <= 1:
        raise ValueError("target_ratio must be in (0, 1]")

    # No candidate/plan pruning or measurement allowlist is introduced here.
    # optimize also validates every known size/cost/frequency/dependency.
    incumbent = optimize(model, max_nodes=max_nodes,
                         max_heuristic_evaluations=max_heuristic_evaluations)
    lower, known_upper = Fraction(incumbent["objective"]), Fraction(incumbent["upper_bound"])
    ceiling_missing = [flag for flag in _CEILING_CONTRACT if declared.get(flag) is not True]
    if cost_unit is None:
        ceiling_missing.append("named_common_cost_unit")
    if missing_ids:
        ceiling_missing.append("known_baselines_for_entire_workload_universe")
    ceiling = None
    if not ceiling_missing:
        ceiling = sum((_fraction(q["frequency"], "frequency") *
                       _fraction(q["baseline_cost"], "baseline_cost") for q in queries), Fraction())
        if ceiling < lower:
            raise AssertionError("Known incumbent exceeds nonnegative query-cost ceiling")
    ratio_missing = sorted(set(ceiling_missing + [flag for flag in _RATIO_CONTRACT
                                                 if declared.get(flag) is not True]))
    ratio = (lower / ceiling if ceiling else Fraction(1)) if ceiling is not None and not ratio_missing else None
    target_reached = ratio is not None and ratio >= target
    unresolved = {"baseline_queries": missing_baselines, "candidates": candidate_metadata, "plans": plan_metadata}
    return {
        "format": "declared_universe_selection_frontier_v1",
        "status": "provisional_incumbent_with_declared_scope",
        "incumbent": incumbent,
        "known_model_bound": {"lower_bound": str(lower), "upper_bound": str(known_upper),
            "ratio": incumbent["guarantee"]["certified_ratio"],
            "optimal_for_supplied_known_plans": incumbent["optimal_for_supplied_plans"],
            "scope": "Only normalized known complete-plan alternatives and their frozen supplied coefficients"},
        "global_upper_bound": str(ceiling) if ceiling is not None else None,
        "global_upper_bound_method": "total_weighted_baseline_nonnegative_cost_ceiling" if ceiling is not None else None,
        "global_ratio_lower_bound": str(ratio) if ratio is not None else None,
        "target_ratio": str(target),
        "target_reached_for_declared_completion_model": target_reached,
        "gap_status": ("target_certified_for_declared_completion_model" if target_reached else
                       "gap_not_closed" if ratio is not None else "certificate_unavailable"),
        "global_bound_scope": _SCOPE,
        "ceiling_unavailable_reasons": ceiling_missing,
        "ratio_unavailable_reasons": ratio_missing,
        "runtime_guarantee": None,
        "global_rewrite_optimality": "not_established",
        "cost_unit": cost_unit,
        "contract": declared,
        "candidate_universe": sorted(candidate_ids),
        "workload_universe": sorted(workload_ids),
        "coverage": {"declared_candidates": len(candidate_ids), "normalized_candidates": len(rows),
            "known_baseline_queries": len(known_queries), "unresolved_baseline_queries": len(missing_ids),
            "known_plan_count": len(known_pairs), "explicit_unresolved_plan_count": len(unresolved_pairs),
            "unresolved_candidate_count": len(unresolved_ids),
            "plan_enumeration_completeness": "not_proved_by_this_helper"},
        "unresolved": unresolved,
        "unknown_costs_filled_with_zero": False,
        "measurement_membership_used_for_selection": False,
        "uncertainty_policy": "Unresolved alternatives affect the universal opportunity ceiling, never the incumbent's priced plans",
    }
