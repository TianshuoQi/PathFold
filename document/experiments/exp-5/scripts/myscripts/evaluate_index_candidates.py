#!/usr/bin/env python3
"""Prepare an explicit offline cost model for index selection.

Enumeration frequencies describe demand, never latency savings. This module
does not execute queries, infer missing measurements, or materialize indexes.
"""

import argparse
from collections import Counter
import copy
from fractions import Fraction
import hashlib
import itertools
import json
from pathlib import Path

if not __package__:
    import sys
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from selection.coverage import model_metadata, summarize_coverage


EVIDENCE = {"measured", "estimated", "synthetic"}


def summarize_plan_universe(queries, plan_generation=None, query_generation=None,
                            candidate_generation=None):
    """Describe the supplied complete plans without asserting exhaustive rewriting.

    A generator's complete flag concerns its supported scope. It is not a proof
    that every legal Cypher rewrite, candidate, or physical execution plan was
    considered. Unknown coverage remains unknown for backwards-compatible input.
    """
    if plan_generation is not None and not isinstance(plan_generation, dict):
        raise ValueError("plan_generation must be an object")
    if query_generation is not None and not isinstance(query_generation, dict):
        raise ValueError("query plan_generation declarations must be an object")
    generation = copy.deepcopy(plan_generation)
    per_query = copy.deepcopy(query_generation or {})
    flags, complete_flags, supported, unsupported = [], [], set(), set()

    def inspect(value):
        if isinstance(value, dict):
            for key, child in value.items():
                if key == "truncated" and isinstance(child, bool):
                    flags.append(child)
                elif key == "complete" and isinstance(child, bool):
                    complete_flags.append(child)
                elif key in ("supported_scopes", "unsupported_scopes") and isinstance(child, list):
                    (supported if key == "supported_scopes" else unsupported).update(
                        scope for scope in child if isinstance(scope, str))
                inspect(child)
        elif isinstance(value, list):
            for child in value:
                inspect(child)

    inspect(generation)
    inspect(per_query)
    truncated = any(flags) if flags else None
    if truncated:
        completeness = "truncated"
    elif any(flag is False for flag in complete_flags):
        completeness = "partial"
    elif generation and generation.get("complete") is True:
        completeness = "declared_complete_within_supported_scopes"
    else:
        completeness = "not_declared"
    counts = []
    for query in queries:
        plans = query.get("plans", [])
        # Dependencies are deployment requirements, not evidence that the query
        # reads several views. Keep the two counts separate.
        multi = sum(len(set(plan.get("explicit_views", []))) > 1 for plan in plans)
        multiple_reads = sum(isinstance(plan.get("read_use_count"), int)
                             and not isinstance(plan.get("read_use_count"), bool)
                             and plan["read_use_count"] > 1 for plan in plans)
        counts.append({"query": query["id"], "listed_plans": len(plans),
                       "multi_view_plans": multi, "multiple_read_plans": multiple_reads,
                       "multi_required_candidate_plans": sum(len(set(plan.get("requires", []))) > 1
                                                              for plan in plans)})
    candidate_coverage = None
    if isinstance(candidate_generation, list):
        candidate_coverage = {
            "records": len(candidate_generation),
            "truncated_records": sum(row.get("truncated") is True for row in candidate_generation),
            "status_counts": dict(sorted(Counter(row.get("status", "unknown")
                                                  for row in candidate_generation).items())),
        }
    return {
        "scope": "supplied_costed_complete_query_plans",
        "completeness": completeness,
        "truncated": truncated,
        "supported_scopes": sorted(supported),
        "unsupported_scopes": sorted(unsupported),
        "listed_plan_count": sum(row["listed_plans"] for row in counts),
        "multi_view_plan_count": sum(row["multi_view_plans"] for row in counts),
        "multiple_read_plan_count": sum(row["multiple_read_plans"] for row in counts),
        "multi_required_candidate_plan_count": sum(row["multi_required_candidate_plans"] for row in counts),
        "multi_view_count_basis": "Only explicit_views proves distinct views actually read; requires may include deployment prerequisites. read_use_count separately counts read sites, including repeated reads of one view.",
        "per_query_plan_counts": counts,
        "generation_coverage": generation,
        "query_generation_coverage": per_query,
        "candidate_generation_coverage": candidate_coverage,
        "global_rewrite_coverage_proven": False,
        "coverage_note": "Coverage declarations describe the generator's supported scopes; neither an untruncated pass nor complete supplied plans prove exhaustive legal rewriting.",
    }


