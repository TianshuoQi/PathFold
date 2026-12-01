"""Derive a carrier-independent value source from an original terminal SET.

The source computes once per typed endpoint pair. The original SET still scans
and updates every physical relationship, including parallel relationships.
No endpoint uniqueness assertion is used to erase relationship multiplicity.
"""
from __future__ import annotations

import hashlib

from myscripts.rewrite_index_query import (
    Unsupported, decode, ident, query_stages, tokens, top_keyword,
)


RULE = "terminal_edge_set_distinct_endpoint_source_v1"
_AGGREGATES = {"COUNT", "SUM", "MIN", "MAX"}
_FUNCTIONS = _AGGREGATES | {
    "ABS", "CAST", "COALESCE", "ROUND", "SQRT", "LABEL", "ID", "POWER",
    "FLOOR", "CEIL", "CEILING",
}
_FORBIDDEN = {
    "WHERE", "RETURN", "LIMIT", "SKIP", "ORDER", "UNWIND", "UNION", "CALL",
    "CREATE", "MERGE", "DELETE", "DETACH", "REMOVE", "FOREACH", "COPY", "LOAD",
}


def _sha(text):
    return hashlib.sha256(text.encode()).hexdigest()


def _name(expression):
    try:
        ts = tokens(expression)
    except Unsupported:
        return None
    return (decode(ts[0]["text"]) if len(ts) == 1 and
            (ts[0]["kind"] == "word" or ts[0]["text"].startswith("`")) else None)


def _aggregate(expression):
    ts = tokens(expression)
    calls = [i for i, token in enumerate(ts[:-1])
             if _name(token["text"]) is not None and ts[i + 1]["text"] == "(" and
             decode(token["text"]).upper() not in {"CASE", "WHEN", "THEN", "ELSE", "END", "AND", "OR", "XOR", "NOT", "IN"}]
    if any(decode(ts[i]["text"]).upper() not in _FUNCTIONS for i in calls):
        raise Unsupported("Unknown or nondeterministic producer function")
    aggregates = [i for i in calls if decode(ts[i]["text"]).upper() in _AGGREGATES]
    if not aggregates:
        return False
    closes = [i for i, token in enumerate(ts) if token["text"] == ")" and token["depth"] == 0]
    if aggregates != [0] or closes != [len(ts) - 1]:
        raise Unsupported("Producer aggregates must be complete projection expressions")
    return True


