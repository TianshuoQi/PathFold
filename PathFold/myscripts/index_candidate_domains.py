"""Restrict proved row-count summaries to declared relationship demand domains.

This pass consumes enumerator output, never a hand-written index catalog. It
adds build proposals and explicit read obligations, not fabricated Usage proofs.
In particular an undirected demand edge requires both statistics orientations;
one directed property lookup cannot replace the original undirected match.
"""
import copy
import hashlib
import json

if __package__:
    from .rewrite_index_query import decode, ident, query_stages, signature, tokens
else:
    from rewrite_index_query import decode, ident, query_stages, signature, tokens


RULE = "relationship_demand_domain_v1"


def _json(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def _source(candidate):
    """Accept only a flat mandatory source with row-count-equivalent outputs."""
    if (candidate.get("kind") != 1 or len(candidate.get("keys", [])) != 2
            or candidate.get("storage", {}).get("kind") != "derived_edge"):
        return None
    sql = candidate.get("source_query", "").strip().rstrip(";")
    ts = tokens(sql)
    if (any(t["kind"] == "parameter" for t in ts)
            or any(a["text"] == "{" and b["text"] == "}" for a, b in zip(ts, ts[1:]))):
        return None
    stages = query_stages(sql)
    if len(stages) != 1 or stages[0]["keyword"] != "RETURN" or stages[0]["distinct"]:
        return None
    stage = stages[0]
    body = sql[:stage["projection"]].strip()
    if not body or sql[stage["tail"]:].strip():
        return None
    if any(t["depth"] == 0 and t["text"].upper() in
           {"OPTIONAL", "WITH", "UNWIND", "CALL", "UNION"} for t in tokens(body)):
        return None
    nodes = {n["binding"]: n for n in candidate.get("nodes", [])}
    keys = candidate["keys"]
    if len(set(keys)) != 2 or any(k not in nodes or not nodes[k].get("labels") for k in keys):
        return None
    items = stage["items"]
    if (len(items) != 2 + len(candidate.get("columns", [])) or len(items) <= 2
            or any(column.get("type") != "INT64" for column in candidate.get("columns", []))):
        return None
    if any(signature(items[i]["expression"]) != signature(ident(k)) for i, k in enumerate(keys)):
        return None
    aliases = {signature("COUNT(*)"), signature("SUM(1)")}
    aliases.update(signature("COUNT(" + ident(n) + ")") for n in nodes)
    if any(signature(item["expression"]) not in aliases for item in items[2:]):
        return None
    # Every variable whose COUNT is aliased below must actually be introduced
    # by this mandatory source. Metadata alone does not establish non-NULLness.
    names = {decode(t["text"]) for t in tokens(body) if t["kind"] in {"word", "quoted"}}
    if any(n not in names for n in nodes):
        return None
    return body, nodes


def _relationship_types(body):
    ts, result = tokens(body), set()
    for index, token in enumerate(ts):
        if token["text"] != "[" or not index or ts[index - 1]["text"] != "-":
            continue
        depth = token["depth"] + 1
        for position in range(index + 1, len(ts) - 1):
            current = ts[position]
            if current["depth"] < depth:
                break
            if current["depth"] == depth and current["text"] in {":", "|"}:
                result.add(decode(ts[position + 1]["text"]))
    return result


def _parts(enumeration):
    result = {}
    for ref, part in enumeration.get("query_parts", {}).items():
        try:
            prefix, ordinal = ref.rsplit("/", 1)
            result.setdefault(prefix, {})[int(ordinal)] = (ref, part)
        except (ValueError, TypeError):
            continue
    return result


def _unique_relationship(enumeration, relationship):
    return any(c.get("unique_endpoints") and relationship in c.get("types", [])
               for c in enumeration.get("input", {}).get("constraints", {}).get("relationships", []))


def _domains(enumeration, parts, use, read, candidate, nodes):
    ref = use.get("query_part_ref", use.get("source", ""))
    try:
        prefix, ordinal = ref.rsplit("/", 1)
        ordinal = int(ordinal)
    except (ValueError, TypeError):
        return
    scopes = parts.get(prefix, {})
    if ordinal not in scopes:
        return
    bindings = read.get("bindings", {})
    query_keys = {}
    for bound, local in bindings.items():
        if local in candidate["keys"]:
            if local in query_keys:
                return  # Ambiguous key bindings require a separate equality proof.
            query_keys[local] = bound
    if set(query_keys) != set(candidate["keys"]):
        return
    for origin in sorted(scopes):
        if origin > ordinal:
            continue
        origin_ref, part = scopes[origin]
        for index, relation in enumerate(part.get("relationships", [])):
            if relation.get("recursive") or relation.get("lower_bound", 1) != 1 or relation.get("upper_bound", 1) != 1:
                continue
            types = relation.get("types", [])
            if len(types) != 1 or not _unique_relationship(enumeration, types[0]):
                continue
            if not any(not clause.get("optional") and index in clause.get("relationships", [])
                       for clause in part.get("clauses", [])):
                continue
            try:
                a = part["nodes"][relation["source"]]["binding"]
                b = part["nodes"][relation["destination"]]["binding"]
            except (KeyError, IndexError, TypeError):
                continue
            if a == b or {a, b} != set(query_keys.values()):
                continue
            live = {a, b, relation.get("binding", "")}
            if not all(position in scopes and live <= set(scopes[position][1].get("input_bindings", []))
                       for position in range(origin + 1, ordinal + 1)):
                continue
            if origin == ordinal and index in read.get("covered_relationships", []):
                continue  # The demand carrier must be outside the summarized body.
            carrier_type = types[0]
            for carrier in enumeration.get("input", {}).get("carriers", []):
                if (carrier.get("kind") != "edge" or carrier.get("relationship_type") != carrier_type
                        or not carrier.get("unique_key") or not carrier.get("preserves_group_presence")
                        or not carrier.get("preserves_null")):
                    continue
                first, second = candidate["keys"]
                if not set(nodes[first]["labels"]) <= set(carrier.get("source_labels", [])):
                    continue
                if not set(nodes[second]["labels"]) <= set(carrier.get("destination_labels", [])):
                    continue
                yield carrier, {
                    "query_part_ref": ref, "origin_query_part_ref": origin_ref,
                    "original_use_source": use.get("source", ref),
                    "original_candidate_id": candidate["id"],
                    "carrier_binding": relation["binding"], "carrier_type": carrier_type,
                    "query_key_bindings": [query_keys[k] for k in candidate["keys"]],
                    "demand_endpoint_bindings": [a, b],
                    "undirected": not relation.get("directed", True),
                    "unique_endpoints": True,
                    "constraint_basis": "declared input.constraints.relationships unique_endpoints contract",
                    "proof": "mandatory demand edge, outside summary, with both endpoints and edge retained through every projection",
                }


def _statistic_sets(candidate, nodes, limit):
    total = {"expression": "COUNT(*)", "kind": "row_count", "type": "INT64"}
    yield [total]
    partitions = []
    for binding, node in sorted(nodes.items()):
        if binding in candidate["keys"]:
            continue
        labels = sorted(set(node.get("labels", [])))
        # Typed graph nodes inhabit exactly one table. The first partition is
        # recoverable as total minus the others, so do not store redundant sums.
        for label in labels[1:]:
            partitions.append({"expression": "SUM(CASE WHEN label(" + ident(binding) + ") = '" +
                               label.replace("'", "''") + "' THEN 1 ELSE 0 END)",
                               "kind": "typed_label_count", "binding": binding,
                               "label": label, "exhaustive_labels": labels, "type": "INT64"})
    # Each useful pair is independently budgetable. Also offer a fused tuple
    # when several independent type statistics fit the declared column budget.
    if limit >= 2:
        for stat in partitions:
            yield [total, stat]
    if len(partitions) > 1 and len(partitions) + 1 <= limit:
        yield [total] + partitions


def _proposal(candidate, body, nodes, carrier, statistics, physical_keys):
    def node(binding):
        return "(" + ident(binding) + "".join(":" + ident(label) for label in sorted(nodes[binding]["labels"])) + ")"
    domain = "MATCH " + node(physical_keys[0]) + "-[:" + ident(carrier["relationship_type"]) + "]->" + node(physical_keys[1])
    source = domain + "\nWITH " + ", ".join(ident(k) for k in physical_keys) + "\n" + body
    source += "\nRETURN " + ", ".join([ident(k) + " AS key_" + str(i) for i, k in enumerate(physical_keys)] +
                                         [s["expression"] + " AS value_" + str(i) for i, s in enumerate(statistics)])
    key = RULE + ":" + _json({"source": signature(source), "keys": physical_keys,
                                "carrier": {"kind": "edge", "relationship_type": carrier["relationship_type"]}})
    columns = [{"kind": 1 if s["kind"] == "row_count" else 3, "type": s["type"],
                "structural_key": RULE + ":" + _json(signature(s["expression"]))} for s in statistics]
    for column, statistic in zip(columns, statistics):
        if statistic["kind"] != "typed_label_count":
            continue
        binding, label = statistic["binding"], statistic["label"]
        variable = {"kind": 1, "binding": binding, "name": "", "children": [],
                    "cypher": ident(binding), "type": "NODE", "nullable": False}
        function = {"kind": 4, "binding": "", "name": "LABEL", "children": [variable],
                    "cypher": "label(" + ident(binding) + ")", "type": "STRING", "nullable": False}
        literal = {"kind": 0, "binding": "", "name": label, "children": [],
                   "cypher": "'" + label.replace("'", "''") + "'", "type": "STRING", "nullable": False}
        condition = {"kind": 4, "binding": "", "name": "=", "children": [function, literal],
                     "cypher": function["cypher"] + " = " + literal["cypher"], "type": "BOOL", "nullable": False}
        operands = [{"kind": 0, "binding": "", "name": str(v), "children": [],
                     "cypher": str(v), "type": "INT64", "nullable": False} for v in (1, 0)]
        column["expression"] = {"kind": 4, "binding": "", "name": "CASE", "children": [condition] + operands,
                                "cypher": statistic["expression"][4:-1], "type": "INT64", "nullable": False}
    aliases = [{"expression": expression, "column": 0,
                "proof": "row-count identity on a flat mandatory non-NULL match domain"}
               for expression in ["COUNT(*)", "SUM(1)"] + ["COUNT(" + ident(n) + ")" for n in sorted(nodes)]]
    return {
        "id": "I-" + hashlib.sha256(key.encode()).hexdigest()[:16],
        "definition_key": key, "logical_definition_key": key,
        "kind": 1, "keys": list(physical_keys), "nodes": copy.deepcopy(candidate["nodes"]),
        "predicates": copy.deepcopy(candidate.get("predicates", [])), "columns": columns,
        "source_query": source,
        "storage": {**copy.deepcopy(carrier), "covers_all_keys": False},
        "aggregate_aliases": aliases,
        "derivation": {"rule": RULE, "base_candidate_ids": [], "demand_evidence": [],
                       "physical_key_order": list(physical_keys), "statistics": copy.deepcopy(statistics),
                       "required_constraints": [{"kind": "relationship_unique_endpoints", "types": [carrier["relationship_type"]]}],
                       "zero_groups": "absent source groups leave presence=false; COUNT reads must recover 0",
                       "read_status": "requires_domain_and_orientation_read_proof"},
        "validation": {"parameter_independence": "no_runtime_parameters",
                       "semantic_proof": "rule_checked_under_declared_contracts",
                       "source_binding": "pending", "execution_equivalence": "not_checked_per_candidate",
                       "performance": "not_measured"},
    }


def enrich_demand_domains(enumeration):
    """Return an enriched enumeration without mutating input or adding uses.

    COUNT/SUM(1) sufficient statistics and typed-label conditional counts are
    restricted to declared unique relationship carriers. Existing read proofs
    establish demand, but are not copied onto the stronger physical layouts.
    """
    out = dict(enumeration)
    out["candidates"] = list(enumeration.get("candidates", []))
    parts = _parts(enumeration)
    original = {c["id"]: c for c in enumeration.get("candidates", [])}
    generated = {}
    obligations = {}
    limit = max(1, int(enumeration.get("input", {}).get("limits", {}).get("columns", 4)))
    for use in enumeration.get("uses", []):
        if len(use.get("candidate_ids", [])) != len(use.get("reads", [])):
            continue  # A non-positional association needs an explicit read map.
        for read_index, (candidate_id, read) in enumerate(zip(use.get("candidate_ids", []), use.get("reads", []))):
            candidate = original.get(candidate_id)
            if not candidate or candidate.get("derivation", {}).get("rule") == RULE:
                continue
            parsed = _source(candidate)
            if parsed is None:
                continue
            body, nodes = parsed
            for carrier, evidence in _domains(enumeration, parts, use, read, candidate, nodes):
                # Splitting the domain edge into a preceding MATCH must not
                # remove a same-clause relationship-isomorphism inequality.
                # Without a disjointness proof, overlapping relation types
                # (including a source that already contains this carrier) stop.
                if carrier["relationship_type"] in _relationship_types(body):
                    continue
                for statistics in _statistic_sets(candidate, nodes, limit):
                    ids = []
                    for physical_keys in (candidate["keys"], list(reversed(candidate["keys"]))):
                        # Reversal is only possible if the declared physical
                        # carrier accepts both endpoint types in that order.
                        if not set(nodes[physical_keys[0]]["labels"]) <= set(carrier.get("source_labels", [])):
                            continue
                        if not set(nodes[physical_keys[1]]["labels"]) <= set(carrier.get("destination_labels", [])):
                            continue
                        proposal = _proposal(candidate, body, nodes, carrier, statistics, physical_keys)
                        item = generated.setdefault(proposal["id"], proposal)
                        derivation = item["derivation"]
                        if candidate_id not in derivation["base_candidate_ids"]:
                            derivation["base_candidate_ids"].append(candidate_id)
                        if evidence not in derivation["demand_evidence"]:
                            derivation["demand_evidence"].append(evidence)
                        ids.append(proposal["id"])
                    obligation = {**evidence, "candidate_ids": ids, "original_read_index": read_index,
                                  "forward_candidate_id": ids[0] if ids else None,
                                  "reverse_candidate_id": ids[1] if len(ids) == 2 else None,
                                  "forward_when": "START_NODE(" + ident(evidence["carrier_binding"]) + ")=" + ident(evidence["query_key_bindings"][0]),
                                  "statistics": statistics,
                                  "status": "unproved_read_plan; not an enumerator use",
                                  "required_read_protocol": "Retain the original demand edge. Select the forward/reverse statistic using START_NODE(carrier) and END_NODE(carrier); absent presence recovers zero. Preserve original aggregate grouping/multiplicity."}
                    obligations[_json(obligation)] = obligation
    existing = set(original)
    for identifier, candidate in sorted(generated.items()):
        candidate["derivation"]["base_candidate_ids"].sort()
        candidate["derivation"]["demand_evidence"].sort(key=_json)
        if identifier not in existing:
            out["candidates"].append(candidate)
    out["domain_read_obligations"] = [obligations[k] for k in sorted(obligations)]
    out["demand_domain_enrichment"] = {"rule": RULE, "new_candidates": len(set(generated) - existing),
                                       "read_plans_added": 0, "existing_uses_unchanged": True,
                                       "candidate_ids": sorted(generated)}
    return out
