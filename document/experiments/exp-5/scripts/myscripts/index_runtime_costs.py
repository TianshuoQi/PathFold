#!/usr/bin/env python3
"""Measured complete-query runtimes -> explicitly scoped query-only costs.

There is deliberately no row-work-to-seconds conversion. A measured alternative
is one complete business query (including its declared online source pipeline),
and its result must match the measured baseline before it becomes selectable.
Input hashes describe the collector's typed result comparison; this module does
not execute queries or prove that a collector hashed the correct rows.
"""

from __future__ import annotations

import argparse
import copy
from fractions import Fraction
import hashlib
import json
from pathlib import Path
import re
import statistics

if __package__:
    from .evaluate_index_candidates import candidate_id, cost_profile_template, evaluate_cost_profile, inventory
    from .estimate_joint_index_plans import query_source_closure
else:
    from evaluate_index_candidates import candidate_id, cost_profile_template, evaluate_cost_profile, inventory
    from estimate_joint_index_plans import query_source_closure


MODEL = "measured_complete_query_median_v1"
_HASH = re.compile(r"[0-9a-f]{64}")


def query_sha256(cypher):
    """Hash exact prepared text; collectors also record actual executed text."""
    return hashlib.sha256(cypher.encode("utf-8")).hexdigest()


def _digest(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(",", ":"),
                                     allow_nan=False).encode()).hexdigest()


def _number(value, name, *, positive=False):
    if isinstance(value, bool) or value is None:
        raise ValueError(name + " must be an explicit finite number")
    try:
        result = Fraction(str(value))
    except (ValueError, ZeroDivisionError) as error:
        raise ValueError(name + " must be an explicit finite number") from error
    if result < 0 or positive and result == 0:
        raise ValueError(name + " must be " + ("positive" if positive else "nonnegative"))
    return result


def _integer(value, name, *, positive=False):
    if isinstance(value, bool) or not isinstance(value, int) or value < (1 if positive else 0):
        raise ValueError(name + " must be a " + ("positive" if positive else "nonnegative") + " integer")
    return value


def _hash(value, name):
    if not isinstance(value, str) or _HASH.fullmatch(value) is None:
        raise ValueError(name + " must be a lowercase SHA-256 digest")
    return value


def _names(value, name):
    if not isinstance(value, list) or any(not isinstance(x, str) or not x for x in value):
        raise ValueError(name + " must be an explicit list of identifiers")
    if len(set(value)) != len(value):
        raise ValueError(name + " contains duplicate identifiers")
    return set(value)


def measurement_protocol(context):
    """Read an explicit exact-count protocol; absent means legacy minima."""
    if "measurement_protocol" not in context:
        return None
    protocol = context["measurement_protocol"]
    if not isinstance(protocol, dict):
        raise ValueError("context.measurement_protocol must be an object")
    return {
        "timed_runs": _integer(protocol.get("timed_runs"), "measurement_protocol.timed_runs", positive=True),
        "warmup_runs": _integer(protocol.get("warmup_runs"), "measurement_protocol.warmup_runs"),
    }