def number(value, name, positive=False):
    if isinstance(value, bool) or value is None:
        raise ValueError(f"{name} must be an explicit finite number")
    try:
        result = Fraction(str(value))
    except (ValueError, ZeroDivisionError) as exc:
        raise ValueError(f"{name} must be an explicit finite rational number") from exc
    if result < 0 or (positive and not result):
        raise ValueError(f"{name} must be {'positive' if positive else 'nonnegative'}")
    return result


def candidate_id(candidate):
    return candidate.get("id") or "I-" + hashlib.sha256(
        candidate["definition_key"].encode("utf-8")).hexdigest()[:16]


def inventory(enumeration):
    queries = {q["id"]: q for q in enumeration["input"]["queries"]}
    if len(queries) != len(enumeration["input"]["queries"]):
        raise ValueError("Duplicate enumeration query ID")
    workload = {key: q for key, q in queries.items()
                if q.get("role", "workload") != "computation_source"}
    counts = {key: sum(number(e["count"], "execution count", True)
                       for e in q["executions"]) for key, q in workload.items()}
    if any(count.denominator != 1 for count in counts.values()):
        raise ValueError("Execution counts must be integers")
    candidates = {candidate_id(c): c for c in enumeration["candidates"]}
    if len(candidates) != len(enumeration["candidates"]):
        raise ValueError("Duplicate candidate ID")
    definitions = {c["definition_key"]: candidate_id(c) for c in enumeration["candidates"]}
    related = {key: set() for key in candidates}
    prerequisites = {key: set() for key in candidates}
    cache = {}
    for use in enumeration.get("uses", []):
        source = use["source"]
        if source not in cache:
            matches = [key for key in queries if source == key or source.startswith(key + "/")]
            if len(matches) != 1:
                raise ValueError(f"Ambiguous or missing workload source: {source}")
            cache[source] = matches[0]
        owner = queries[cache[source]]
        parents = set(owner.get("workload_query_ids", [])) if owner.get("role") == "computation_source" else {owner["id"]}
        if not parents.issubset(workload):
            raise ValueError(f"Invalid source workload association: {source}")
        required = use.get("requires_computation_sources",
                           owner.get("computation_source_query_ids", owner.get("depends_on", [])))
        if not set(required).issubset(queries):
            raise ValueError(f"Unknown computation source prerequisite: {source}")
        if any(queries[key].get("role") != "computation_source" for key in required):
            raise ValueError(f"Prerequisite is not a declared computation source: {source}")
        for definition in set(use["definitions"]):
            if definition not in definitions:
                raise ValueError("Usage references an unknown candidate definition")
            key = definitions[definition]
            related[key].update(parents)
            prerequisites[key].update(required)
    return queries, workload, counts, candidates, related, prerequisites


