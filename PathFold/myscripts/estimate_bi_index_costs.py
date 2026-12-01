#!/usr/bin/env python3
"""Read-only SF1 cardinality and row-work estimation for index selection.

Complete multi-view query rewrites and materialized-prefix residuals are rebound
and planned against temporary metadata. Unsupported rewrites remain unknown;
their candidates stay in the original inventory. No database query is executed
or schema changed.
The output is uncalibrated logical work, not query time or measured speedup.
Use measure_index_runtime.py for complete-query execution measurements.
"""
from __future__ import annotations

import argparse
from collections import Counter, defaultdict
import copy
import hashlib
import json
import math
import os
from pathlib import Path
import re
import subprocess
import sys
from fractions import Fraction

if __package__:
    from .evaluate_index_candidates import cost_profile_template, inventory
    from .estimate_local_index_uses import estimate_local_use
    from .index_native_presence import count_presence
else:
    from evaluate_index_candidates import cost_profile_template, inventory
    from estimate_local_index_uses import estimate_local_use
    from index_native_presence import count_presence

MODEL = "sf1-row-work-v2-joint"
UNIT = "estimated_row_work"
RUNTIME_WARNING = (
    "UNCALIBRATED ROW-WORK ONLY: this model does not predict elapsed time, "
    "time savings, speedup, or throughput. Selection certificates concern the "
    "supplied work objective only. Use measure_index_runtime.py for measured "
    "complete-query runtimes."
)


def runtime_validation():
    """Keep work-model results distinguishable from calibrated runtime costs."""
    return {"supports_time_prediction": False, "actual_latency_measured": False,
            "seconds_per_work_unit": None, "time_savings_prediction_seconds": None,
            "speedup_prediction": None, "throughput_prediction": None,
            "runtime_guarantee": "none", "interpretation": RUNTIME_WARNING}


KEY_BYTES, RECORD_OVERHEAD_BYTES, STRING_BYTES = 16, 16, 32
BT = chr(96)
IDENT = r"(?:" + BT + r"(?:[^" + BT + r"]|" + BT * 2 + r")+" + BT + r"|[A-Za-z_][A-Za-z_0-9]*)"


def unquote(text):
    return text.strip().removeprefix(BT).removesuffix(BT).replace(BT * 2, BT)