def summarize_samples(record, context, *, min_samples=3, min_warmup=1):
    """Validate one complete measured run group and return exact median seconds.

    Every supplied sample, including warmup, must succeed and return the same
    typed schema/result signature. Failed/timeout samples cannot be dropped here
    to select only favorable survivors. Runtime variation is descriptive, not a
    statistical confidence bound or a worst-case execution-time guarantee.
    """
    _integer(min_samples, "min_samples", positive=True)
    _integer(min_warmup, "min_warmup")
    protocol = measurement_protocol(context)
    if not isinstance(record, dict):
        raise ValueError("Measurement record must be an object")
    if record.get("context_id") != context["id"]:
        raise ValueError("Measurement context differs from the baseline experiment")
    if record.get("engine_fingerprint") != context["fingerprints"]["engine"]:
        raise ValueError("Measurement engine fingerprint differs from the experiment")
    if record.get("physical_access_context") != context["physical_access_context"]:
        raise ValueError("Measurement physical access context differs from the experiment")
    _hash(record.get("query_sha256"), "query_sha256")
    samples = record.get("samples")
    if not isinstance(samples, list) or not samples:
        raise ValueError("Measurement samples are required; unknown costs are not zero")
    signatures, timed, warmups = set(), [], 0
    for sample in samples:
        if not isinstance(sample, dict) or sample.get("ok") is not True:
            raise ValueError("Every supplied sample must succeed; failed/timeout samples invalidate the record")
        phase = sample.get("phase")
        if phase not in ("warmup", "timed"):
            raise ValueError("Sample phase must explicitly be warmup or timed")
        elapsed = _number(sample.get("elapsed_ms"), "elapsed_ms", positive=True)
        rows = _integer(sample.get("row_count"), "row_count")
        signatures.add((rows, _hash(sample.get("result_sha256"), "result_sha256"),
                        _hash(sample.get("schema_sha256"), "schema_sha256")))
        if phase == "warmup":
            warmups += 1
        else:
            timed.append(elapsed)
    if len(signatures) != 1:
        raise ValueError("Result rows/schema vary across measurements")
    if protocol is not None and (len(timed) != protocol["timed_runs"] or warmups != protocol["warmup_runs"]):
        raise ValueError("Sample counts differ from the explicit measurement protocol")
    if protocol is None and (len(timed) < min_samples or warmups < min_warmup):
        raise ValueError("Insufficient timed samples or warmup executions")
    median = statistics.median(timed)
    mad = statistics.median(abs(value - median) for value in timed)
    rows, result_hash, schema_hash = next(iter(signatures))
    return {"seconds": str(median / 1000), "median_ms": str(median),
            "min_ms": str(min(timed)), "max_ms": str(max(timed)), "mad_ms": str(mad),
            "sample_count": len(timed), "warmup_count": warmups,
            "row_count": rows, "result_sha256": result_hash, "schema_sha256": schema_hash,
            "samples_sha256": _digest(samples), "query_sha256": record["query_sha256"],
            "runtime_guarantee": "none; finite observed samples and median only"}


def _context(measurements):
    context = copy.deepcopy(measurements.get("context"))
    if not isinstance(context, dict):
        raise ValueError("An explicit measurement context is required")
    for field in ("id", "dataset", "parameter_distribution", "resources", "physical_access_context"):
        if not isinstance(context.get(field), str) or not context[field]:
            raise ValueError("context." + field + " is required")
    fingerprints = context.get("fingerprints", {})
    if not isinstance(fingerprints, dict):
        raise ValueError("context.fingerprints must be an object")
    for field in ("dataset", "engine", "parameters", "resources"):
        if not isinstance(fingerprints.get(field), str) or not fingerprints[field]:
            raise ValueError("context.fingerprints." + field + " is required")
    if context.get("semantic_validation") != "passed":
        raise ValueError("Execution semantic validation must pass before runtime costs are admitted")
    context["cost_model"] = MODEL
    measurement_protocol(context)
    return context


