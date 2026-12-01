"""Bind execution parameters after shared candidate and rewrite generation.

The expanded enumeration is a cost-accounting artifact, never candidate input.
Physical definitions are retained once; distinct parameter instances retain
their observed arrivals rather than inheriting a template-average runtime.
"""
import copy
import hashlib
import json

if __package__:
    from .enumerate_bi_history import cypher_tokens, parameter_name, parameter_value, typed_literal
else:
    from enumerate_bi_history import cypher_tokens, parameter_name, parameter_value, typed_literal


def digest(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(",", ":"),
                                     allow_nan=False).encode()).hexdigest()


def bind_query_parameters(text, spec, parameters):
    """Token-aware typed binding; literals/comments and fixed bounds are intact."""
    types = spec.get("parameter_types", {})
    rendered = []
    for kind, token in cypher_tokens(text):
        if kind == "parameter":
            name = parameter_name(token)
            if name not in types or name not in parameters:
                raise ValueError("Missing declared runtime parameter: " + name)
            token = typed_literal(parameter_value(spec, name, parameters[name]), types[name])
        rendered.append(token)
    return "".join(rendered)


def parameter_spec(query, template, manifest):
    spec = copy.deepcopy(manifest.get("templates", {}).get(template, {}))
    types = query.get("parameter_types", {})
    if spec and spec.get("parameter_types", {}) != types:
        raise ValueError("Manifest parameter types differ from enumerated template: " + template)
    expected = query.get("source_versions", {}).get(template)
    if expected and spec and spec.get("sha256") != expected:
        raise ValueError("Manifest source version differs from enumeration: " + template)
    spec["parameter_types"] = types
    # Prepared queries can explicitly carry units without a BI manifest.
    if query.get("parameter_units"):
        spec["parameter_units"] = query["parameter_units"]
    return spec


def expand_execution_workload(enumeration, manifest=None):
    """Group repeated arrivals, bind business queries, expand use associations.

    Every execution bucket contributes exactly once to the same original time
    denominator. Compact use associations point back to shared proofs; the
    original shared enumeration remains the sole source of rewrite proofs.
    """
    manifest = manifest or {}
    out = dict(enumeration)
    out["input"] = dict(enumeration["input"])
    metadata = copy.deepcopy(enumeration["input"].get("history_metadata", {}))
    metadata.update(candidate_generation_allowed=False, parameter_mode="specialized",
                    specialization_purpose="execution_cost_accounting_only")
    out["input"]["history_metadata"] = metadata
    out["input"]["candidate_generation_allowed"] = False
    out["input"]["queries"] = []
    mapping, instances, totals = {}, {}, {}
    for query in enumeration["input"]["queries"]:
        if query.get("role") == "computation_source":
            continue
        qid = query["id"]
        groups = {}
        for execution in query.get("executions", []):
            params = execution.get("parameters", {})
            template = execution.get("template") or next(iter(query.get("templates", [qid])))
            key = digest([template, params])
            group = groups.setdefault(key, {"template": template, "parameters": params,
                                           "count": 0, "records": 0, "windows": {}})
            count = execution["count"]
            if isinstance(count, bool) or not isinstance(count, int) or count <= 0:
                raise ValueError("Execution counts must be positive integers")
            group["count"] += count
            group["records"] += execution.get("records", 1)
            window = execution.get("window_start")
            if window is not None:
                group["windows"][window] = group["windows"].get(window, 0) + count
        mapping[qid] = []
        for key, group in sorted(groups.items()):
            iid = qid + "-params-" + key[:16]
            if iid in instances:
                raise ValueError("Execution identity collision")
            spec = parameter_spec(query, group["template"], manifest)
            row = {k: copy.deepcopy(v) for k, v in query.items()
                   if k not in {"executions", "arrival_windows", "cypher"}}
            row.update(id=iid, cypher=bind_query_parameters(query["cypher"], spec, group["parameters"]),
                       shared_query_id=qid, shared_query_sha256=hashlib.sha256(query["cypher"].encode()).hexdigest(),
                       template_id=group["template"], parameters=copy.deepcopy(group["parameters"]),
                       parameter_sha256=digest([query.get("parameter_types", {}), group["parameters"]]),
                       parameter_spec=spec, parameter_mode="specialized", candidate_generation_allowed=False)
            row["executions"] = [{"id": iid, "template": group["template"],
                                   "parameters": group["parameters"], "count": group["count"],
                                   "records": group["records"]}]
            row["arrival_windows"] = [{"window_start": window, "executions": count}
                                      for window, count in sorted(group["windows"].items())]
            out["input"]["queries"].append(row)
            instances[iid] = row
            mapping[qid].append(iid)
            totals[group["template"]] = totals.get(group["template"], 0) + group["count"]
    for query in enumeration["input"]["queries"]:
        if query.get("role") != "computation_source":
            continue
        source = dict(query)
        source["workload_query_ids"] = [iid for owner in query.get("workload_query_ids", [])
                                        for iid in mapping.get(owner, [])]
        out["input"]["queries"].append(source)
    out["uses"] = []
    for index, use in enumerate(enumeration.get("uses", [])):
        owner = use["source"].rsplit("/", 2)[0]
        for iid in mapping.get(owner, [owner]):
            row = {k: use[k] for k in ("definitions", "candidate_ids", "requires_computation_sources", "scope") if k in use}
            row.update(source=iid + use["source"][len(owner):], shared_use_index=index,
                       shared_source=use["source"])
            out["uses"].append(row)
    for field in ("candidate_workload", "query_parts", "coverage", "query_search", "workload_summary"):
        out.pop(field, None)
    out["execution_expansion"] = {"shared_business_queries": len(mapping), "parameter_instances": len(instances),
                                  "arrivals_by_template": totals, "arrivals": sum(totals.values()),
                                  "candidate_definitions_unchanged": True,
                                  "usage_scope": "Cost associations only; shared_use_index refers to original rewrite proof"}
    return out, mapping


def schedule_instances(execution_enumeration, prefixes=(), max_parameters_per_template=None):
    """Deterministic pilot selection; unrequested instances remain in workload.

    A cap chooses parameter hashes independent of measured speed or selectivity.
    It is a measurement budget, not permission to extrapolate their savings.
    """
    groups = {}
    for query in execution_enumeration["input"]["queries"]:
        if query.get("role") == "computation_source":
            continue
        if prefixes and not any(query["shared_query_id"].startswith(p) for p in prefixes):
            continue
        groups.setdefault(query["template_id"], []).append(query)
    selected = []
    for template in sorted(groups):
        rows = sorted(groups[template], key=lambda q: (q["parameter_sha256"], q["id"]))
        selected.extend(rows[:max_parameters_per_template])
    return selected
