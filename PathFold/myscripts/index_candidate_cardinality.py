#!/usr/bin/env python3
"""Prove and prepare exact, read-only key-group probes for emitted candidates.

No database is opened here. A supported probe removes a suffix of OPTIONAL
MATCHes and COUNT calculations, while retaining the mandatory key-producing
pattern and its filters. Executing it measures source groups, not query speed,
build success, or allocated storage bytes. Unsupported candidates stay unknown.
"""
from __future__ import annotations

import argparse
import copy
import hashlib
import json
from pathlib import Path

if __package__:
    from .rewrite_index_query import Unsupported, decode, ident, query_stages, tokens, top_keyword
else:
    from rewrite_index_query import Unsupported, decode, ident, query_stages, tokens, top_keyword


RULE = "mandatory_key_groups_optional_count_v1"
FORBIDDEN = {"CALL", "UNION", "UNWIND", "CREATE", "MERGE", "SET", "DELETE", "DETACH",
             "REMOVE", "FILL", "ALTER", "DROP", "COPY", "LOAD", "FOREACH", "EXPLAIN", "PROFILE"}
FIXED_FUNCTIONS = {"ABS", "CAST", "COALESCE", "NULLIF", "LOWER", "UPPER", "LENGTH",
                   "CHAR_LENGTH", "STARTS_WITH", "ENDS_WITH", "CONTAINS", "DATE", "TIMESTAMP",
                   "TO_DATE", "TO_INTERVAL", "INTERVAL", "DATE_PART", "LABEL", "LIST_CONTAINS"}


def digest(text):
    return hashlib.sha256(text.encode()).hexdigest()


def _name(expression):
    ts = tokens(expression)
    if len(ts) == 1 and ts[0]["normalized"][0] == "name":
        return decode(ts[0]["text"])
    raise Unsupported("Expected a direct graph or projection alias")


def _group_dependency(expression):
    ts = tokens(expression)
    if len(ts) == 1 and ts[0]["normalized"][0] == "name":
        return decode(ts[0]["text"])
    if (len(ts) == 3 and ts[0]["normalized"][0] == "name" and ts[1]["text"] == "."
            and ts[2]["normalized"][0] == "name"):
        return decode(ts[0]["text"])
    raise Unsupported("Grouping must be a retained graph key or its direct property")


def _count(expression):
    ts = tokens(expression)
    if len(ts) < 4 or ts[0]["text"].upper() != "COUNT" or ts[1]["text"] != "(" or ts[-1]["text"] != ")":
        return False
    # Deliberately exclude nested aggregates, subqueries and scalar finalizers.
    arg = ts[2:-1]
    distinct = bool(arg and arg[0]["text"].upper() == "DISTINCT")
    if distinct:
        arg = arg[1:]
    if len(arg) == 1 and arg[0]["text"] == "*":
        return not distinct
    if len(arg) == 1 and arg[0]["normalized"][0] == "name":
        return True
    return (len(arg) == 3 and arg[0]["normalized"][0] == "name" and arg[1]["text"] == "."
            and arg[2]["normalized"][0] == "name")


def _reading_prefix(text):
    """Return the mandatory prefix and the non-NULL nodes it binds.

    The emitted source has already passed the real binder. This restricted
    lexical check accepts only MATCH / OPTIONAL MATCH clauses and their WHERE
    conditions before the sole aggregate boundary.
    """
    ts = tokens(text)
    clauses, i = [], 0
    while i < len(ts):
        if top_keyword(ts, i, {"OPTIONAL"}):
            if i + 1 >= len(ts) or not top_keyword(ts, i + 1, {"MATCH"}):
                raise Unsupported("Malformed OPTIONAL MATCH")
            clauses.append({"begin": ts[i]["begin"], "start": i + 2, "optional": True})
            i += 2
            continue
        if top_keyword(ts, i, {"MATCH"}):
            clauses.append({"begin": ts[i]["begin"], "start": i + 1, "optional": False})
        elif top_keyword(ts, i, FORBIDDEN | {"WITH", "RETURN", "ORDER", "SKIP", "LIMIT"}):
            raise Unsupported("Unsupported operation in matching prefix")
        i += 1
    if not clauses or clauses[0]["optional"] or ts[0]["text"].upper() != "MATCH":
        raise Unsupported("A mandatory MATCH prefix is required")
    optional_seen, names, optional_count = False, set(), 0
    cut = len(text)
    for pos, clause in enumerate(clauses):
        finish = clauses[pos + 1]["begin"] if pos + 1 < len(clauses) else len(text)
        if clause["optional"]:
            optional_count += 1
            optional_seen = True
            cut = min(cut, clause["begin"])
            continue
        if optional_seen:
            raise Unsupported("Mandatory MATCH after OPTIONAL can remove key groups")
        # Only outer node patterns count; function arguments and subqueries in
        # a WHERE are not graph bindings. Anonymous nodes cannot be output keys.
        for j in range(clause["start"], len(ts)):
            if ts[j]["begin"] >= finish or top_keyword(ts, j, {"WHERE"}):
                break
            if ts[j]["text"] == "(" and ts[j]["depth"] == 0 and j + 1 < len(ts):
                candidate = ts[j + 1]
                if candidate["normalized"][0] == "name":
                    names.add(decode(candidate["text"]))
    mandatory = text[:cut].rstrip()
    mts = tokens(mandatory)
    if any(t["text"] == "*" for t in mts):
        raise Unsupported("Recursive or arithmetic mandatory prefixes are outside the cheap-probe rule")
    if any(t["kind"] == "word" and t["text"].upper() in {"EXISTS", "RAND", "RANDOM", "NOW"}
           and (j == 0 or mts[j - 1]["text"] != ".") for j, t in enumerate(mts)):
        raise Unsupported("Subqueries or volatile mandatory predicates are unsupported")
    if any(t["normalized"][0] == "function" and t["text"].upper() not in FIXED_FUNCTIONS for t in mts):
        raise Unsupported("Unknown mandatory-prefix function is not proved deterministic")
    return mandatory, names, optional_count