def ceil_fraction(value):
    value = Fraction(value)
    return -(-value.numerator // value.denominator)


def dump(path, value):
    Path(path).write_text(json.dumps(value, indent=2, sort_keys=True) + "\n")


def refresh_enumeration(enumeration, engine, output_dir, max_views, reuse=False):
    """Upgrade older single-view exports before a joint-planning CLI run.

    The original result is preserved. Rebinding uses its explicit prepared job
    and declared contracts; no new data constraints are inferred.
    """
    requested_views = max(1, max_views)
    parts = enumeration.get("query_parts", {})
    has_parts = all(use.get("query_part") or parts.get(use.get("query_part_ref", use.get("source")))
                    for use in enumeration.get("uses", []) if use.get("scope", "local") == "local")
    old_views = enumeration.get("input", {}).get("limits", {}).get("views", 1)
    if has_parts and old_views >= requested_views:
        return enumeration
    engine = Path(engine).resolve()
    if not engine.is_file():
        raise ValueError("Joint planning needs an updated enumeration with shared QueryPart metadata; "
                         "build enumerate_bi_history or provide --enumeration-engine")
    directory = Path(output_dir) / "refreshed-enumeration"
    directory.mkdir(parents=True, exist_ok=True)
    job = copy.deepcopy(enumeration["input"])
    job.setdefault("limits", {})["views"] = max(old_views, requested_views)
    fingerprint = {"job_sha256": hashlib.sha256(json.dumps(job, sort_keys=True).encode()).hexdigest(),
                   "engine": str(engine), "engine_mtime_ns": engine.stat().st_mtime_ns}
    result_path, marker = directory / "result.json", directory / "refresh-context.json"
    cached = json.loads(marker.read_text()) if reuse and marker.exists() else None
    if not (cached == fingerprint and result_path.exists()):
        prepared = directory / "prepared-history.json"
        dump(prepared, job)
        command = [sys.executable, str(Path(__file__).with_name("enumerate_bi_history.py")),
                   "--prepared", str(prepared), "--engine", str(engine), "--output", str(directory)]
        with (directory / "refresh.log").open("w") as log:
            subprocess.run(command, stdout=log, stderr=subprocess.STDOUT, check=True)
        dump(marker, fingerprint)
    refreshed = json.loads(result_path.read_text())
    refreshed["joint_planning_refresh"] = {
        "reason": "Missing shared QueryPart metadata or insufficient views per Usage",
        "original_view_limit": old_views, "requested_view_limit": requested_views,
        "original_candidate_count": len(enumeration["candidates"]),
        "refreshed_candidate_count": len(refreshed["candidates"]), "context": fingerprint}
    return refreshed


def walk(node):
    yield node
    for child in node.get("children", []):
        yield from walk(child)


class Statistics:
    def __init__(self, data):
        self.selection_statistics = data.get('selection_statistics', {})
        self.parameter_values = {}
        self.query_id = None
        self.vertices = {x["type_name"]: int(x["count"]) for x in data["vertex_type_statistics"]}
        self.edges = {(x["type_name"], p["source_vertex"], p["destination_vertex"]): int(p["count"])
                      for x in data["edge_type_statistics"] for p in x["vertex_type_pair_statistics"]}

    def domain(self, labels):
        if not labels or any(label not in self.vertices for label in labels):
            raise ValueError("Unknown or unrestricted graph key domain")
        return sum(self.vertices[label] for label in set(labels))

    def edge_domain(self, relation, source, destination):
        return sum(n for (r, s, d), n in self.edges.items()
                   if r == relation and s in source and d in destination)

    def for_query(self, query_id):
        result = copy.copy(self)
        result.query_id = query_id
        result.parameter_values = self.selection_statistics.get('query_parameters', {}).get(query_id, {})
        return result


def key_labels(candidate):
    nodes = {x["binding"]: x["labels"] for x in candidate["nodes"]}
    return [nodes[key] for key in candidate["keys"]]


def binding_domains(cypher, stats, candidate=None):
    """Known typed graph bindings and aliases; never invented scalar NDVs."""
    result = {}
    for m in re.finditer(r"\(\s*(" + IDENT + r")\s*((?::\s*" + IDENT + r"\s*)+)", cypher):
        labels = [unquote(x) for x in re.findall(r":\s*(" + IDENT + r")", m[2])]
        if all(x in stats.vertices for x in labels):
            result[unquote(m[1])] = stats.domain(labels)
    if candidate:
        for i, labels in enumerate(key_labels(candidate)):
            result[candidate["keys"][i]] = result[f"key_{i}"] = stats.domain(labels)
    aliases = [(unquote(a), unquote(b)) for a, b in re.findall(
        r"(?<![\w.])(" + IDENT + r")\s+AS\s+(" + IDENT + r")", cypher, re.I)]
    for _ in range(len(aliases) + 1):
        changed = False
        for old, new in aliases:
            if old in result and new not in result:
                result[new], changed = result[old], True
        if not changed:
            break
    return result


def estimate_plan(plan, cypher, stats, candidate=None):
    """Common weighted row operations; retain raw planner evidence.

    Child corrections propagate using the original optimizer's selectivities.
    LEFT JOIN respects its left input. Known graph grouping domains cap groups.
    KNOWS WSHORTEST uses an explicit Dijkstra-shaped proxy, not walk counts.
    """
    if stats.selection_statistics.get('cost_model_version') in ('execution-work-v1', 'execution-work-v2'):
        if __package__:
            from .index_execution_work_model import estimate
        else:
            from index_execution_work_model import estimate
        return estimate(plan, cypher, stats, candidate)
    if stats.selection_statistics.get('cost_model_version') == 'physical-work-v1':
        if __package__:
            from .index_physical_cost_model import estimate
        else:
            from index_physical_cost_model import estimate
        return estimate(plan, cypher, stats, candidate)
    if stats.selection_statistics.get('version') == 1:
        if __package__:
            from .index_statistics_cost_model import estimate
        else:
            from myscripts.index_statistics_cost_model import estimate
        result = estimate(plan, cypher, stats, candidate)
        if candidate:
            sample = stats.selection_statistics.get('source_cardinalities', {}).get(
                hashlib.sha256(cypher.strip().encode()).hexdigest())
            if sample:
                result = dict(result, rows=sample['estimated_rows'], source_cardinality_sample=sample)
        return result
    if not plan.get("ok"):
        raise ValueError(plan.get("error", "Planning failed or job missing"))
    domains = binding_domains(cypher, stats, candidate)
    corrections, operator_counts = [], {}
    weighted_shortest = bool(re.search(r"\bWSHORTEST\b", cypher, re.I))

    def visit(node):
        typ, raw = node["type"], max(0, int(node["cardinality"]))
        kids = [visit(c) for c in node.get("children", [])]
        inputs, child_work = sum(x[0] for x in kids), sum(x[1] for x in kids)
        rows = Fraction(raw)
        for child, (estimate, _) in zip(node.get("children", []), kids):
            if child["cardinality"]:
                rows *= Fraction(estimate, child["cardinality"])
        rows = max(0, ceil_fraction(rows))
        expression, reasons, special_work = node.get("expressions", ""), [], None
        if typ == "UNION_ALL":
            # Concatenation preserves every branch, including duplicate rows.
            # Branch corrections add; multiplying their scaling factors would
            # incorrectly correlate independent inputs.
            rows = inputs
            reasons.append("union_all_sum_of_branch_rows")
        if typ == "HASH_JOIN" and "Join Type: LEFT" in expression and kids:
            rows = max(rows, kids[0][0])
            reasons.append("left_join_preserves_left_input")
        if typ == "AGGREGATE":
            group = re.search(r"Group By \[(.*?)\]", expression)
            if group:
                names = [unquote(x) for x in group[1].split(",") if x.strip()]
                if not names:
                    rows = 1
                    reasons.append("global_aggregate_one_group")
                elif all(name in domains for name in names):
                    rows = min(rows, math.prod(domains[name] for name in set(names)))
                    reasons.append("known_graph_group_domain_cap")
        if typ in ("LIMIT", "SKIP"):
            literal = re.fullmatch(typ + r"\s+(\d+)", expression.strip(), re.I)
            if not literal or len(kids) != 1:
                raise ValueError("Cannot estimate a nonliteral or malformed " + typ)
            bound = int(literal[1])
            rows = min(inputs, bound) if typ == "LIMIT" else max(0, inputs - bound)
            reasons.append("literal_row_bound")
        if typ == "UNWIND":
            reasons.append("retain_planner_list_length_per_input_no_list_statistics")
        if typ == "RECURSIVE_EXTEND" and weighted_shortest:
            if not re.search(r":\s*" + BT + r"?KNOWS" + BT + r"?\s*\*", cypher, re.I):
                raise ValueError("WSHORTEST proxy requires KNOWS/PERSON domain")
            vertices = stats.domain(["PERSON"])
            edges = stats.edge_domain("KNOWS", ["PERSON"], ["PERSON"])
            origins = kids[0][0] if kids else 1
            rows = min(rows, origins * vertices)
            # BI traverses KNOWS undirected, so model both adjacency directions.
            special_work = origins * (vertices + 2 * edges) * max(1, vertices.bit_length())
            reasons.append("weighted_shortest_dijkstra_proxy_undirected")
        if typ in ("SCAN_NODE_TABLE", "DUMMY_SCAN"):
            own = rows
        elif typ in ("EXTEND", "GET_V", "RECURSIVE_EXTEND"):
            own = inputs + rows if special_work is None else special_work
        elif typ in ("HASH_JOIN", "CROSS_PRODUCT", "INTERSECT", "AGGREGATE", "DISTINCT"):
            own = inputs + rows
        elif typ == "ORDER_BY":
            own = inputs * max(1, inputs.bit_length())
        elif typ in ("PROJECTION", "FILTER", "FLATTEN", "LIMIT", "SKIP", "UNWIND", "UNION_ALL",
                     "MULTIPLICITY_REDUCER", "NODE_LABEL_FILTER"):
            own = inputs
        else:
            raise ValueError("Unsupported logical operator: " + typ)
        operator_counts[typ] = operator_counts.get(typ, 0) + 1
        if rows != raw or special_work is not None or typ == "UNWIND":
            corrections.append({"operator": typ, "expressions": expression, "raw_rows": raw,
                                "estimated_rows": rows,
                                "reason": reasons or ["propagated_child_cardinality_correction"]})
        return rows, child_work + own

    rows, work = visit(plan["operators"])
    return {"work": work, "rows": rows, "raw_planner_cost": plan["cost"],
            "raw_planner_rows": plan["cardinality"], "operator_counts": operator_counts,
            "cardinality_corrections": corrections, "weighted_shortest_proxy": weighted_shortest,
            "confidence": "uncalibrated_cardinality_model"}


def type_width(typ):
    if typ in ("BOOL", "BOOLEAN", "INT8", "UINT8"):
        return 1
    if typ in ("INT16", "UINT16"):
        return 2
    if typ in ("INT32", "UINT32", "FLOAT", "DATE"):
        return 4
    if typ in ("INT64", "UINT64", "DOUBLE", "TIMESTAMP", "INTERVAL"):
        return 8
    if typ == "STRING":
        return STRING_BYTES
    raise ValueError("No explicit width model for " + typ)


def estimate_storage(candidate, source_estimate, stats):
    labels = key_labels(candidate)
    source_rows = int(source_estimate["rows"])
    unique = candidate["kind"] in (1, 2, 3, 4, 5)
    if candidate.get('native_physical_realization') and candidate['storage'].get('unique_key') is False:
        # A physical alternative may retain duplicate MATCH rows even when
        # the original logical candidate stored a grouped scalar or set.
        unique = False
    rows = min(source_rows, math.prod(stats.domain(x) for x in labels)) if unique else source_rows
    storage, values = candidate["storage"], sum(type_width(x["type"]) for x in candidate["columns"])
    kind, nulls = storage["kind"], (len(candidate["columns"]) + 7) // 8
    presence = int(kind != 'derived_edge' and count_presence(candidate) is None)
    if kind == "vertex":
        if len(labels) != 1:
            raise ValueError("Vertex property target needs one key")
        records, width, layout = stats.domain(labels[0]), values + nulls + presence, "dense_vertex_property_slots"
    elif kind == "edge":
        if len(labels) != 2:
            raise ValueError("Existing edge property target needs two keys")
        records = stats.edge_domain(storage["relationship_type"], *labels)
        if not records:
            raise ValueError("Existing edge target has no known statistics")
        rows = min(rows, records) if unique else rows
        width, layout = values + nulls + presence, "dense_existing_edge_property_slots"
    elif kind == "derived_edge":
        records = rows
        width, layout = len(labels) * KEY_BYTES + values + nulls + RECORD_OVERHEAD_BYTES, "derived_tuple_rows"
    else:
        raise ValueError("Unsupported storage kind: " + kind)
    result = {"estimated_source_rows": source_rows, "estimated_materialized_rows": rows,
            "storage_records": records, "bytes_per_record": width, "estimated_bytes": max(1, records * width),
            "layout": layout, "group_domain_cap_applied": unique,
            "row_width_assumptions": {"typed_key_bytes": KEY_BYTES, "string_average_bytes": STRING_BYTES,
                                     "derived_record_overhead_bytes": RECORD_OVERHEAD_BYTES,
                                     "value_bytes": values, "null_bitmap_bytes": nulls, "dense_presence_bytes": presence},
            "not_included": ["allocator_alignment", "compression", "implementation_specific_access_structure"]}
    if stats.selection_statistics.get('version') == 1:
        from myscripts.index_native_storage_model import storage_bytes
        physical = storage_bytes(kind, labels, candidate['columns'], rows, stats,
                                 presence=bool(presence), relationship=storage.get('relationship_type'),
                                 exact_empty_batch=kind == 'derived_edge' and not candidate['columns'])
        result.update(estimated_bytes=physical['estimated_bytes'],physical_estimate=physical,
                      not_included=['Degree skew and projected STRING-length distribution beyond supplied statistics'])
    return result


def yaml_type(typ):
    primitive = {"INT64": "DT_SIGNED_INT64", "INT32": "DT_SIGNED_INT32", "UINT64": "DT_UNSIGNED_INT64",
                 "UINT32": "DT_UNSIGNED_INT32", "DOUBLE": "DT_DOUBLE", "FLOAT": "DT_FLOAT", "BOOL": "DT_BOOL"}
    if typ in primitive:
        return {"primitive_type": primitive[typ]}
    if typ == "TIMESTAMP":
        return {"temporal": {"datetime": ""}}
    if typ == "STRING":
        return {"string": {"var_char": {"max_length": 65536}}}
    raise ValueError("Unsupported virtual property type: " + typ)


def catalog_properties(enumeration):
    out = {}
    for q in enumeration["input"]["queries"]:
        for p in q.get("computation_source_spec", {}).get("catalog_projections", []):
            key = (p["relationship_type"], p["property"])
            if key in out and out[key]["type"] != p["type"]:
                raise ValueError("Conflicting producer catalog types")
            out[key] = {k: p[k] for k in ("relationship_type", "property", "type")}
    return list(out.values())


def make_probe_input(enumeration, schema, statistics):
    queries = [{"id": "baseline:" + q["id"], "cypher": q["cypher"],
                "parameter_types": q.get("parameter_types", {})} for q in enumeration["input"]["queries"]]
    queries.extend({"id": "candidate:" + c["id"], "cypher": c["source_query"]} for c in enumeration["candidates"])
    return {"schema": str(Path(schema).resolve()), "stats_path": str(Path(statistics).resolve()),
            "catalog_properties": catalog_properties(enumeration), "queries": queries}


def validate_probe_preparation(job, result):
    """An older probe must not silently ignore the requested execution path."""
    expected = {q['id'] for q in job.get('queries', []) if q.get('execution_plan') is True}
    for row in result.get('queries', []):
        if (row.get('id') in expected and row.get('ok') is True
                and row.get('logical_plan_stage') != 'execution_preparation'):
            raise ValueError('Probe did not use normal execution preparation; rebuild the probe: ' + row['id'])
    physical = {q['id'] for q in job.get('queries', []) if q.get('physical_features') is True}
    for row in result.get('queries', []):
        if row.get('id') in physical and row.get('ok') is True:
            trace = row.get('physical_features', {})
            if (trace.get('version') != 'physical-build-trace-v1'
                    or trace.get('source') != 'successful_operator_builders'
                    or row.get('logical_plan_stage') != 'execution_preparation'):
                raise ValueError('Probe did not export actual physical builder features; rebuild the probe: ' + row['id'])
    return result


def run_probe(probe, job, directory, stem, timeout=300, reuse=False):
    # Paths alone do not identify a cost context: stats/schema may be replaced
    # in place, and a rebuilt planner must invalidate cached plans as well.
    job = copy.deepcopy(job)
    # Builder switches can alter fused spans without changing the binary or
    # schema. A cached trace must describe this process's preparation policy.
    job['estimator_builder_environment'] = {
        name: value for name, value in sorted(os.environ.items())
        if name.startswith(('NEUG_DISABLE_', 'NEUG_ENABLE_'))}
    statistics = json.loads(Path(job['stats_path']).read_text())
    model_version = statistics.get('selection_statistics', {}).get('cost_model_version')
    if model_version in ('physical-work-v1', 'execution-work-v1', 'execution-work-v2'):
        for query in job.get('queries', []):
            query['execution_plan'] = True
            if model_version == 'physical-work-v1':
                query['physical_features'] = True
    fingerprint = hashlib.sha256()
    for path in (job["schema"], job["stats_path"]):
        fingerprint.update(Path(path).read_bytes())
    fingerprint.update(str(Path(probe).stat().st_mtime_ns).encode())
    job["estimator_input_fingerprint"] = fingerprint.hexdigest()
    ip, op = directory / (stem + "-input.json"), directory / (stem + "-output.json")
    existing = json.loads(ip.read_text()) if reuse and ip.exists() else None
    if existing == job and op.exists():
        result = json.loads(op.read_text())
        if result.get("complete"):
            return validate_probe_preparation(job, result)
    dump(ip, job)
    op.unlink(missing_ok=True)
    with (directory / (stem + ".log")).open("w") as log:
        try:
            subprocess.run([str(probe), str(ip), str(op)], stdout=log, stderr=subprocess.STDOUT,
                           timeout=timeout, check=True)
        except (subprocess.TimeoutExpired, subprocess.CalledProcessError):
            if not op.exists():
                raise
    return validate_probe_preparation(job, json.loads(op.read_text()))


def virtual_prefix_job(enumeration, schema_data, statistics_data, storage_estimates):
    """Typed tuple-scan/key-fetch proxy, never a mutation of the real database."""
    if __package__:
        from .index_rewrite_catalog_guard import ensure_catalog_isolation
    else:
        from index_rewrite_catalog_guard import ensure_catalog_isolation
    schema, stats = copy.deepcopy(schema_data), copy.deepcopy(statistics_data)
    vertices, edges = schema["schema"]["vertex_types"], schema["schema"]["edge_types"]
    vid, eid = max(x["type_id"] for x in vertices) + 1, max(x["type_id"] for x in edges) + 1
    original_vertex_names = {x["type_name"] for x in vertices}
    original_edge_names = {x["type_name"] for x in edges}
    candidates = {c["id"]: c for c in enumeration["candidates"]}
    queries = {q["id"]: q for q in enumeration.get("input", {}).get("queries", [])}
    jobs, records, failures = [], {}, {}
    for index, use in enumerate(enumeration.get("uses", [])):
        if use.get("scope") != "prefix" or len(use.get("candidate_ids", [])) != 1:
            continue
        cid = use["candidate_ids"][0]
        if cid not in storage_estimates:
            continue
        candidate = candidates[cid]
        try:
            owner = query_owner(use["source"], queries) if queries else None
            ensure_catalog_isolation(queries[owner]["cypher"] if owner else candidate["source_query"])
            labels = key_labels(candidate)
            if not labels or not use.get("residual_query"):
                raise ValueError("Prefix lacks keys or residual")
            row_label, rows = "IV_EST_ROW_" + str(index), max(1, storage_estimates[cid]["estimated_materialized_rows"])
            if row_label in original_vertex_names or any(
                    f"IV_EST_REF_{index}_{i}" in original_edge_names for i in range(len(labels))):
                raise ValueError("Hypothetical prefix namespace collides with an existing catalog type")
            props = [{"property_id": 0, "property_name": "id", "property_type": yaml_type("INT64")}]
            props.extend({"property_id": i + 1, "property_name": f"value_{i}", "property_type": yaml_type(c["type"])}
                         for i, c in enumerate(candidate["columns"]))
            vertices.append({"type_name": row_label, "type_id": vid, "properties": props, "primary_keys": ["id"]})
            stats["vertex_type_statistics"].append({"type_name": row_label, "type_id": vid, "count": rows})
            vid += 1
            matches = []
            for i, domains in enumerate(labels):
                rel = f"IV_EST_REF_{index}_{i}"
                edges.append({"type_name": rel, "type_id": eid, "properties": [],
                              "vertex_type_pair_relations": [{"source_vertex": row_label, "destination_vertex": x,
                                                             "relation": "MANY_TO_MANY"} for x in domains]})
                division, remainder = divmod(rows, len(domains))
                stats["edge_type_statistics"].append({"type_name": rel, "type_id": eid,
                    "vertex_type_pair_statistics": [{"source_vertex": row_label, "destination_vertex": x,
                                                    "count": division + int(j < remainder)}
                                                   for j, x in enumerate(domains)]})
                eid += 1
                label_text = ":".join(BT + x + BT for x in domains)
                matches.append(f"(ivrow:{BT}{row_label}{BT})-[:{BT}{rel}{BT}]->(key_{i}:{label_text})")
            projection = [f"key_{i}" for i in range(len(labels))]
            projection.extend(f"ivrow.value_{i} AS value_{i}" for i in range(len(candidate["columns"])))
            cypher = "MATCH " + ", ".join(matches) + "\nWITH " + ", ".join(projection) + "\n" + use["residual_query"]
            jid = "whatif:" + str(index)
            jobs.append({"id": jid, "cypher": cypher})
            records[jid] = {"candidate_id": cid, "use_index": index, "source": use["source"],
                            "query": cypher, "row_label": row_label, "estimated_rows": rows}
        except ValueError as error:
            failures[cid] = str(error)
    stats["total_vertex_count"] = sum(x["count"] for x in stats["vertex_type_statistics"])
    stats["total_edge_count"] = sum(p["count"] for x in stats["edge_type_statistics"]
                                  for p in x["vertex_type_pair_statistics"])
    return schema, stats, jobs, records, failures


def query_owner(source, queries):
    matches = [q for q in queries if source == q or source.startswith(q + "/")]
    if len(matches) != 1:
        raise ValueError("Missing/ambiguous source owner: " + source)
    return matches[0]


def final_source_provider(candidate, use, source, baseline_plan, residual_plan, final_part):
    """Strict final-stage pure-alias projection on the actual target edge."""
    projections = source.get("computation_source_spec", {}).get("catalog_projections", [])
    if len(projections) != 1 or candidate["storage"]["kind"] != "edge":
        return False
    p = projections[0]
    if use.get("replaced_through_part") != final_part:
        return False
    if candidate["storage"]["relationship_type"] != p["relationship_type"]:
        return False
    if p.get("key_columns") != [0, 1] or p.get("value_column") != 2:
        return False
    if len(candidate["columns"]) != 1 or candidate["columns"][0]["type"] != p["type"]:
        return False
    reads, outputs = use.get("reads", []), use.get("outputs", [])
    if len(reads) != 1 or len(outputs) != 3 or reads[0].get("optional"):
        return False
    if any(reads[0].get("bindings", {}).get(outputs[i].get("binding")) != f"key_{i}"
           for i in range(2)):
        return False
    if set(reads[0].get("columns", {}).values()) != {0}:
        return False
    labels = key_labels(candidate)
    if not set(labels[0]) <= set(candidate["storage"].get("source_labels", [])) or not set(labels[1]) <= set(candidate["storage"].get("destination_labels", [])):
        return False
    residual = use["residual_query"]
    # No finalizers, graph computation, filtering or row truncation is permitted.
    if re.search(r"\b(MATCH|WHERE|UNWIND|DISTINCT|ORDER|LIMIT|SKIP|CALL|CASE)\b|[()+*/<>=.]", residual, re.I):
        return False
    if not re.fullmatch(r"(?:" + IDENT + r"|\s|,|;)+", residual):
        return False
    original = [(x["name"], x["type"]) for x in baseline_plan.get("columns", [])]
    restored = [(x["name"], x["type"]) for x in residual_plan.get("columns", [])]
    return original == restored and len(original) == 3 and original[2][0] == p["property"]


def candidate_cost_coverage(enumeration, candidates, storage_estimates, benefit_priced,
                            query_costs, joint_prepared, failures, prefix_failures,
                            local_rejections, access_failures, unpriced_pipelines):
    """Describe missing costs without turning model support into an allowlist.

    An unsupported joint rewrite is attached through its actual Usage IDs. This
    preserves the renderer's concrete refusal instead of replacing it with a
    generic local-rule failure. A priced candidate has at least one complete
    alternative; that does not prove all its legal plans have been explored.
    """
    if __package__:
        from .index_query_plan_combinations import _atom
    else:
        from index_query_plan_combinations import _atom

    queries = {q['id']: q for q in enumeration['input']['queries']}
    unknown = set(candidates) - set(benefit_priced)
    reasons, related, atoms = defaultdict(dict), defaultdict(set), {}

    def add(cid, code, reason, query=None):
        if cid not in unknown:
            return
        row = {'code': code, 'reason': reason}
        if query is not None:
            row['query'] = query
        reasons[cid][(code, reason, query or '')] = row

    for use in enumeration.get('uses', []):
        owner = query_owner(use['source'], queries)
        query = queries[owner]
        parents = query.get('workload_query_ids', []) if query.get('role') == 'computation_source' else [owner]
        for cid in use.get('candidate_ids', []):
            related[cid].update(parents)
        try:
            atom = _atom(use, candidates)
            atoms[atom['id']] = atom['physical_ids']
        except ValueError as error:
            for cid in use.get('candidate_ids', []):
                add(cid, 'invalid_usage_for_joint_planning', str(error), owner)
    for qid, details in joint_prepared.get('queries', {}).items():
        for unsupported in details.get('unsupported', []):
            for usage_id in unsupported.get('usage_ids', []):
                for cid in atoms.get(usage_id, ()):
                    add(cid, 'hypothetical_plan_unsupported', unsupported['reason'], qid)
    for cid in sorted(unknown):
        if cid in failures:
            add(cid, 'source_or_storage_estimation_failed', failures[cid])
        if cid in access_failures:
            add(cid, 'hypothetical_access_unsupported', access_failures[cid])
        for qid in sorted(related[cid]):
            if qid in unpriced_pipelines:
                add(cid, 'missing_full_physical_request_cost', unpriced_pipelines[qid]['reason'], qid)
            elif query_costs.get(qid, {}).get('baseline', {}).get('value') is None:
                add(cid, 'missing_query_baseline', failures.get(qid, 'Complete query baseline cost is unknown'), qid)
            details = joint_prepared.get('queries', {}).get(qid, {})
            if details.get('truncated'):
                add(cid, 'associated_query_plan_search_truncated',
                    'Associated query plan search is incomplete: ' + ', '.join(details.get('truncation_reasons', [])), qid)
        if cid in prefix_failures:
            add(cid, 'prefix_estimation_failed', prefix_failures[cid])
        for reason in sorted(local_rejections.get(cid, [])):
            add(cid, 'local_cost_rule_unsupported', reason)
        if not reasons[cid]:
            add(cid, 'no_complete_business_alternative',
                'No complete business-query alternative has an accepted cost; benefit remains unknown')
    missing = {cid: [rows[key] for key in sorted(rows)] for cid, rows in sorted(reasons.items())}
    unknown_baselines = sorted(qid for qid, costs in query_costs.items()
                               if costs.get('baseline', {}).get('value') is None)
    return {
        'scope': 'Full original candidate inventory; partial complete-query cost coverage',
        'candidate_filter_applied': False, 'unknown_benefits_are_not_zero': True,
        'candidate_count': len(candidates), 'candidate_ids': sorted(candidates),
        'usage_count': len(enumeration.get('uses', [])),
        'storage_estimated_count': len(storage_estimates), 'storage_estimated_ids': sorted(storage_estimates),
        'storage_unknown_count': len(set(candidates) - storage_estimates.keys()),
        'storage_unknown_ids': sorted(set(candidates) - storage_estimates.keys()),
        'complete_alternative_priced_count': len(benefit_priced),
        'complete_alternative_priced_ids': sorted(benefit_priced),
        'unknown_read_cost_count': len(unknown), 'unknown_read_cost_ids': sorted(unknown),
        'unknown_read_cost_reasons': missing,
        'unknown_reason_candidate_counts': dict(sorted(Counter(
            code for rows in missing.values() for code in {row['code'] for row in rows}).items())),
        'unknown_query_baseline_count': len(unknown_baselines),
        'unknown_query_baseline_ids': unknown_baselines,
        'truncated_plan_queries': sorted(qid for qid, details in joint_prepared.get('queries', {}).items()
                                         if details.get('truncated')),
        'full_plan_universe_proved': False,
        'coverage_limit': 'A priced candidate participates in at least one costed complete alternative; this is not exhaustive plan coverage or a full-pool optimum certificate'}


def estimate(enumeration, schema_path, statistics_path, probe, output_dir,
             budget_ratio=Fraction(1, 10), timeout_seconds=300, reuse=False,
             max_views=3, max_plans=256, max_combinations=8192):
    import yaml
    if __package__:
        from .estimate_joint_index_plans import virtual_catalog, prepare_joint_jobs, price_joint_jobs, query_source_closure
    else:
        from estimate_joint_index_plans import virtual_catalog, prepare_joint_jobs, price_joint_jobs, query_source_closure

    directory = Path(output_dir)
    directory.mkdir(parents=True, exist_ok=True)
    sd = json.loads(Path(statistics_path).read_text())
    if sd.get('selection_statistics', {}).get('cost_model_version') == 'physical-work-v1':
        raise ValueError('The legacy batch estimator includes logical local/prefix proxies; '
                         'physical-work-v1 requires complete physical request pricing through estimate_plan')
    stats = Statistics(sd)
    queries, workload, _, candidates, _, prerequisites = inventory(enumeration)
    raw = run_probe(probe, make_probe_input(enumeration, schema_path, statistics_path),
                    directory, "probe", timeout_seconds, reuse)
    planned = {x["id"]: x for x in raw.get("queries", [])}
    query_estimates, candidate_estimates, storage_estimates, failures = {}, {}, {}, {}
    for qid, query in queries.items():
        try:
            query_estimates[qid] = estimate_plan(planned.get("baseline:" + qid, {}), query["cypher"], stats)
        except ValueError as error:
            failures[qid] = str(error)
    for cid, candidate in candidates.items():
        try:
            candidate_estimates[cid] = estimate_plan(planned.get("candidate:" + cid, {}),
                                                     candidate["source_query"], stats, candidate)
            storage_estimates[cid] = estimate_storage(candidate, candidate_estimates[cid], stats)
        except ValueError as error:
            failures[cid] = str(error)
    schema, vs, jobs, records, vfailures = virtual_prefix_job(
        enumeration, yaml.safe_load(Path(schema_path).read_text()), sd, storage_estimates)
    sp, stp = directory / "whatif-schema.yaml", directory / "whatif-statistics.json"
    sp.write_text(yaml.safe_dump(schema, sort_keys=False, default_flow_style=False))
    dump(stp, vs)
    raw_whatif = run_probe(probe, {"schema": str(sp.resolve()), "stats_path": str(stp.resolve()),
                                 "catalog_properties": catalog_properties(enumeration), "queries": jobs},
                          directory, "whatif", timeout_seconds, reuse)
    whatif_plans = {x["id"]: x for x in raw_whatif.get("queries", [])}
    whatif_estimates, supported = {}, set()
    vstats = Statistics(vs)
    for jid, record in records.items():
        try:
            whatif_estimates[jid] = estimate_plan(whatif_plans.get(jid, {}), record["query"], vstats)
            supported.add(record["candidate_id"])
        except ValueError as error:
            vfailures[record["candidate_id"]] = str(error)
    local_estimates, local_records, local_rejections = {}, {}, {}
    part_counts = {}
    for coverage in enumeration.get("coverage", []):
        owner = query_owner(coverage["source"], queries)
        part_counts.setdefault(owner, set()).add(coverage["source"])
    for index, use in enumerate(enumeration.get("uses", [])):
        if use.get("scope") != "local" or len(use.get("candidate_ids", [])) != 1:
            continue
        cid = use["candidate_ids"][0]
        if cid not in storage_estimates:
            continue
        owner = query_owner(use["source"], queries)

        def contextual_work(subtree):
            return estimate_plan({"ok": True, "cost": 0, "cardinality": subtree["cardinality"],
                                  "operators": subtree}, queries[owner]["cypher"], stats)

        result = estimate_local_use(candidates[cid], use, planned.get("baseline:" + owner, {}),
                                    estimate_subtree=contextual_work,
                                    query_part_count=len(part_counts.get(owner, [])))
        if result["status"] == "estimated":
            jid = "local:" + str(index)
            local_estimates[jid] = result
            local_records[jid] = {"candidate_id": cid, "use_index": index, "source": use["source"]}
            supported.add(cid)
        else:
            local_rejections.setdefault(cid, set()).add(result["reason"])
    final_parts = {}
    for coverage in enumeration.get("coverage", []):
        source = coverage.get("source", "")
        try:
            owner = query_owner(source, queries)
            single, part = source[len(owner) + 1:].split("/")
            if single == "0":
                final_parts[owner] = max(final_parts.get(owner, 0), int(part))
        except (ValueError, TypeError):
            continue
    providers = {}
    for jid in whatif_estimates:
        rec = records[jid]
        owner = query_owner(rec["source"], queries)
        if queries[owner].get("role") != "computation_source":
            continue
        cid, use = rec["candidate_id"], enumeration["uses"][rec["use_index"]]
        if final_source_provider(candidates[cid], use, queries[owner], planned.get("baseline:" + owner, {}),
                                 whatif_plans[jid], final_parts.get(owner, -1)):
            providers.setdefault(owner, []).append(cid)
    # OR-provider choice is outside this explicitly restricted cost model.
    providers = {source: min(ids, key=lambda x: (storage_estimates[x]["estimated_bytes"], x))
                 for source, ids in providers.items()}
    joint_schema, joint_stats, accesses, access_failures = virtual_catalog(
        yaml.safe_load(Path(schema_path).read_text()), sd, candidates, storage_estimates, key_labels, yaml_type)
    joint_prepared = prepare_joint_jobs(enumeration, candidates, accesses, query_estimates,
                                       max_views=max_views, max_plans=max_plans, max_combinations=max_combinations,
                                       baseline_plans=planned)
    dump(directory / "joint-generation.json", {"jobs": len(joint_prepared["jobs"]),
                                               "pending_plans": len(joint_prepared["pending_plans"]),
                                               "unpriced_pipeline_queries": joint_prepared.get("unpriced_pipeline_queries", {}),
                                               "unpriced_pipeline_proposals": joint_prepared.get("unpriced_pipeline_proposals", []),
                                               "queries": joint_prepared["queries"],
                                               "limits": joint_prepared["limits"]})
    joint_schema_path, joint_stats_path = directory / "joint-schema.yaml", directory / "joint-statistics.json"
    joint_schema_path.write_text(yaml.safe_dump(joint_schema, sort_keys=False, default_flow_style=False))
    dump(joint_stats_path, joint_stats)
    if joint_prepared["jobs"]:
        joint_raw = run_probe(probe, {"schema": str(joint_schema_path.resolve()),
                                     "stats_path": str(joint_stats_path.resolve()),
                                     "catalog_properties": catalog_properties(enumeration),
                                     "checkpoint_every": 64, "queries": joint_prepared["jobs"]},
                              directory, "joint", timeout_seconds, reuse)
    else:
        joint_raw = {"complete": True, "queries": []}
    joint_result = price_joint_jobs(joint_prepared, joint_raw, planned, Statistics(joint_stats), estimate_plan)
    joint_alternatives = []
    for alternative in joint_result["alternatives"]:
        missing = set().union(*(prerequisites[cid] for cid in alternative["explicit_views"])) - providers.keys()
        if missing:
            failure = {"id": alternative["id"], "query": alternative["query"],
                       "reason": "No certified retained source provider: " + ", ".join(sorted(missing))}
            joint_result["failed_plans"].append(failure)
            joint_result["plan_generation"]["complete"] = False
            query_coverage = joint_result["plan_generation"]["queries"][alternative["query"]]
            query_coverage["complete"] = False
            query_coverage["planning_failures"].append(failure)
            query_coverage["counts"]["priced_plans"] -= 1
            query_coverage["counts"]["multi_view_plans"] -= len(alternative["explicit_views"]) > 1
            continue
        joint_alternatives.append(alternative)
        supported.update(alternative["explicit_views"])
    for cid in list(supported):
        missing = prerequisites[cid] - providers.keys()
        if missing:
            supported.remove(cid)
            vfailures[cid] = "No certified final physical producer for: " + ", ".join(sorted(missing))
    # The original proof objects are immutable here; a shallow top-level copy
    # avoids duplicating thousands of multi-view Usage witnesses in memory.
    scoped = dict(enumeration)
    # Cost coverage never defines the candidate universe. Keep every generated
    # candidate and Usage; lack of a supported read model means unknown gain,
    # not an absent candidate or a deliberate zero-benefit assertion.
    scoped["candidates"] = list(enumeration["candidates"])
    scoped["uses"] = list(enumeration.get("uses", []))
    scoped["candidate_workload"] = list(enumeration.get("candidate_workload", []))
    scoped["estimation_scope"] = {"original_candidates": len(candidates), "priced_candidates": len(supported),
                                  "method": "full_generated_pool_with_partial_cost_coverage",
                                  "candidate_filter_applied": False,
                                  "unknown_benefits_are_not_zero": True,
                                  "filename_note": "supported-enumeration.json is retained for compatibility; its candidate/Usage inventory is the full original pool"}
    scoped["original_workload_summary"] = scoped.pop("workload_summary", {})
    _, _, scope_counts, _, scope_related, _ = inventory(scoped)
    scope_queries = set().union(*scope_related.values()) if scope_related else set()
    scoped["workload_summary"] = {
        "query_variants": len(workload), "enumeration_queries": len(queries),
        "computation_source_instances": len(queries) - len(workload),
        "execution_count": int(sum(scope_counts.values())),
        "executions_with_candidate": int(sum(scope_counts[q] for q in scope_queries)),
        "queries_with_candidate": len(scope_queries), "physical_candidate_count": len(candidates),
        "logical_candidate_count": len({c["logical_definition_key"] for c in scoped["candidates"]}),
        "frequency_policy": "union of associated business query variants; full original candidate inventory",
        "search_work_scope": "original enumeration search remains in query_search"}
    profile = cost_profile_template(scoped, "query_only")
    joint_result["plan_generation"]["enumeration"] = {
        "limits": enumeration["input"].get("limits", {}),
        "candidate_count": len(candidates), "usage_count": len(enumeration.get("uses", [])),
        "multi_view_usage_count": sum(len(use.get("candidate_ids", [])) > 1 for use in enumeration.get("uses", [])),
        "truncated_queries": [q["query"] for q in enumeration.get("query_search", []) if q.get("truncated")]}
    hashes = {"statistics_sha256": hashlib.sha256(Path(statistics_path).read_bytes()).hexdigest(),
              "schema_sha256": hashlib.sha256(Path(schema_path).read_bytes()).hexdigest(),
              "enumeration_sha256": hashlib.sha256(json.dumps(enumeration, sort_keys=True).encode()).hexdigest(),
              "model_source_sha256": hashlib.sha256(Path(__file__).read_bytes()).hexdigest(),
              "local_model_source_sha256": hashlib.sha256(
                  Path(__file__).with_name("estimate_local_index_uses.py").read_bytes()).hexdigest(),
              "joint_model_source_sha256": hashlib.sha256(
                  Path(__file__).with_name("estimate_joint_index_plans.py").read_bytes()).hexdigest(),
              "automatic_pipeline_source_sha256": hashlib.sha256(
                  Path(__file__).with_name("automatic_index_pipeline.py").read_bytes()).hexdigest(),
              "query_rewriter_source_sha256": hashlib.sha256(
                  Path(__file__).with_name("rewrite_index_query.py").read_bytes()).hexdigest(),
              "catalog_guard_source_sha256": hashlib.sha256(
                  Path(__file__).with_name("index_rewrite_catalog_guard.py").read_bytes()).hexdigest(),
              "combination_generator_source_sha256": hashlib.sha256(
                  Path(__file__).with_name("index_query_plan_combinations.py").read_bytes()).hexdigest(),
              "planner_results_sha256": hashlib.sha256(json.dumps(
                  [raw.get("queries", []), raw_whatif.get("queries", []), joint_raw.get("queries", [])], sort_keys=True).encode()).hexdigest()}
    context_id = MODEL + ":" + hashlib.sha256(json.dumps(hashes, sort_keys=True).encode()).hexdigest()[:16]

    def quantity(value, unit, provenance):
        return {"value": str(value), "unit": unit, "evidence": "estimated",
                "context_id": context_id, "provenance": provenance}

    profile.update({"cost_unit": UNIT, "context": {
        "id": context_id, "dataset": "bi_sf1 schema and count statistics",
        "parameter_distribution": "Shared parameterized logical-plan estimate per business variant; observed arrival counts weight query frequency only, not a cost mean over parameter values",
        "resources": "abstract serial logical row operations; no hardware calibration",
        "cost_model": MODEL, "input_fingerprints": hashes}, "conflicts": [],
        "conflict_policy": "separate namespaced physical candidate fields/relations; no mutual exclusions assessed",
        "assumptions": {"storage_additive": True, "independent_additive": False},
        "runtime_validation": runtime_validation(),
        "plan_generation": joint_result["plan_generation"]})
    total_bytes = sum(row['estimated_bytes'] for row in storage_estimates.values())
    profile["budget_bytes"] = int(Fraction(budget_ratio) * total_bytes)
    baseline_components, unpriced_pipeline_queries = {}, {}
    for qid, query in workload.items():
        required_sources = query_source_closure(queries, qid)
        if required_sources:
            reason = ("Read-only producer SELECT work does not establish the cost of original online updates "
                      "and their handoff to the consumer. Complete physical request costs are unknown.")
            unpriced_pipeline_queries[qid] = {'source_ids': required_sources,
                'status': 'needs_full_request_costs', 'baseline_cost': None,
                'reason': reason, 'query_retained_in_workload': True}
            # Keep the business query and its arrival frequency. Unknown is not
            # a zero baseline, and deleting it would overstate workload coverage.
            profile['query_costs'][qid]['baseline'] = {
                'value': None, 'unit': UNIT, 'evidence': None,
                'context_id': context_id, 'provenance': reason}
            continue
        if qid not in query_estimates or any(s not in query_estimates for s in required_sources):
            continue
        consumer = query_estimates[qid]["work"]
        sources = {s: query_estimates[s]["work"] for s in required_sources}
        baseline_components[qid] = {"consumer_work": consumer, "producer_work": sources}
        profile["query_costs"][qid]["baseline"] = quantity(consumer + sum(sources.values()), UNIT,
            "complete producer-free query row-work; no physical producer handoff is assumed")
    profile['unpriced_pipeline_queries'] = copy.deepcopy(unpriced_pipeline_queries)
    for cid in storage_estimates:
        profile["candidate_costs"][cid]["storage"] = quantity(storage_estimates[cid]["estimated_bytes"], "bytes",
            "source cardinality and explicit dense/derived layout; estimates.json candidate_storage." + cid)
    for source, cid in providers.items():
        if source in profile["computation_sources"]:
            profile["computation_sources"][source] = {
                "state": "candidates", "requires": [cid], "evidence": "estimated", "context_id": context_id,
                "provenance": "final pure alias prefix restores catalog key/value columns; existing-edge producer " + cid}
    alternatives = []
    combined_estimates = {**whatif_estimates, **{
        jid: {"work": result["alternative_cost"]} for jid, result in local_estimates.items()}}
    combined_records = {**records, **local_records}
    for jid, result in combined_estimates.items():
        rec, cid = combined_records[jid], combined_records[jid]["candidate_id"]
        if cid not in supported:
            continue
        owner = query_owner(rec["source"], queries)
        oq = queries[owner]
        parents = oq.get("workload_query_ids", []) if oq.get("role") == "computation_source" else [owner]
        for qid in parents:
            if qid not in baseline_components:
                continue
            component = baseline_components[qid]
            if oq.get("role") == "computation_source":
                cost = component["consumer_work"] + result["work"] + sum(
                    w for s, w in component["producer_work"].items() if s != owner)
                method = "replace_one_producer_stage_with_materialized_prefix_and_online_residual"
            elif jid in local_estimates:
                cost = result["work"] + sum(component["producer_work"].values())
                method = "contextual_samebag_local_operator_fragment_replacement"
            else:
                cost, method = result["work"], "replace_business_prefix_and_plan_complete_residual"
            access_evidence = ("contextual original-plan fragment model; no rewritten query was planned; "
                               "same EXTEND+GET_V cost, no fused-access saving") if jid in local_estimates else (
                                   "actual rebound/planned residual; synthetic tuple scan/key-fetch proxy")
            profile["query_costs"][qid]["alternatives"].append({
                "id": jid + ":" + qid, "requires": [cid],
                "explicit_views": [cid], "read_use_count": 1,
                "cost": quantity(cost, UNIT, method + "; " + access_evidence)})
            alternatives.append({"query": qid, "candidate": cid, "job": jid, "method": method, "cost": cost,
                                 "explicit_views": [cid], "read_use_count": 1,
                                 "baseline": component["consumer_work"] + sum(component["producer_work"].values())})
    for alternative in joint_alternatives:
        qid = alternative["query"]
        if qid not in baseline_components:
            continue
        row = {key: alternative[key] for key in ("id", "requires", "explicit_views", "read_use_count",
                                                "component_query_ids", "semantic_check", "cost_scope", "evidence")}
        row["cost"] = quantity(alternative["cost"], UNIT, alternative["provenance"])
        profile["query_costs"][qid]["alternatives"].append(row)
        alternatives.append(alternative)
    benefit_priced = {cid for costs in profile['query_costs'].values()
                      for alternative in costs['alternatives'] for cid in alternative['requires']}
    coverage = candidate_cost_coverage(enumeration, candidates, storage_estimates, benefit_priced,
        profile['query_costs'], joint_prepared, failures, vfailures, local_rejections, access_failures,
        unpriced_pipeline_queries)
    profile['full_pool_coverage'] = coverage
    for cid, reasons in coverage['unknown_read_cost_reasons'].items():
        profile['candidate_costs'][cid]['read_cost_status'] = 'unknown_no_complete_alternative'
        profile['candidate_costs'][cid]['unknown_read_cost_reasons'] = reasons
        # cost_profile_template already leaves this false; make the invariant
        # explicit so consumers cannot mistake unpriced candidates for zeros.
        profile['candidate_costs'][cid]['no_read_benefit'] = False
    rejected = [{'id': cid, 'kind': candidates[cid]['kind'],
                 'reason': '; '.join(dict.fromkeys(row['reason'] for row in reasons)),
                 'unknown_reasons': reasons,
                 'local_rejection_details': sorted(local_rejections.get(cid, []))}
                for cid, reasons in coverage['unknown_read_cost_reasons'].items()]
    scoped['estimation_scope'].update(priced_candidates=len(benefit_priced),
                                     retained_estimation_candidates=len(candidates),
                                     supported_storage_candidates=len(storage_estimates),
                                     unpriced_pipeline_queries=sorted(unpriced_pipeline_queries))
    scoped['full_pool_coverage'] = coverage
    report = {
        "model": MODEL, "cost_unit": UNIT, "objective_unit": UNIT + "/second",
        "runtime_validation": runtime_validation(),
        "original_candidates": len(candidates),
        "priced_candidates": len(benefit_priced),
        "retained_estimation_candidates": len(candidates), "unpriced_candidates": rejected,
        "supported_storage_candidates": len(storage_estimates),
        "available_estimation_access_candidates": len(supported),
        "full_pool_coverage": coverage,
        "unpriced_benefit_candidates": sorted(set(candidates) - benefit_priced),
        "space_estimated_candidates": len(storage_estimates),
        "complete_alternative_priced_candidates": len(benefit_priced),
        "business_queries": len(workload), "computation_sources": len(queries) - len(workload),
        "baseline_plans_ok": sum(planned.get("baseline:" + q, {}).get("ok", False) for q in queries),
        "candidate_source_plans_ok": sum(planned.get("candidate:" + c, {}).get("ok", False) for c in candidates),
        "whatif_plans_ok": len(whatif_estimates), "full_query_alternatives": len(alternatives),
        "prefix_priced_candidates": len({records[j]["candidate_id"] for j in whatif_estimates} & benefit_priced),
        "local_priced_candidates": len({r["candidate_id"] for r in local_records.values()} & benefit_priced),
        "local_priced_uses": len({a['job'] for a in alternatives if a.get('job') in local_estimates}),
        "local_estimated_uses": len(local_estimates),
        "positive_benefit_candidates": len({cid for a in alternatives if a["cost"] < a["baseline"]
                                             for cid in a["explicit_views"]}),
        "multi_view_plans": sum(len(a["explicit_views"]) > 1 for a in alternatives),
        "positive_multi_view_plans": sum(len(a["explicit_views"]) > 1 and a["cost"] < a["baseline"] for a in alternatives),
        "max_views_in_plan": max((len(a["explicit_views"]) for a in alternatives), default=0),
        "plan_generation": joint_result["plan_generation"],
        "joint_job_records": joint_prepared["job_records"], "joint_component_estimates": joint_result["component_estimates"],
        "joint_component_errors": joint_result["component_errors"], "joint_failed_plans": joint_result["failed_plans"],
        "hypothetical_access_failures": access_failures,
        "supported_storage_bytes": total_bytes, "budget_ratio": str(budget_ratio), "producer_candidates": providers,
        "baseline_components": baseline_components, "query_estimates": query_estimates,
        "unpriced_pipeline_queries": unpriced_pipeline_queries,
        "candidate_estimates": candidate_estimates, "candidate_storage": storage_estimates,
        "whatif_estimates": whatif_estimates, "whatif_jobs": records, "alternatives": alternatives, "failures": failures,
        "local_estimates": local_estimates, "local_use_records": local_records,
        "assumptions": [
            RUNTIME_WARNING,
            "Frequency is business executions / complete arrival window; no service lifetime.",
            "All generated candidates and Usage witnesses remain in the cost profile inventory. Unknown read costs are explicit missing data, never a zero-benefit model or a measured-candidate allowlist.",
            "Costs come from one shared parameterized logical plan per business variant, not an arrival-weighted average over parameter-specific measured or estimated plans.",
            "Build and maintenance are excluded, not measured as zero.",
            "Queries with declared producer sources remain in the workload with an unknown baseline and no selectable alternatives. Read-only producer SELECT work is not a complete physical request cost.",
            "Producer source/cardinality/storage estimates remain available as diagnostics; producer-local, consumer-local, consumer-prefix and joint alternatives cannot bypass the missing full-request cost contract.",
            "Each alternative is a complete business query; alternatives compete, never add benefits.",
            "A complete alternative may read multiple views. Its changed components are jointly rewritten and replanned; singleton savings are never summed.",
            "Same-part combinations require an enumerator-proved multi-view Usage; cross-part composition preserves clause order, outputs, grouping, OPTIONAL semantics and residual queries.",
            "The optimality certificate concerns only successfully costed supplied plans; omitted or truncated joint rewrites have no claimed global upper bound.",
            "Synthetic row/reference metadata models tuple scan and graph-key fetch, not measured physical carrier access.",
            "Dense vertex/edge fields allocate over the entire typed target domain, not just nonempty groups.",
            "Derived storage uses estimated source rows; only unique/grouped results get graph-key domain caps.",
            "Width/NULL/presence/overhead are explicit estimates without allocator or access-structure calibration.",
            "KNOWS WSHORTEST uses origins*(V+2E)*ceil(log2(V+1)); raw walk-count outliers are retained as evidence.",
            "Other selectivities and unknown scalar group NDVs retain planner estimates; no runtime guarantee.",
            "Only certified single-edge, both-key local projections receive contextual fragment costs; no unimplemented fused-read saving is assumed. Other local benefits remain unknown, not zero.",
            "A fixed certified existing-edge provider restricts dependency choices; alternative providers are not searched.",
            "Producer dependencies are retained for the whole selected configuration, including producers needed only to construct a consumer materialization. This conservative retained-provider model is not the minimum runtime-only storage configuration.",
            "Uniform per-label synthetic-reference counts are used where materialized key-label proportions are unknown."
        ],
        "validation": {"executes_database_queries": False, "changes_database": False,
                       "actual_latency_measured": False, "per_candidate_equivalence_executed": False}}
    dump(directory / "supported-enumeration.json", scoped)
    dump(directory / "cost-profile.json", profile)
    dump(directory / "estimates.json", report)
    return scoped, profile, report


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--enumeration", required=True)
    parser.add_argument("--schema", required=True)
    parser.add_argument("--statistics", required=True)
    parser.add_argument("--probe", default="build/examples/cpp/estimate_index_queries")
    parser.add_argument("--output-dir", required=True)
    parser.add_argument("--budget-ratio", default="0.1")
    parser.add_argument("--timeout-seconds", type=int, default=300)
    parser.add_argument("--reuse-probe", action="store_true")
    parser.add_argument("--max-views", type=int, default=3)
    parser.add_argument("--max-plans", type=int, default=256, help="accepted joint planning proposals per business query")
    parser.add_argument("--max-combinations", type=int, default=8192)
    parser.add_argument("--enumeration-engine", default="build/examples/cpp/enumerate_bi_history")
    parser.add_argument("--keep-enumeration", action="store_true",
                        help="do not refresh older exports; unsupported joint rewrites remain explicitly unpriced")
    args = parser.parse_args(argv)
    if min(args.max_views, args.max_plans, args.max_combinations) < 0:
        parser.error("joint planning work limits must be nonnegative")
    ratio = Fraction(args.budget_ratio)
    if not 0 <= ratio <= 1:
        parser.error("budget ratio must be in [0,1]")
    print("WARNING: " + RUNTIME_WARNING, file=sys.stderr)
    enumeration = json.loads(Path(args.enumeration).read_text())
    if not args.keep_enumeration:
        enumeration = refresh_enumeration(enumeration, args.enumeration_engine, args.output_dir,
                                         args.max_views, args.reuse_probe)
    _, _, report = estimate(enumeration, args.schema, args.statistics, args.probe,
                            args.output_dir, ratio, args.timeout_seconds, args.reuse_probe,
                            args.max_views, args.max_plans, args.max_combinations)
    print(json.dumps({k: report[k] for k in (
        "cost_unit", "objective_unit", "runtime_validation",
        "original_candidates", "priced_candidates", "baseline_plans_ok", "candidate_source_plans_ok",
        "whatif_plans_ok", "full_query_alternatives", "multi_view_plans", "positive_multi_view_plans",
        "max_views_in_plan", "supported_storage_bytes", "producer_candidates")}, indent=2))


if __name__ == "__main__":
    main()
