"""Restricted local operator replacement estimates, never a rewrite proof.

Only an enumerator-proved, mandatory one-edge projection retaining both graph
keys is supported. A unique GET_V(EXTEND(input)) fragment is replaced while its
input and output multiplicities remain unchanged. Aggregate/existence/optional
rewrites require more complete planning and deliberately return unsupported.
"""

import re


_NAME = r"[A-Za-z_][A-Za-z_0-9]*"
_NODE = r"\(`(" + _NAME + r")`((?::`" + _NAME + r"`)+)\)"
_EDGE = re.compile(r"^MATCH\s+" + _NODE + r"-\[`(" + _NAME + r")`:((?:`" + _NAME +
                   r"`)(?:\|`" + _NAME + r"`)*)\]->" + _NODE + r"\s+RETURN\s+(.+?)\s*;?\s*$")


def _walk(node, path=()):
    yield path, node
    for index, child in enumerate(node.get("children", [])):
        yield from _walk(child, path + (index,))


def estimate_local_use(candidate, use, baseline_probe, *, estimate_subtree, query_part_count=None):
    """Return one complete consumer-query alternative or explicit unsupported.

    ``estimate_subtree(node)`` must use the same owner-query context and row-work
    model for all three requested fragments, returning integer ``work``/``rows``.
    Producer pipeline costs remain the caller's responsibility; this function
    replaces only consumer work and does not inspect global candidate costs.
    """
    def reject(reason):
        return {"status": "unsupported", "reason": reason}

    if use.get("scope") != "local" or candidate.get("kind") != 0:
        return reject("Only local Projection candidates preserve this fragment's row multiplicities")
    if query_part_count != 1 or not use.get("source", "").endswith("/0/0"):
        return reject("Exactly one bound QueryPart is required to exclude stage/alias ambiguity")
    if (len(use.get("reads", [])) != 1 or len(use.get("candidate_ids", [])) != 1 or
            use["candidate_ids"][0] != candidate.get("id")):
        return reject("Exactly one matching candidate read is required")
    read = use["reads"][0]
    if (read.get("optional") or read.get("match_predicates") or read.get("null_bindings") or
            read.get("no_match_projections") or use.get("recoveries") or
            candidate.get("predicates") or candidate.get("columns")):
        return reject("Optional, filtered, scalar-column or recovery reads need a complete rewrite plan")
    if len(read.get("covered_relationships", [])) != 1:
        return reject("Only a single nonrecursive relationship is supported")
    if (len(candidate.get("nodes", [])) != 2 or len(candidate.get("keys", [])) != 2 or
            set(candidate["keys"]) != {x["binding"] for x in candidate["nodes"]}):
        return reject("Both endpoint graph identities must be retained as keys")
    if (candidate.get("validation", {}).get("semantic_proof") != "rule_checked_under_declared_contracts" or
            candidate.get("validation", {}).get("source_binding") != "passed"):
        return reject("Enumerator semantic and source-binding evidence is required")
    if candidate.get("storage", {}).get("kind") != "derived_edge":
        return reject("This read-cost proxy only models a derived endpoint relation")
    match = _EDGE.fullmatch(candidate.get("source_query", "").strip())
    if not match:
        return reject("Source is not the supported unfiltered directed one-edge projection")
    source, source_labels, edge, types, destination, destination_labels, projection = match.groups()
    expected_projection = ", ".join(f"`{key}` AS key_{index}" for index, key in enumerate(candidate["keys"]))
    if projection.rstrip("; ") != expected_projection:
        return reject("Source projection does not exactly retain the graph keys")
    relation_types = set(re.findall(r"`(" + _NAME + r")`", types))
    labels = {row["binding"]: set(row["labels"]) for row in candidate["nodes"]}
    if (set(re.findall(r"`(" + _NAME + r")`", source_labels)) != labels.get(source) or
            set(re.findall(r"`(" + _NAME + r")`", destination_labels)) != labels.get(destination)):
        return reject("Source node type declarations disagree with candidate metadata")
    inverse = {}
    for original, canonical in read.get("bindings", {}).items():
        if canonical in inverse:
            return reject("Ambiguous read binding")
        inverse[canonical] = original
    aliases = use.get("aliases", {})
    if any(inverse.get(key) not in aliases for key in (source, destination)):
        return reject("Anonymous or missing endpoint alias cannot identify a plan fragment")
    src, dst = aliases[inverse[source]], aliases[inverse[destination]]
    if src == dst or not re.fullmatch(_NAME, src) or not re.fullmatch(_NAME, dst):
        return reject("Distinct simple endpoint aliases are required")
    if inverse.get(edge) in aliases:
        return reject("Named relationship bindings need explicit relationship-value preservation")
    if not set(read["covered_relationships"]).isdisjoint(use.get("remaining_relationships", [])):
        return reject("Covered and remaining relationship identities overlap")
    # Printed optimizer expressions omit relationship identity. If another edge
    # could have the same signature, textual uniqueness cannot establish scope.
    for pattern in use.get("remaining_pattern", []):
        if inverse[source] in pattern and inverse[destination] in pattern and any(t in pattern for t in relation_types):
            return reject("Remaining relationship could share the same printed endpoint/type signature")
    if not baseline_probe.get("ok") or "operators" not in baseline_probe:
        return reject("Baseline logical plan is unavailable")

    def corresponds(expression):
        text = re.sub(r" Cardinality: \d+$", "", expression)
        for left, right in ((src + "-", "->" + dst), (dst + "<-", "-" + src)):
            if text.startswith(left) and text.endswith(right):
                actual = text[len(left):-len(right)].strip(",").split(",")
                return set(actual) == relation_types
        return False

    matches = []
    for path, node in _walk(baseline_probe["operators"]):
        if node.get("type") != "GET_V" or len(node.get("children", [])) != 1:
            continue
        extend = node["children"][0]
        if (extend.get("type") == "EXTEND" and len(extend.get("children", [])) == 1 and
                corresponds(extend.get("expressions", ""))):
            matches.append((path, node, extend["children"][0]))
    if len(matches) != 1:
        return reject("Covered relationship must identify exactly one contiguous GET_V/EXTEND fragment")
    path, subtree, preserved_input = matches[0]
    try:
        whole = estimate_subtree(baseline_probe["operators"])
        old = estimate_subtree(subtree)
        expanded = estimate_subtree(subtree["children"][0])
        entry = estimate_subtree(preserved_input)
        values = [x[k] for x in (whole, old, expanded, entry) for k in ("work", "rows")]
        if any(isinstance(v, bool) or not isinstance(v, int) or v < 0 for v in values):
            return reject("Row-work callback must return nonnegative integer rows and work")
        if old["rows"] != expanded["rows"]:
            return reject("GET_V changes rows; filtered endpoint access requires a separate complete plan")
        removed = old["work"] - entry["work"]
        if removed < 0 or whole["work"] < removed:
            return reject("Contextual fragment costs are inconsistent with the whole-query cost model")
        # Charge the same EXTEND + GET_V model for a copied one-edge relation:
        # EXTEND costs input+output, GET_V costs input+output (both output-sized).
        # No unimplemented fused access path is assumed to save an operation.
        lookup_work = entry["rows"] + 3 * old["rows"]
        alternative = whole["work"] - removed + lookup_work
    except (KeyError, TypeError, ValueError) as error:
        return reject("Contextual row-work estimation failed: " + str(error))
    return {"status": "estimated", "alternative_cost": alternative,
            "baseline_consumer_cost": whole["work"], "removed_fragment_work": removed,
            "replacement_read_work": lookup_work, "source_global_work_subtracted": False,
            "evidence": {"operator_path": list(path), "replaced_operators": ["GET_V", "EXTEND"],
                         "preserved_input_path": list(path) + [0, 0],
                         "relationship_ids": read["covered_relationships"],
                         "endpoint_aliases": [src, dst], "relationship_types": sorted(relation_types),
                         "input_rows": entry["rows"], "output_rows_preserved": old["rows"],
                         "query_part_count": query_part_count,
                         "read_formula": "input_rows + 3 * output_rows",
                         "access_path_assumption": "same EXTEND and GET_V cost as the copied original edge; no fusion benefit",
                         "semantics": "Enumerator Projection proof under declared contracts; same bag and graph keys",
                         "cost_scope": "Uncalibrated contextual operator-fragment estimate; not measured runtime or a runtime bound"}}