def _pipeline(record, queries, qid, is_baseline, source_declarations):
    sources = set(query_source_closure(queries, qid))
    if not sources:
        if record.get("cost_scope") not in ("whole_query", "whole_query_pipeline"):
            raise ValueError("Only complete query runtimes are accepted")
        return
    pipeline = record.get("pipeline")
    if record.get("cost_scope") != "whole_query_pipeline" or not isinstance(pipeline, dict) or pipeline.get("complete") is not True:
        raise ValueError("A query with source dependencies needs a complete timed pipeline declaration")
    required = _names(pipeline.get("required_sources"), "pipeline.required_sources")
    timed = _names(pipeline.get("timed_sources"), "pipeline.timed_sources")
    preexisting = _names(pipeline.get("preexisting_sources"), "pipeline.preexisting_sources")
    materialized = _names(pipeline.get("materialized_sources"), "pipeline.materialized_sources")
    if required != sources or timed | preexisting | materialized != sources:
        raise ValueError("Pipeline omits or adds source computations")
    if timed & preexisting or timed & materialized or preexisting & materialized:
        raise ValueError("Pipeline source categories must be disjoint")
    if is_baseline and materialized:
        raise ValueError("Baseline cannot silently use selected materialized sources")
    for source in preexisting:
        if source_declarations.get(source, {}).get("state") != "preexisting":
            raise ValueError("Untimed source lacks a preexisting declaration: " + source)
    for source in materialized:
        declaration = source_declarations.get(source, {})
        providers = set(declaration.get("requires", []))
        if declaration.get("state") != "candidates" or not providers or not providers <= set(record.get("requires", [])):
            raise ValueError("Materialized source lacks required physical providers: " + source)


def _parameter_identity(record, query):
    """Execution hashes alone do not identify unused or structural parameters."""
    if query.get("shared_query_id") is not None:
        if record.get("shared_query_id") != query["shared_query_id"]:
            raise ValueError("Measurement shared-query identity differs from execution instance")
        if record.get("parameter_sha256") != query.get("parameter_sha256"):
            raise ValueError("Measurement parameter identity differs from execution instance")


def parameter_coverage(workload, counts, accepted):
    """Observed coverage by template without projecting sampled savings."""
    result = {}
    for qid, query in workload.items():
        template = query.get("template_id") or next(iter(query.get("templates", [qid])))
        row = result.setdefault(template, {"instances": 0, "measured_instances": 0,
                                          "arrivals": 0, "measured_arrivals": 0,
                                          "instances_with_validated_alternatives": 0})
        row["instances"] += 1
        row["arrivals"] += int(counts[qid])
        if qid in accepted:
            row["measured_instances"] += 1
            row["measured_arrivals"] += int(counts[qid])
            row["instances_with_validated_alternatives"] += bool(accepted[qid]["alternatives"])
    for row in result.values():
        row["unmeasured_arrivals"] = row["arrivals"] - row["measured_arrivals"]
    return result