def cost_profile_template(enumeration, objective_policy="steady_state"):
    """Return an intentionally incomplete profile; no fictional measurements."""
    if objective_policy not in ("query_only", "steady_state", "life_cycle"):
        raise ValueError("Unknown objective_policy")
    query_only = objective_policy == "query_only"
    queries, workload, counts, candidates, related, prerequisites = inventory(enumeration)

    def missing(unit):
        return {"value": None, "unit": unit, "evidence": None,
                "context_id": None, "provenance": None}

    arrival = enumeration["input"].get("history_metadata", {}).get("arrival_summary", {})
    observed_window = (arrival["window_count"] * arrival["window_seconds"]
                       if "window_count" in arrival and "window_seconds" in arrival else None)
    return {
        "format_version": 1,
        "mode": "plans",
        "cost_unit": "seconds",
        "context": {"id": None, "dataset": None, "parameter_distribution": None,
                    "resources": None, "cost_model": None},
        "weight_policy": "observed_rate" if query_only else "history_replay",
        "history_window_seconds": observed_window,
        "horizon_seconds": 1 if query_only else observed_window,
        "objective_policy": objective_policy,
        "budget_bytes": None,
        "assumptions": {"storage_additive": None, "independent_additive": False,
                        **({} if query_only else {"update_workload_complete": None})},
        "updates": [],
        "conflicts": [],
        "conflict_policy": "not_assessed",
        "plan_generation": {"complete": None, "truncated": None,
                            "supported_scopes": [], "unsupported_scopes": []},
        "query_costs": {key: {"baseline": missing("seconds"), "alternatives": []}
                        for key in sorted(workload)},
        "candidate_costs": {key: {"storage": missing("bytes"),
                                  **({} if query_only else {"build": missing("seconds"), "maintenance_per_update": {}}),
                                  "requires": [],
                                  "no_read_benefit": False}
                            for key in sorted(candidates)},
        "computation_sources": {key: {"state": None, "requires": [], "evidence": None,
                                       "context_id": None, "provenance": None}
                                for key in sorted({x for values in prerequisites.values() for x in values})},
        "template_notes": {
            "not_measurements": "Null values require explicit cost data; no speedup is inferred from history frequency.",
            "frequency": "history_replay requires horizon == history_window; observed_rate projects count * horizon / window.",
            "query_only": "query_only evaluates count / history_window per second; horizon=1 is unit normalization, and build, maintenance and service lifetime are excluded by policy.",
            "query_costs": "Each alternative is one complete query plan, with physical candidate IDs in requires and a cost quantity.",
            "plan_generation": "Record generator completeness, truncation, supported scopes and per-query coverage; missing coverage does not imply exhaustive rewriting.",
            "no_read_benefit": "Set true only to explicitly model a prerequisite candidate with no standalone priced read benefit.",
            "storage": "Include incremental records, access structures, maintenance state and metadata; bytes are exact positive integers.",
            "updates": "Declare incremental maintenance per update class, including explicit zero where applicable; empty updates means an explicitly read-only service horizon.",
            "source_dependencies": "Declare prerequisite computations as preexisting in this context or supplied by named candidate dependencies.",
        },
        "history_inventory": {"business_queries": len(workload), "computation_sources": len(queries) - len(workload),
                              "executions": str(sum(counts.values())), "physical_candidates": len(candidates)},
    }


def joint_score(problem, selected):
    """Evaluate complete alternatives once per query and physical costs once."""
    selected = set(selected)
    candidates = {c["id"]: c for c in problem["candidates"]}
    if not selected.issubset(candidates):
        raise ValueError("Unknown selected candidate")
    for key in selected:
        if not set(candidates[key].get("requires", [])).issubset(selected):
            raise ValueError(f"Missing selected prerequisite for {key}")
    if any(set(pair).issubset(selected) for pair in problem.get("conflicts", [])):
        raise ValueError("Selected candidates conflict")
    space = sum(int(candidates[key]["size_bytes"]) for key in selected)
    if space > int(problem["budget_bytes"]):
        raise ValueError("Selected candidates exceed storage budget")
    baseline = optimized = Fraction(0)
    details = []
    for query in problem["queries"]:
        frequency = number(query["frequency"], "frequency")
        original = number(query["baseline_cost"], "baseline cost")
        best, chosen = original, None
        for plan in query["plans"]:
            cost = number(plan["cost"], "plan cost")
            if set(plan["requires"]).issubset(selected) and cost < best:
                best, chosen = cost, plan["id"]
        baseline += frequency * original
        optimized += frequency * best
        details.append({"query_id": query["id"], "frequency": str(frequency),
                        "plan": chosen or "baseline", "cost_per_execution": str(best),
                        "total_cost": str(frequency * best)})
    maintenance = sum((number(candidates[key].get("maintenance_cost", 0), "maintenance")
                       for key in selected), Fraction(0))
    build = sum((number(candidates[key].get("build_cost", 0), "build")
                 for key in selected), Fraction(0))
    return {"selected": sorted(selected), "storage_bytes": space,
            "baseline_query_cost": str(baseline), "selected_query_cost": str(optimized),
            "read_savings": str(baseline - optimized), "maintenance_cost": str(maintenance),
            "charged_build_cost": str(build), "net_gain": str(baseline - optimized - maintenance - build),
            "queries": details}