def prepare_candidate(candidate):
    """Return a probe with proof metadata, or unsupported with no numeric guess."""
    source = candidate.get("source_query", "")
    base = {"candidate_id": candidate.get("id"), "rule": RULE,
            "source_query_sha256": digest(source), "cardinality": None,
            "cardinality_scope": "materialized_source_groups",
            "supports_time_prediction": False, "supports_allocated_bytes_prediction": False}
    try:
        if candidate.get("kind") != 5:
            raise Unsupported("Only computation-prefix candidates (kind 5) are supported")
        validation = candidate.get("validation", {})
        if (validation.get("source_binding") != "passed" or
                validation.get("semantic_proof") != "rule_checked_under_declared_contracts"):
            raise Unsupported("A bound, enumerator-proved source is required")
        ts = tokens(source)
        if any(t["kind"] == "parameter" for t in ts):
            raise Unsupported("Runtime parameters cannot enter a source-cardinality probe")
        if any(top_keyword(ts, i, FORBIDDEN) for i in range(len(ts))):
            raise Unsupported("Only a read-only matching/aggregation source is supported")
        if any(t["text"] == ";" for t in ts[:-1]):
            raise Unsupported("Multiple statements are unsupported")
        stages = query_stages(source)
        if len(stages) != 2 or [s["keyword"] for s in stages] != ["WITH", "RETURN"]:
            raise Unsupported("Exactly one aggregate WITH and one final RETURN are required")
        first, final = stages
        if first["distinct"] or final["distinct"]:
            raise Unsupported("Extra projection DISTINCT is unsupported")
        if tokens(source[first["tail"]:final["projection"]]):
            raise Unsupported("Post-aggregation filtering, matching, order or truncation is unsupported")
        if any(t["text"] != ";" for t in tokens(source[final["tail"]:])):
            raise Unsupported("Final filtering, ordering or truncation is unsupported")
        projected = {}
        for item in first["items"]:
            name = item["alias"] or _name(item["expression"])
            if name in projected:
                raise Unsupported("Duplicate projection alias")
            projected[name] = item["expression"]
        outputs = {}
        for item in final["items"]:
            name = item["alias"] or _name(item["expression"])
            if name in outputs:
                raise Unsupported("Duplicate output alias")
            outputs[name] = _name(item["expression"])
        keys = candidate.get("keys", [])
        if len(keys) not in (1, 2) or len(set(keys)) != len(keys):
            raise Unsupported("One or two distinct graph keys are required")
        expected = list(keys) + [f"value_{i}" for i in range(len(candidate.get("columns", [])))]
        if set(outputs) != set(expected):
            raise Unsupported("Output interface differs from the declared keys and values")
        if not all(name in projected for name in outputs.values()):
            raise Unsupported("Final output does not directly reference the aggregate projection")
        origins = [_name(projected[outputs[key]]) for key in keys]
        if len(set(origins)) != len(origins):
            raise Unsupported("Repeated underlying graph key")
        aggregate_count = 0
        for expression in projected.values():
            if _count(expression):
                aggregate_count += 1
            elif _group_dependency(expression) not in origins:
                raise Unsupported("An extra non-key grouping expression can split a storage key")
        if not aggregate_count:
            raise Unsupported("An explicit COUNT aggregation is required")
        mandatory, bound, removed = _reading_prefix(source[:first["projection"]])
        if not set(origins).issubset(bound):
            raise Unsupported("Every output key must be bound by the mandatory prefix")
        probe = mandatory + "\nWITH DISTINCT " + ", ".join(map(ident, origins)) + "\nRETURN count(*) AS groups"
        return {**base, "status": "ready", "measurement_status": "not_run",
                "probe_id": "key-groups-" + digest(probe)[:20], "probe_query": probe,
                "probe_query_sha256": digest(probe), "proof": {
                    "storage_key_origins": dict(zip(keys, origins)),
                    "mandatory_node_bindings": sorted(bound),
                    "omitted_optional_clauses": removed, "omitted_count_expressions": aggregate_count,
                    "grouping": "exactly_the_retained_graph_keys_and_their_functionally_dependent_properties",
                    "group_presence": "mandatory_keys_non_null_and_optional_suffix_preserves_every_input_row",
                    "post_aggregate_row_removal": False,
                    "identity": "source_row_count = count(distinct mandatory_prefix_graph_key_tuples)",
                    "conditions": ["source binding and enumerator contracts remain valid",
                                   "the same immutable database snapshot is used for source and probe",
                                   "query execution completes successfully"],
                    "storage_caveat": "Dense vertex/existing-edge allocation may exceed source group count; byte costing remains separate",
                    "cost_caveat": "Optional expansion and aggregate values are omitted; low wall-clock cost is not guaranteed"}}
    except (Unsupported, KeyError, IndexError, TypeError, ValueError) as error:
        return {**base, "status": "unsupported", "reason": str(error)}