def build_runtime_profile(enumeration, measurements, storage, *, budget_bytes,
                          candidate_dependencies=None, computation_sources=None,
                          conflicts=(), conflict_policy="distinct namespaced physical objects; local use conflicts checked by rewrite proofs",
                          min_samples=3, min_warmup=1, allow_partial_workload=False):
    """Return ``enumeration``, ``cost_profile``, ``report`` and ``evaluation``.

    Measurements contain context and queries[qid] = {baseline, alternatives}.
    Records use exact original_query_sha256, actual query_sha256, cost_scope,
    context_id/engine_fingerprint/physical_access_context and samples accepted by
    summarize_samples. Alternatives additionally name id, requires,
    explicit_views, read_use_count and semantic_check='passed'.

    Storage values must declare bytes, estimated/measured evidence, provenance,
    and the SAME physical_access_context. Optional layout/record_count/width
    evidence is retained. A tuple-row backend cannot silently inherit dense
    vertex-property storage estimates.

    Unknown/unmeasured alternatives are omitted with diagnostics. Missing
    baselines remain unknown by default and prevent selection. Explicit partial
    workload mode retains only measured business queries and reports excluded
    arrival counts; it never projects measured savings onto missing queries.
    """
    context = _context(measurements)
    _integer(min_samples, "min_samples", positive=True)
    _integer(min_warmup, "min_warmup")
    protocol = measurement_protocol(context)
    if protocol is not None:
        min_samples, min_warmup = protocol["timed_runs"], protocol["warmup_runs"]
    budget = _number(budget_bytes, "budget_bytes")
    if budget.denominator != 1:
        raise ValueError("budget_bytes must be an integer")
    queries, workload, counts, candidates, related, prerequisites = inventory(enumeration)
    measured = measurements.get("queries")
    if not isinstance(measured, dict) or set(measured) - set(workload):
        raise ValueError("Measurement queries must refer only to known business query variants")
    if not isinstance(storage, dict) or set(storage) - set(candidates):
        raise ValueError("Storage must refer only to known physical candidate IDs")
    dependencies = {cid: set((candidate_dependencies or {}).get(cid, [])) for cid in candidates}
    if set(candidate_dependencies or {}) - set(candidates):
        raise ValueError("Unknown candidate dependency owner")
    if any(cid in deps or not deps <= set(candidates) for cid, deps in dependencies.items()):
        raise ValueError("Unknown or self-referencing candidate dependencies")
    source_declarations = copy.deepcopy(computation_sources or {})
    if any(s not in queries or queries[s].get("role") != "computation_source" for s in source_declarations):
        raise ValueError("Unknown computation source declaration")
    for source, declaration in source_declarations.items():
        if declaration.get("context_id") != context["id"] or declaration.get("evidence") not in ("estimated", "measured") or not declaration.get("provenance"):
            raise ValueError("Computation source requires matching context and explicit evidence: " + source)
        if declaration.get("state") == "candidates":
            providers = _names(declaration.get("requires"), "source.requires")
            if not providers or not providers <= set(candidates):
                raise ValueError("Invalid computation source providers")
        elif declaration.get("state") != "preexisting":
            raise ValueError("Computation source must be preexisting or candidate-supplied")
    for cid, required_sources in prerequisites.items():
        for source in required_sources:
            declaration = source_declarations.get(source, {})
            if declaration.get("state") == "candidates":
                dependencies[cid].update(declaration["requires"])

    def closure(ids):
        result, active = set(), set()
        def visit(cid):
            if cid in active:
                raise ValueError("Candidate dependency cycle")
            if cid in result:
                return
            active.add(cid)
            for dependency in dependencies[cid]:
                visit(dependency)
            active.remove(cid)
            result.add(cid)
        for cid in ids:
            visit(cid)
        return result
    for cid in candidates:
        closure([cid])
    physical_conflicts = []
    for pair in conflicts:
        if not isinstance(pair, (list, tuple)) or len(pair) != 2 or pair[0] == pair[1] or not set(pair) <= set(candidates):
            raise ValueError("Invalid physical deployment conflict")
        physical_conflicts.append(list(pair))

    storage_quantities, rejected = {}, []
    for cid, row in storage.items():
        try:
            if not isinstance(row, dict) or row.get("physical_access_context") != context["physical_access_context"]:
                raise ValueError("Storage physical access context differs from measured reads")
            value = _number(row.get("value"), "storage.value", positive=True)
            if value.denominator != 1 or row.get("unit", "bytes") != "bytes":
                raise ValueError("Storage must be positive integer bytes")
            if row.get("evidence") not in ("measured", "estimated") or not row.get("provenance"):
                raise ValueError("Storage needs measured/estimated evidence and provenance")
            if row.get("context_id", context["id"]) != context["id"]:
                raise ValueError("Storage context differs from runtime experiment")
            storage_quantities[cid] = {**copy.deepcopy(row), "value": str(value), "unit": "bytes",
                                       "context_id": context["id"]}
        except (TypeError, ValueError) as error:
            rejected.append({"candidate": cid, "kind": "storage", "reason": str(error)})

    def quantity(stats):
        return {"value": stats["seconds"], "unit": "seconds", "evidence": "measured",
                "context_id": context["id"],
                "provenance": "Median of complete-query timed executions; warmups excluded; samples_sha256=" + stats["samples_sha256"],
                "measurement_summary": stats}

    accepted, statistics_by_query = {}, {}
    for qid in sorted(workload):
        entry = measured.get(qid, {})
        try:
            if not isinstance(entry, dict):
                raise ValueError("Measured query entry must be an object")
            baseline = entry.get("baseline")
            if not isinstance(baseline, dict):
                raise ValueError("Missing baseline runtime")
            _parameter_identity(baseline, workload[qid])
            if baseline.get("original_query_sha256") != query_sha256(workload[qid].get("cypher", "")):
                raise ValueError("Baseline original-query hash differs from prepared query/parameters")
            if (baseline.get("cost_scope") == "whole_query" and
                    baseline.get("query_sha256") != baseline["original_query_sha256"]):
                raise ValueError("Whole-query baseline executed-query hash differs from original query")
            _pipeline(baseline, queries, qid, True, source_declarations)
            base = summarize_samples(baseline, context, min_samples=min_samples, min_warmup=min_warmup)
        except (KeyError, TypeError, ValueError) as error:
            rejected.append({"query": qid, "kind": "baseline", "reason": str(error)})
            continue
        accepted[qid] = {"baseline": quantity(base), "alternatives": []}
        statistics_by_query[qid] = {"baseline": base, "alternatives": {}}
        ids = set()
        alternatives = entry.get("alternatives", [])
        if not isinstance(alternatives, list):
            raise ValueError("Measured alternatives must be a list")
        for index, record in enumerate(alternatives):
            pid = record.get("id") if isinstance(record, dict) else None
            try:
                if not isinstance(pid, str) or not pid or pid in ids:
                    raise ValueError("Alternative requires a unique nonempty plan ID")
                ids.add(pid)
                if record.get("original_query_sha256") != baseline["original_query_sha256"]:
                    raise ValueError("Alternative belongs to a different original query/parameter variant")
                _parameter_identity(record, workload[qid])
                if record.get("semantic_check") != "passed":
                    raise ValueError("Alternative lacks rewrite semantic evidence")
                required = _names(record.get("requires"), "requires")
                explicit = _names(record.get("explicit_views"), "explicit_views")
                if not required or not explicit or not explicit <= required <= set(candidates):
                    raise ValueError("Alternative requires unknown or missing physically read candidates")
                if any(qid not in related[cid] for cid in required):
                    raise ValueError("Alternative candidate lacks a declared query association")
                reads = _integer(record.get("read_use_count"), "read_use_count", positive=True)
                if reads < len(explicit):
                    raise ValueError("Read count is smaller than the number of physical views read")
                all_required = closure(required)
                missing = all_required - set(storage_quantities)
                if missing:
                    raise ValueError("Missing compatible storage estimates: " + ", ".join(sorted(missing)))
                undeclared = set().union(*(prerequisites[cid] for cid in all_required)) - set(source_declarations)
                if undeclared:
                    raise ValueError("Missing materialization source declaration: " + ", ".join(sorted(undeclared)))
                _pipeline(record, queries, qid, False, source_declarations)
                stats = summarize_samples(record, context, min_samples=min_samples, min_warmup=min_warmup)
                if any(stats[key] != base[key] for key in ("row_count", "result_sha256", "schema_sha256")):
                    raise ValueError("Alternative result rows/schema differ from measured baseline")
                plan = {"id": pid, "requires": sorted(required), "explicit_views": sorted(explicit),
                        "read_use_count": reads, "cost_scope": record["cost_scope"],
                        "semantic_check": "passed", "cost": quantity(stats),
                        "runtime_evidence": {"executed_query_sha256": record["query_sha256"],
                                             "original_query_sha256": record["original_query_sha256"],
                                             "physical_access_context": context["physical_access_context"],
                                             "pipeline": copy.deepcopy(record.get("pipeline"))}}
                accepted[qid]["alternatives"].append(plan)
                statistics_by_query[qid]["alternatives"][pid] = {
                    **stats, "observed_median_saving_seconds": str(Fraction(base["seconds"]) - Fraction(stats["seconds"])),
                    "observed_median_cost_ratio": str(Fraction(base["seconds"]) / Fraction(stats["seconds"])),
                    "observed_sample_saving_range_seconds": [
                        str((Fraction(base["min_ms"]) - Fraction(stats["max_ms"])) / 1000),
                        str((Fraction(base["max_ms"]) - Fraction(stats["min_ms"])) / 1000)],
                    "sample_range_is_confidence_interval": False,
                    "all_observed_baseline_runs_slower": Fraction(base["min_ms"]) > Fraction(stats["max_ms"])}
            except (KeyError, TypeError, ValueError) as error:
                rejected.append({"query": qid, "plan": pid, "alternative_index": index,
                                 "kind": "alternative", "reason": str(error)})

    # No observations must not become an apparently ready empty workload. Keep
    # missing baselines explicit even when partial-scope mode was requested.
    retained_queries = set(accepted) if allow_partial_workload and accepted else set(workload)
    retained_candidates = closure({cid for entry in accepted.values()
                                   for plan in entry["alternatives"] for cid in plan["requires"]})
    retained_sources = set().union(*(set(query_source_closure(queries, qid)) for qid in retained_queries)) if retained_queries else set()
    for cid in retained_candidates:
        retained_sources.update(prerequisites[cid])
    scoped = dict(enumeration)
    scoped["input"] = dict(enumeration["input"])
    scoped["input"]["queries"] = []
    for q in enumeration["input"]["queries"]:
        if q["id"] not in retained_queries | retained_sources:
            continue
        q = dict(q)
        if q.get("role") == "computation_source":
            q["workload_query_ids"] = sorted(set(q.get("workload_query_ids", [])) & retained_queries)
        scoped["input"]["queries"].append(q)
    scoped["candidates"] = [c for c in enumeration["candidates"] if candidate_id(c) in retained_candidates]
    definitions = {c["definition_key"] for c in scoped["candidates"]}
    retained_owner_ids = retained_queries | retained_sources
    scoped["uses"] = [u for u in enumeration.get("uses", [])
                      if any(u["source"] == owner or u["source"].startswith(owner + "/") for owner in retained_owner_ids)
                      and set(u["definitions"]) <= definitions]
    scoped["candidate_workload"] = [row for row in enumeration.get("candidate_workload", [])
                                    if row.get("candidate_id", row.get("id")) in retained_candidates]
    scoped.pop("workload_summary", None)
    generation = enumeration.get("plan_generation", enumeration.get("estimation_scope"))
    coverage = {"complete": False, "truncated": generation.get("truncated") if isinstance(generation, dict) else None,
                "supported_scopes": ["Measured complete-query plans with stable typed results matching baseline"],
                "unsupported_scopes": ["Unmeasured alternatives and excluded workload queries", "Predictions of throughput or unobserved runtime"],
                "source_generation": copy.deepcopy(generation),
                "original_business_queries": len(workload), "measured_baselines": len(accepted),
                "retained_business_queries": len(retained_queries),
                "original_arrivals": str(sum(counts.values())),
                "retained_arrivals": str(sum(counts[q] for q in retained_queries)),
                "omitted_queries": sorted(set(workload) - retained_queries),
                "missing_baselines": sorted(set(workload) - set(accepted)),
                "original_candidates": len(candidates), "retained_candidates": len(retained_candidates),
                "measured_alternatives": sum(len(q["alternatives"]) for q in accepted.values()),
                "parameter_coverage_by_template": parameter_coverage(workload, counts, accepted),
                "missing_baseline_arrivals": str(sum(counts[q] for q in set(workload) - set(accepted))),
                "measured_baseline_arrivals": str(sum(counts[q] for q in accepted)),
                "sampling_extrapolation": "none; each measured instance retains only its own observed arrival count",
                "partial_workload_explicitly_enabled": allow_partial_workload,
                "physical_access_context": context["physical_access_context"]}
    scoped["runtime_measurement_scope"] = coverage
    profile = cost_profile_template(scoped, "query_only")
    profile.update(context=context, cost_unit="seconds", budget_bytes=int(budget),
                   conflicts=[pair for pair in physical_conflicts if set(pair) <= retained_candidates],
                   conflict_policy=conflict_policy,
                   assumptions={"storage_additive": True, "independent_additive": False},
                   plan_generation=coverage,
                   runtime_validation={"measured_here": False, "input_samples_validated": True,
                                       "statistic": ("one successful complete-query timed observation; no warmup" if protocol == {"timed_runs": 1, "warmup_runs": 0}
                                                     else "median of successful timed complete-query samples"),
                                       "min_samples": min_samples, "min_warmup": min_warmup,
                                       "sample_count_policy": "exact_explicit_protocol" if protocol is not None else "legacy_minimum_counts",
                                       "measurement_protocol": protocol,
                                       "worst_case_runtime_guarantee": None,
                                       "throughput_prediction": None,
                                       "interpretation": "Weighted isolated query service time demand; finite-sample costs do not certify production latency or concurrency effects"})
    for qid in retained_queries & set(accepted):
        profile["query_costs"][qid] = accepted[qid]
    directly_required = {cid for entry in accepted.values() for plan in entry["alternatives"] for cid in plan["requires"]}
    for cid in retained_candidates:
        profile["candidate_costs"][cid].update(storage=storage_quantities[cid],
                                              requires=sorted(dependencies[cid]),
                                              no_read_benefit=cid not in directly_required)
    profile["computation_sources"] = {s: row for s, row in source_declarations.items() if s in retained_sources}
    evaluation = evaluate_cost_profile(scoped, profile)
    report = {"model": MODEL, "status": evaluation["status"], "coverage": coverage,
              "rejected": rejected, "measurements": statistics_by_query,
              "warnings": ["A measured median cost is not a confidence bound or a worst-case runtime guarantee.",
                           "Future combined deployments may change cache and contention; selected deployment needs a joint rerun.",
                           "Physical access and storage evidence apply only to the declared backend."],
              "cost_unit": "seconds", "objective_unit": "seconds/second", "changes_database": False}
    return {"enumeration": scoped, "cost_profile": profile, "report": report, "evaluation": evaluation}


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--enumeration", required=True)
    parser.add_argument("--measurements", required=True)
    parser.add_argument("--storage", required=True)
    parser.add_argument("--budget-bytes", required=True, type=int)
    parser.add_argument("--output", required=True)
    parser.add_argument("--allow-partial-workload", action="store_true")
    parser.add_argument("--min-samples", type=int, default=3)
    parser.add_argument("--min-warmup", type=int, default=1)
    args = parser.parse_args(argv)
    read = lambda path: json.loads(Path(path).read_text(), parse_float=str)
    measurements = read(args.measurements)
    result = build_runtime_profile(read(args.enumeration), measurements, read(args.storage),
        budget_bytes=args.budget_bytes, candidate_dependencies=measurements.get("candidate_dependencies"),
        computation_sources=measurements.get("computation_sources"), conflicts=measurements.get("conflicts", []),
        min_samples=args.min_samples, min_warmup=args.min_warmup,
        allow_partial_workload=args.allow_partial_workload)
    output = Path(args.output)
    output.mkdir(parents=True, exist_ok=True)
    for key, name in (("enumeration", "supported-enumeration.json"), ("cost_profile", "cost-profile.json"),
                      ("report", "runtime-report.json"), ("evaluation", "evaluation.json")):
        (output / name).write_text(json.dumps(result[key], indent=2, sort_keys=True) + "\n")
    print(json.dumps({"status": result["report"]["status"], "coverage": result["report"]["coverage"]}))
    return 0 if result["report"]["status"] == "ready" else 2


if __name__ == "__main__":
    raise SystemExit(main())