def additivity_audit(problem, singleton_gains, max_checks=1024):
    """Find feasible counterexamples; sampled agreement is never a proof."""
    candidates = {c["id"]: c for c in problem["candidates"]}
    keys = sorted(candidates)
    exhaustive = len(keys) <= 10
    if exhaustive:
        sets = (combo for size in range(len(keys) + 1) for combo in itertools.combinations(keys, size))
    else:
        bundles = [tuple(plan["requires"]) for q in problem["queries"] for plan in q["plans"]]
        sets = itertools.chain(bundles, itertools.combinations(keys, 2))
    checked = attempted = 0
    seen = set()
    for combination in sets:
        selected = frozenset(combination)
        if selected in seen:
            continue
        seen.add(selected)
        attempted += 1
        if attempted > max_checks:
            exhaustive = False
            break
        try:
            actual = number(joint_score(problem, selected)["read_savings"], "read savings")
        except ValueError:
            continue
        # Read savings are nonnegative; additive candidate penalties cancel.
        expected = sum((singleton_gains[key] for key in selected), Fraction(0))
        checked += 1
        if actual != expected:
            return {"status": "refuted", "checked_configurations": checked,
                    "counterexample": {"selected": sorted(selected),
                                       "joint_read_savings": str(actual),
                                       "sum_singleton_read_savings": str(expected)}}
    return {"status": "verified_for_listed_finite_model" if exhaustive else "not_refuted_by_limited_checks",
            "checked_configurations": checked,
            "scope": "Listed full-query cost alternatives and feasibility constraints only; no empirical speedup guarantee."}