def derive_terminal_edge_source(original_text, *, expected_sha256):
    """Return ``cypher`` and a replayable syntactic proof, or fail closed.

    Supported inputs contain a single directed typed carrier MATCH, OPTIONAL
    witnesses, carrier-preserving WITH clauses, and one final scalar SET. The
    original carrier cannot occur in predicates, scalar expressions or extra
    group keys. Inserting DISTINCT *before* witnesses preserves the witness bag
    seen by each physical carrier without multiplying it by parallel carriers.
    """
    if not expected_sha256 or _sha(original_text) != expected_sha256:
        raise Unsupported("Original terminal SET SHA256 is missing or mismatched")
    ts = tokens(original_text)
    if any(token["kind"] == "parameter" for token in ts):
        raise Unsupported("Parameter-bearing terminal SET requires explicit specialization")
    semicolons = [i for i, token in enumerate(ts) if token["text"] == ";"]
    if semicolons and semicolons != [len(ts) - 1]:
        raise Unsupported("Expected exactly one terminal SET statement")
    if semicolons:
        ts = ts[:-1]
    sets = [i for i in range(len(ts)) if top_keyword(ts, i, {"SET"})]
    if len(sets) != 1 or any(top_keyword(ts, i, _FORBIDDEN) for i in range(len(ts))):
        raise Unsupported("Only an unfiltered MATCH/OPTIONAL/WITH terminal SET is supported")
    at = sets[0]
    lhs = ts[at + 1:at + 5]
    if (len(lhs) != 4 or lhs[1]["text"] != "." or lhs[3]["text"] != "=" or
            not _name(lhs[0]["text"]) or not _name(lhs[2]["text"])):
        raise Unsupported("Terminal SET must assign one static relationship property")
    carrier, property_name = decode(lhs[0]["text"]), decode(lhs[2]["text"])
    rhs_tokens = ts[at + 5:]
    if not rhs_tokens or any(token["text"] == "," and token["depth"] == 0 for token in rhs_tokens):
        raise Unsupported("Terminal SET must contain one scalar assignment")
    rhs = original_text[rhs_tokens[0]["begin"]:rhs_tokens[-1]["end"]]
    if _aggregate(rhs) or any(_name(token["text"]) == carrier for token in rhs_tokens):
        raise Unsupported("Terminal SET RHS must be scalar and independent of physical carrier identity")
    pattern = ["MATCH", "(", None, ":", None, ")", "-", "[", None, ":", None,
               "]", "-", ">", "(", None, ":", None, ")"]
    if len(ts) <= len(pattern) or any(expected is not None and ts[i]["text"].upper() != expected
                                     for i, expected in enumerate(pattern)):
        raise Unsupported("Expected one fully typed directed relationship carrier")
    if any(_name(ts[i]["text"]) is None for i in (2, 4, 8, 10, 15, 17)):
        raise Unsupported("Carrier names must be static identifiers")
    a, alabel, relation, rlabel, b, blabel = [decode(ts[i]["text"]) for i in (2, 4, 8, 10, 15, 17)]
    # Preserve legal lexical spelling, including explicit quoted identifiers.
    # Adding quotes to a plain name is unnecessary and some downstream bound
    # expression serializers retain its original spelling in generated aliases.
    endpoint_spelling = {a: ts[2]["text"], b: ts[15]["text"]}
    if relation != carrier or len({a, b, carrier}) != 3:
        raise Unsupported("Terminal SET must retain the distinct initial physical carrier binding")
    if ts[19]["text"].upper() not in {"OPTIONAL", "WITH", "SET"}:
        raise Unsupported("Initial carrier cannot have extra patterns or a predicate")
    matches = [i for i in range(len(ts)) if top_keyword(ts, i, {"MATCH"})]
    if any(i == 0 or ts[i - 1]["text"].upper() != "OPTIONAL" for i in matches[1:]):
        raise Unsupported("Mandatory witness matches change the complete carrier domain")
    read = original_text[:ts[at]["begin"]] + "RETURN " + ident(carrier) + ", " + rhs
    stages = query_stages(read)
    edits = [(ts[8]["begin"], ts[8]["end"], ""),
             (ts[18]["end"], ts[18]["end"], "\nWITH DISTINCT " + endpoint_spelling[a] + ", " + endpoint_spelling[b] + "\n")]
    allowed_carrier = {ts[8]["begin"]}
    previous, once_per_carrier, aggregate_seen = ts[18]["end"], True, False
    groups = []
    for ordinal, stage in enumerate(stages[:-1]):
        if stage["keyword"] != "WITH":
            raise Unsupported("Unexpected producer projection stage")
        optional = any(previous <= token["begin"] < stage["projection"] and
                       token["text"].upper() == "OPTIONAL" for token in ts)
        if optional and aggregate_seen:
            raise Unsupported("Witness matching after aggregate needs a separate rewrite proof")
        if optional:
            once_per_carrier = False
        retained = {_name(item["expression"]) for item in stage["items"]
                    if item["alias"] is None or item["alias"] == _name(item["expression"])}
        if carrier not in retained:
            raise Unsupported("Every WITH must retain the physical carrier unchanged")
        if any(item["alias"] in {a, b, carrier} and item["alias"] != _name(item["expression"])
               for item in stage["items"]):
            raise Unsupported("Producer projection shadows a carrier or endpoint")
        aggregates = [_aggregate(item["expression"]) for item in stage["items"]]
        if any(aggregates):
            group_keys = [_name(item["expression"]) for item, agg in zip(stage["items"], aggregates) if not agg]
            if any(key not in {a, b, carrier} for key in group_keys):
                raise Unsupported("Extra group keys can assign one carrier more than once")
            groups.append({"stage": ordinal, "original_group_keys": group_keys,
                           "normalized_group_keys": [a, b]})
            aggregate_seen = once_per_carrier = True
        elif stage["distinct"] and all(_name(item["expression"]) in {a, b, carrier}
                                        for item in stage["items"]):
            once_per_carrier = True
        rendered = []
        for item in stage["items"]:
            if _name(item["expression"]) == carrier:
                rendered.extend(endpoint_spelling[key] for key in (a, b) if key not in retained)
                allowed_carrier.update(token["begin"] for token in ts
                                       if stage["projection"] < token["begin"] < stage["tail"] and
                                       _name(token["text"]) == carrier)
            else:
                if any(_name(token["text"]) == carrier for token in tokens(item["expression"])):
                    raise Unsupported("Physical carrier reads cannot be normalized to endpoints")
                rendered.append(item["original"])
        edits.append((stage["projection"], stage["tail"], "WITH " +
                      ("DISTINCT " if stage["distinct"] else "") + ", ".join(rendered) + "\n"))
        previous = stage["tail"]
    if any(previous <= token["begin"] < ts[at]["begin"] and token["text"].upper() == "OPTIONAL" for token in ts):
        once_per_carrier = False
    if not once_per_carrier:
        raise Unsupported("Terminal SET is not proved to assign once per physical carrier")
    if any(_name(token["text"]) == carrier and token["begin"] not in allowed_carrier for token in ts[:at]):
        raise Unsupported("Physical carrier appears outside its declaration and retained projections")
    normalized = original_text[:ts[at]["begin"]]
    for begin, end, replacement in sorted(edits, reverse=True):
        normalized = normalized[:begin] + replacement + normalized[end:]
    normalized += "RETURN " + endpoint_spelling[a] + ", " + endpoint_spelling[b] + ", " + rhs + " AS " + lhs[2]["text"] + ";\n"
    return {"cypher": normalized, "rule": RULE,
            "original_sha256": expected_sha256, "normalized_source_sha256": _sha(normalized),
            "carrier": {"binding": carrier, "relationship_type": rlabel,
                        "source_binding": a, "source_label": alabel,
                        "destination_binding": b, "destination_label": blabel},
            "property": property_name, "aggregate_group_correspondence": groups,
            "external_uniqueness_required": False,
            "initial_pair_seed": "DISTINCT_before_any_witness_expansion",
            "parallel_carrier_policy": "source_once_per_pair_original_SET_once_per_physical_edge",
            "source_equivalence_scope": "value_for_each_original_carrier_not_original_update_row_multiplicity",
            "original_update_preserved": True}