def prepare_job(candidates, database):
    plans = [prepare_candidate(c) for c in candidates]
    ids = [p["candidate_id"] for p in plans]
    if any(not isinstance(cid, str) or not cid for cid in ids) or len(set(ids)) != len(ids):
        raise ValueError("Candidate IDs must be nonempty and unique")
    unique = {p["probe_id"]: p for p in plans if p["status"] == "ready"}
    job = {"database": str(database), "commands": [], "runs": 1, "warmup": 0, "max_rows": 1,
           "queries": [{"id": key, "cypher": p["probe_query"], "export_rows": True}
                       for key, p in sorted(unique.items())]}
    return {"format_version": 1, "rule": RULE, "plans": plans, "job": job,
            "job_sha256": digest(json.dumps(job, sort_keys=True)), "executes_queries": False}


def attach_results(prepared, result, *, database_snapshot, engine_fingerprint):
    """Attach a matching runner result, without converting failures into zero."""
    if not database_snapshot or not engine_fingerprint:
        raise ValueError("Explicit database snapshot and engine fingerprint are required")
    job = prepared["job"]
    if digest(json.dumps(job, sort_keys=True)) != prepared["job_sha256"] or job.get("commands"):
        raise ValueError("Probe job provenance changed")
    job_queries = {q["id"]: q for q in job["queries"]}
    rows = result.get("queries", [])
    if len({q.get("id") for q in rows}) != len(rows):
        raise ValueError("Duplicate probe result IDs")
    actual = {q.get("id"): q for q in rows}
    if set(actual) - set(job_queries):
        raise ValueError("Result contains unknown probe IDs")
    output = copy.deepcopy(prepared)
    for plan in output["plans"]:
        if plan["status"] != "ready":
            continue
        q = job_queries.get(plan["probe_id"], {})
        if q.get("cypher") != plan["probe_query"] or digest(plan["probe_query"]) != plan["probe_query_sha256"]:
            raise ValueError("Probe query provenance changed")
        measured = actual.get(plan["probe_id"], {})
        values = measured.get("rows", [])
        valid = (result.get("complete") is True and result.get("process_status", 0) == 0
                 and measured.get("ok") is True and not measured.get("error")
                 and all(sample.get("ok") is True for sample in measured.get("samples", []))
                 and measured.get("columns") == ["groups"] and len(values) == 1
                 and isinstance(values[0], list) and len(values[0]) == 1
                 and type(values[0][0]) is int and values[0][0] >= 0)
        plan["measurement_status"] = "measured" if valid else "failed_or_incomplete"
        plan["cardinality"] = values[0][0] if valid else None
        plan["measurement"] = {"source": "executed_exact_mandatory_key_group_probe",
                               "exact": valid, "database": job["database"],
                               "database_snapshot": database_snapshot,
                               "engine_fingerprint": engine_fingerprint,
                               "probe_query_sha256": plan["probe_query_sha256"],
                               "job_sha256": prepared["job_sha256"],
                               "raw_result": copy.deepcopy(measured)}
    return output


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--enumeration", type=Path, required=True)
    parser.add_argument("--database", required=True)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--job-output", type=Path)
    args = parser.parse_args(argv)
    enumeration = json.loads(args.enumeration.read_text())
    prepared = prepare_job(enumeration["candidates"], args.database)
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(json.dumps(prepared, indent=2, sort_keys=True) + "\n")
    if args.job_output:
        args.job_output.parent.mkdir(parents=True, exist_ok=True)
        args.job_output.write_text(json.dumps(prepared["job"], indent=2, sort_keys=True) + "\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