def evaluate_cost_profile(enumeration, profile, selected=None):
    queries, workload, counts, candidates, related, prerequisites = inventory(enumeration)
    gaps = []
    evidence = Counter()
    context = profile.get("context", {})
    context_id = context.get("id")
    unit = profile.get("cost_unit")

    def need(path, reason):
        gaps.append({"field": path, "reason": reason})

    if 'cost_coverage' in profile and profile['cost_coverage'].get('complete') is not True:
        need('cost_coverage', 'Every supplied baseline and complete plan must have a known cost')

    for field in ("id", "dataset", "parameter_distribution", "resources", "cost_model"):
        if not context.get(field):
            need("context." + field, "Explicit comparable data, parameter and resource context is required")
    if not isinstance(unit, str) or not unit:
        need("cost_unit", "Declare seconds or one named, consistent optimizer cost unit")

    def provenance(entry, path):
        valid = True
        for key in ("evidence", "context_id", "provenance"):
            if not entry.get(key):
                need(path + "." + key, "Explicit cost provenance is required")
                valid = False
        if entry.get("evidence") and entry["evidence"] not in EVIDENCE:
            raise ValueError(f"Invalid evidence kind at {path}")
        if entry.get("context_id") and entry["context_id"] != context_id:
            raise ValueError(f"Incomparable cost context at {path}")
        if valid:
            evidence[entry["evidence"]] += 1
        return valid

    def quantity(entry, path, expected_unit, positive=False, integer=False):
        if not isinstance(entry, dict):
            need(path, "Explicit cost quantity with value, unit and provenance is required")
            return None
        valid = provenance(entry, path)
        if entry.get("unit") is None:
            need(path + ".unit", "Explicit unit is required")
            valid = False
        elif expected_unit is not None and entry["unit"] != expected_unit:
            raise ValueError(f"Incompatible units at {path}: {entry['unit']} != {expected_unit}")
        if entry.get("value") is None:
            need(path + ".value", "Cost is unknown; frequency is not a cost estimate")
            return None
        value = number(entry["value"], path, positive)
        if integer and value.denominator != 1:
            raise ValueError(f"Storage bytes must be exact integers at {path}")
        return value if valid else None

    objective = profile.get("objective_policy")
    if objective not in ("query_only", "steady_state", "life_cycle"):
        need("objective_policy", "Choose query_only (per-second read savings), steady_state (wiki section 7), or life_cycle (charges build cost)")
    query_only = objective == "query_only"
    durations = {}
    for key in ("history_window_seconds", "horizon_seconds"):
        if query_only and key == "horizon_seconds":
            if profile.get(key) is not None and number(profile[key], key, True) != 1:
                raise ValueError("query_only uses horizon_seconds=1 solely for per-second unit normalization")
            durations[key] = Fraction(1)
        elif profile.get(key) is None:
            need(key, "Declare the time interval; untimed history does not imply a duration")
        else:
            durations[key] = number(profile[key], key, True)
    policy = profile.get("weight_policy", "observed_rate" if query_only else None)
    if query_only and policy != "observed_rate":
        raise ValueError("query_only requires observed_rate so frequency is count / history_window_seconds")
    if policy not in ("history_replay", "observed_rate"):
        need("weight_policy", "Choose history_replay or observed_rate")
    if len(durations) == 2 and policy == "history_replay" and durations["history_window_seconds"] != durations["horizon_seconds"]:
        raise ValueError("history_replay requires horizon_seconds == history_window_seconds")
    arrival = enumeration["input"].get("history_metadata", {}).get("arrival_summary", {})
    if "window_count" in arrival and "window_seconds" in arrival and "history_window_seconds" in durations:
        observed_window = number(arrival["window_count"], "window_count", True) * number(arrival["window_seconds"], "window_seconds", True)
        if observed_window != durations["history_window_seconds"]:
            raise ValueError("history_window_seconds disagrees with the enumeration's complete arrival windows")
    scale = (durations["horizon_seconds"] / durations["history_window_seconds"]
             if policy == "observed_rate" and len(durations) == 2 else Fraction(1))
    assumptions = profile.get("assumptions", {})
    for field in (("storage_additive",) if query_only else ("storage_additive", "update_workload_complete")):
        if assumptions.get(field) is not True:
            need("assumptions." + field, "The selector requires this explicit model contract")
    budget = profile.get("budget_bytes")
    if budget is None:
        need("budget_bytes", "Explicit storage budget is required")
    else:
        budget = number(budget, "budget_bytes")
        if budget.denominator != 1:
            raise ValueError("budget_bytes must be an integer")
    if profile.get("conflict_policy") in (None, "", "not_assessed"):
        need("conflict_policy", "Declare the assessed conflict model; names alone do not prove overlap")
    if "conflicts" not in profile:
        need("conflicts", "Provide explicit conflict pairs, including an explicit empty list when appropriate")
    conflicts = []
    for pair in profile.get("conflicts", []):
        if len(pair) != 2 or pair[0] == pair[1] or not set(pair).issubset(candidates):
            raise ValueError(f"Invalid physical candidate conflict: {pair}")
        conflicts.append(sorted(pair))
    updates = {}
    if "updates" not in profile and not query_only:
        need("updates", "Declare update classes and rates, or an explicitly read-only empty workload")
    for update in ([] if query_only else profile.get("updates", [])):
        key = update["id"]
        if key in updates:
            raise ValueError(f"Duplicate update class: {key}")
        updates[key] = quantity(update.get("rate"), f"updates.{key}.rate", "events/second")

    query_costs = profile.get("query_costs", {})
    candidate_costs = profile.get("candidate_costs", {})
    if set(query_costs) - workload.keys():
        raise ValueError("query_costs must refer to business query variants, not computation sources")
    if set(candidate_costs) - candidates.keys():
        raise ValueError("candidate_costs contains stale or unknown physical candidate IDs")
    problem_queries = []
    priced_candidates = set()
    plan_count = 0
    for key in sorted(workload):
        entry = query_costs.get(key, {})
        baseline = quantity(entry.get("baseline"), f"query_costs.{key}.baseline", unit)
        if "alternatives" not in entry:
            need(f"query_costs.{key}.alternatives", "List full-query alternatives explicitly; do not sum use-site deltas")
        plans = []
        plan_ids = set()
        for index, alternative in enumerate(entry.get("alternatives", [])):
            path = f"query_costs.{key}.alternatives.{index}"
            name = alternative.get("id", f"{key}-plan-{index}")
            if name in plan_ids:
                raise ValueError(f"Duplicate alternative plan ID: {key}/{name}")
            plan_ids.add(name)
            required = set(alternative.get("requires", []))
            if not required or not required.issubset(candidates):
                raise ValueError(f"Full-query alternative needs valid physical candidates: {path}")
            if any(key not in related[candidate] for candidate in required):
                raise ValueError(f"Alternative candidate has no declared workload association: {path}")
            cost = quantity(alternative.get("cost"), path + ".cost", unit)
            if cost is not None:
                plan = {"id": name, "requires": sorted(required), "cost": str(cost)}
                if "explicit_views" in alternative:
                    explicit = alternative["explicit_views"]
                    if not isinstance(explicit, list) or not set(explicit).issubset(required):
                        raise ValueError(f"explicit_views must list physical views in requires: {path}")
                    plan["explicit_views"] = sorted(set(explicit))
                if "read_use_count" in alternative:
                    reads = alternative["read_use_count"]
                    if isinstance(reads, bool) or not isinstance(reads, int) or reads < 0:
                        raise ValueError(f"read_use_count must be a nonnegative integer: {path}")
                    if reads < len(plan.get("explicit_views", [])):
                        raise ValueError(f"read_use_count cannot be smaller than explicit_views: {path}")
                    plan["read_use_count"] = reads
                for proof_field in ("use_ids", "usage_ids", "query_use_candidate_ids", "dependency_ids",
                                    "component_query_ids", "composition", "semantic_check", "cost_scope"):
                    if proof_field in alternative:
                        plan[proof_field] = copy.deepcopy(alternative[proof_field])
                plans.append(plan)
                priced_candidates.update(required)
        plan_count += len(plans)
        if baseline is not None:
            problem_queries.append({"id": key, "frequency": str(counts[key] * scale),
                                    "baseline_cost": str(baseline), "plans": plans})

    source_declarations = profile.get("computation_sources", {})
    if any(key not in queries or queries[key].get("role") != "computation_source"
           for key in source_declarations):
        raise ValueError("computation_sources declarations must reference source-role query IDs")
    problem_candidates, detailed_costs = [], []
    for key in sorted(candidates):
        entry = candidate_costs.get(key, {})
        path = "candidate_costs." + key
        size = quantity(entry.get("storage"), path + ".storage", "bytes", True, True)
        # Zero is the objective's charge, never a claim that construction is free.
        build = Fraction(0) if query_only else quantity(entry.get("build"), path + ".build", unit)
        if key not in priced_candidates and entry.get("no_read_benefit") is not True:
            need(path + ".read_cost_alternative", "No complete query alternative cost is supplied; explicitly declare no_read_benefit only for a deliberate zero-read-benefit model")
        maintenance = Fraction(0)
        maintenance_complete = True
        costs = {} if query_only else entry.get("maintenance_per_update", {})
        if set(costs) - updates.keys():
            raise ValueError(f"Unknown update class in {path}")
        for update, rate in updates.items():
            cost = quantity(costs.get(update), path + ".maintenance_per_update." + update, unit)
            if cost is None or rate is None or "horizon_seconds" not in durations:
                maintenance_complete = False
            else:
                maintenance += cost * rate * durations["horizon_seconds"]
        required = set(entry.get("requires", []))
        if not required.issubset(candidates) or key in required:
            raise ValueError(f"Invalid candidate dependencies: {key}")
        for source in sorted(prerequisites[key]):
            declaration = source_declarations.get(source)
            if not isinstance(declaration, dict):
                need("computation_sources." + source, "Candidate requires an explicit preexisting or candidate-supplied source")
                continue
            provenance(declaration, "computation_sources." + source)
            if declaration.get("state") == "candidates":
                dependencies = set(declaration.get("requires", []))
                if not dependencies or not dependencies.issubset(candidates) or key in dependencies:
                    raise ValueError(f"Invalid source materialization dependencies: {source}")
                required.update(dependencies)
            elif declaration.get("state") != "preexisting":
                need("computation_sources." + source + ".state", "Choose preexisting or candidates; source binding is not materialization")
        if size is not None and build is not None and maintenance_complete:
            problem_candidates.append({"id": key, "size_bytes": int(size),
                                       "maintenance_cost": str(maintenance),
                                       "build_cost": str(build if objective == "life_cycle" else 0),
                                       "requires": sorted(required)})
            detailed_costs.append({"id": key, "storage_bytes": int(size),
                                   "one_time_build_cost": None if query_only else str(build),
                                   "build_cost_status": "excluded_by_policy" if query_only else "supplied",
                                   "maintenance_cost_status": "excluded_by_policy" if query_only else "supplied",
                                   "maintenance_cost_over_horizon": str(maintenance),
                                   "build_cost_charged": objective == "life_cycle",
                                   "observed_associated_executions": str(sum(counts[q] for q in related[key])),
                                   "source_dependencies": sorted(prerequisites[key])})

    gaps = [dict(field=field, reason=reason) for field, reason in
            dict.fromkeys((entry["field"], entry["reason"]) for entry in gaps)]
    report = {"status": "needs_cost_data" if gaps else "ready", "missing_cost_data": gaps,
              "context": context, "cost_unit": unit, "weight_policy": policy,
              "history_window_seconds": str(durations.get("history_window_seconds", "unknown")),
              "horizon_seconds": str(durations.get("horizon_seconds", "unknown")),
              "objective_policy": objective, "evidence_counts": dict(sorted(evidence.items())),
              "objective_unit": f"{unit}/second" if query_only else unit,
              "frequency_unit": "queries/second" if query_only else "queries/horizon",
              "horizon_role": "unit_normalization_only" if query_only else "service_interval",
              "excluded_cost_components": ["build", "maintenance", "service_lifetime"] if query_only else (["build"] if objective == "steady_state" else []),
              "ignored_update_classes": len(profile.get("updates", [])) if query_only else 0,
              "business_queries": len(workload), "computation_sources": len(queries) - len(workload),
              "observed_executions": str(sum(counts.values())),
              "projected_executions": str(sum(counts.values()) * scale) if len(durations) == 2 else None,
              "physical_candidates": len(candidates), "priced_full_query_alternatives": plan_count,
              "candidate_cost_breakdown": detailed_costs,
              "validation": {"costs_are_supplied_not_measured_here": True,
                             "complete_query_semantics": "Must be established separately; a cost estimate is not a rewrite proof.",
                             "speedup_claim": "No actual database speedup is established by this offline evaluation.",
                             "independence": "Sharing endpoints or disjoint patterns does not prove additive benefits."}}
    generation = profile.get("plan_generation")
    query_generation = {key: entry["plan_generation"] for key, entry in query_costs.items()
                        if "plan_generation" in entry}
    universe = summarize_plan_universe(problem_queries, generation, query_generation,
                                      enumeration.get("coverage"))
    # The candidate search can be truncated even when every local plan was
    # priced. Preserve its actual records instead of only aggregate counts.
    candidate_generation = summarize_coverage(enumeration)['candidate_generation']
    universe['candidate_generation_coverage'] = copy.deepcopy(candidate_generation)
    if candidate_generation.get('truncated') is True:
        universe.update(completeness='truncated', truncated=True)
    elif candidate_generation.get('complete') is False:
        universe['completeness'] = 'partial'
    elif candidate_generation.get('complete') is None:
        if universe['completeness'] == 'declared_complete_within_supported_scopes':
            universe['completeness'] = 'not_declared'
    report["plan_universe"] = universe
    report["plan_generation"] = copy.deepcopy(generation)
    report.update(model_metadata(profile))
    report['candidate_generation'] = candidate_generation
    report["validation"]["plan_optimality_scope"] = "Only supplied costed complete-query alternatives; a restricted-plan upper bound is not an upper bound over all legal rewrites."
    if gaps:
        return report
    problem = {"mode": "plans", "budget_bytes": int(budget), "candidates": problem_candidates,
               "queries": problem_queries, "conflicts": sorted({tuple(pair) for pair in conflicts}),
               "plan_universe": copy.deepcopy(universe),
               "plan_generation": copy.deepcopy(generation)}
    problem.update(model_metadata(profile))
    problem['candidate_generation'] = candidate_generation
    # Validate dependency cycles even before selection.
    by_id = {entry["id"]: entry for entry in problem_candidates}
    active, visited = set(), set()
    def visit(key):
        if key in active:
            raise ValueError("Candidate materialization dependency cycle")
        if key in visited:
            return
        active.add(key)
        for dependency in by_id[key]["requires"]:
            visit(dependency)
        active.remove(key)
        visited.add(key)
    for key in by_id:
        visit(key)
    singleton_read = {}
    for key in by_id:
        saving = Fraction(0)
        for query in problem_queries:
            baseline = number(query["baseline_cost"], "baseline")
            best = min([baseline] + [number(plan["cost"], "plan") for plan in query["plans"]
                                     if set(plan["requires"]).issubset({key})])
            saving += number(query["frequency"], "frequency") * (baseline - best)
        singleton_read[key] = saving
    scores = []
    for candidate in problem_candidates:
        key = candidate["id"]
        gain = singleton_read[key] - number(candidate["maintenance_cost"], "maintenance") - number(candidate["build_cost"], "build")
        scores.append({"id": key, "singleton_read_savings": str(singleton_read[key]),
                       "fixed_net_gain": str(gain),
                       "standalone_deployable": not candidate["requires"]})
    report["singleton_scores"] = scores
    report["additivity_audit"] = additivity_audit(problem, singleton_read)
    mode = profile.get("mode", "plans")
    if mode not in ("plans", "independent"):
        raise ValueError("mode must be plans or independent")
    if mode == "independent":
        if any(candidate["requires"] for candidate in problem_candidates):
            report["status"] = "model_assumption_required"
            report["missing_cost_data"].append({"field": "candidate_costs.*.requires",
                                               "reason": "Independent wiki weights require standalone candidates; deployment prerequisites must use the plans model"})
            report["plans_problem"] = problem
            return report
        if assumptions.get("independent_additive") is not True:
            report["status"] = "model_assumption_required"
            report["missing_cost_data"].append({"field": "assumptions.independent_additive",
                                               "reason": "Wiki section 7 requires explicit independent additive net benefits"})
            return report
        if report["additivity_audit"]["status"] == "refuted":
            report["status"] = "model_assumption_refuted"
            report["plans_problem"] = problem
            return report
        for candidate, score in zip(problem_candidates, scores):
            candidate["gain"] = score["fixed_net_gain"]
        problem["mode"] = "independent"
    report["selector_problem"] = problem
    report["problem"] = problem
    report["guarantee_scope"] = (
        "Any selector bound is conditional on these supplied costs, conflicts, storage and dependency contracts; it is not an empirical speedup certificate. "
        "The plan universe is restricted to supplied costed complete-query alternatives; omitted multi-view plans can improve the true rewrite optimum, and the restricted upper bound does not bound that larger problem. "
        + ("Query-only objective is expected read cost reduction per second; build, maintenance and service lifetime are excluded by explicit policy."
           if query_only else "Lifecycle objective charges additive one-time build costs and differs from the wiki's build-excluded steady-state objective."
           if objective == "life_cycle" else "Steady-state objective excludes build cost, as in wiki section 7; one-time build costs remain reported."))
    if selected is not None:
        report["selection_evaluation"] = joint_score(problem, selected)
    return report


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--enumeration", type=Path, required=True)
    parser.add_argument("--cost-profile", type=Path)
    parser.add_argument("--write-template", action="store_true")
    parser.add_argument("--objective-policy", choices=["query_only", "steady_state", "life_cycle"],
                        default="steady_state", help="Objective for --write-template; evaluation uses the cost profile's policy")
    parser.add_argument("--selected", type=Path, help="JSON list of candidate IDs, or a selection object with selected")
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    with args.enumeration.open(encoding="utf-8") as handle:
        enumeration = json.load(handle)
    if args.write_template:
        if args.cost_profile or args.selected:
            parser.error("--write-template does not consume costs or selections")
        result = cost_profile_template(enumeration, args.objective_policy)
    elif args.cost_profile:
        with args.cost_profile.open(encoding="utf-8") as handle:
            profile = json.load(handle)
        selected = None
        if args.selected:
            with args.selected.open(encoding="utf-8") as handle:
                selection = json.load(handle)
            selected = selection if isinstance(selection, list) else selection["selected"]
        result = evaluate_cost_profile(enumeration, profile, selected)
    else:
        parser.error("supply --cost-profile or --write-template")
    args.output.parent.mkdir(parents=True, exist_ok=True)
    with args.output.open("w", encoding="utf-8") as handle:
        json.dump(result, handle, ensure_ascii=False, indent=2, sort_keys=True)
        handle.write("\n")
    print(args.output)


if __name__ == "__main__":
    main()
