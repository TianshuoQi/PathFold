"""Render complete Cypher from enumerator-proved index Usage witnesses.

A Usage is atomic: independently proved single-view uses in one QueryPart are
not merged. Across QueryParts, original WITH projections and their tails retain
scope, grouping and multiplicity. Prefixes can compose only with later stages.
The caller must bind/plan the returned complete query against its virtual schema.
"""
from __future__ import annotations

import copy
import re
from collections import Counter
from functools import lru_cache

if __package__:
    from .enumerate_bi_history import cypher_tokens
    from .index_rewrite_catalog_guard import ensure_catalog_isolation as _check_catalog_isolation
    from .index_query_scopes import union_branches as _parse_union_branches
    from .index_rewrite_group_uniqueness import single_outer_row, single_materialized_row, partition_read_after_distinct
    from .index_native_presence import presence_condition, count_presence
else:
    from enumerate_bi_history import cypher_tokens
    from index_rewrite_catalog_guard import ensure_catalog_isolation as _check_catalog_isolation
    from index_query_scopes import union_branches as _parse_union_branches
    from index_rewrite_group_uniqueness import single_outer_row, single_materialized_row, partition_read_after_distinct
    from index_native_presence import presence_condition, count_presence

BT = chr(96)
CLAUSES = {"WITH", "RETURN", "MATCH", "OPTIONAL", "WHERE", "ORDER", "SKIP", "LIMIT", "UNWIND", "CALL", "UNION"}
KEYWORDS = CLAUSES | {"AS", "IS", "NULL", "TRUE", "FALSE", "CASE", "WHEN", "THEN", "ELSE", "END",
                       "DISTINCT", "AND", "OR", "NOT", "IN", "BY", "ASC", "DESC"}


class Unsupported(ValueError):
    pass


def ident(name):
    return BT + name.replace(BT, BT * 2) + BT


def decode(text):
    return text[1:-1].replace(BT * 2, BT) if text.startswith(BT) else text


def fresh_name(preferred, reserved):
    """Choose deterministically without changing existing collision-free SQL."""
    name, suffix = preferred, 0
    while name in reserved:
        suffix += 1
        name = preferred + "_" + str(suffix)
    reserved.add(name)
    return name


@lru_cache(maxsize=1024)
def _cached_tokens(text):
    out, offset, depth = [], 0, 0
    for kind, value in cypher_tokens(text):
        begin, offset = offset, offset + len(value)
        if kind in ("space", "comment"):
            continue
        if value in (")", "]", "}"):
            depth -= 1
        out.append({"kind": kind, "text": value, "begin": begin, "end": offset, "depth": depth})
        if value in ("(", "[", "{"):
            depth += 1
    if depth:
        raise Unsupported("Unbalanced Cypher delimiters")
    for index, token in enumerate(out):
        value = token["text"]
        if token["kind"] == "word":
            if index and out[index - 1]["text"] == ".":
                token["normalized"] = ("name", value)
            elif value.upper() in KEYWORDS:
                token["normalized"] = ("keyword", value.upper())
            elif index + 1 < len(out) and out[index + 1]["text"] == "(":
                token["normalized"] = ("function", value.upper())
            else:
                token["normalized"] = ("name", value)
        elif value.startswith(BT):
            token["normalized"] = ("name", decode(value))
        else:
            token["normalized"] = (token["kind"], value)
    return tuple(out)


def tokens(text):
    """Reuse pure lexical work while keeping every caller's tokens private."""
    # Token values are immutable strings, integers and normalized tuples. A
    # fresh outer list and fresh dictionaries retain the original mutable API.
    return [dict(token) for token in _cached_tokens(text)]


# Read-only callers inside this module share the cached tuple. None of them
# mutates a token; the public tokens() keeps returning private copies.
_tokens = _cached_tokens


@lru_cache(maxsize=128)
def _cached_union_branches(query):
    return _parse_union_branches(query)


def union_branches(query):
    return copy.deepcopy(_cached_union_branches(query))


@lru_cache(maxsize=128)
def _cached_catalog_isolation(query):
    # This proof depends on original query syntax alone, never on an index
    # catalog, candidate metadata, prices, parameters or runtime observations.
    return _check_catalog_isolation(query)


def ensure_catalog_isolation(query):
    return copy.deepcopy(_cached_catalog_isolation(query))


def key(token):
    return token["normalized"]


def signature(text):
    return tuple(key(t) for t in _tokens(text))


def replace_tokens(text, replacements, aliases=None):
    """Longest lexical substitutions; literals and quoted names stay isolated."""
    ts, output, end, i = _tokens(text), [], 0, 0
    ordered = sorted(replacements.items(), key=lambda item: -len(item[0]))
    while i < len(ts):
        match = None
        for pattern, replacement in ordered:
            if pattern and tuple(key(t) for t in ts[i:i + len(pattern)]) == pattern:
                match = (len(pattern), replacement)
                break
        if match:
            length, replacement = match
            output.extend((text[end:ts[i]["begin"]], "(" + replacement + ")"))
            end = ts[i + length - 1]["end"]
            i += length
            continue
        t = ts[i]
        name = decode(t["text"])
        if (aliases and (t["kind"] == "word" or t["text"].startswith(BT)) and name in aliases
                and (i == 0 or ts[i - 1]["text"] != ".")):
            output.extend((text[end:t["begin"]], ident(aliases[name])))
            end = t["end"]
        i += 1
    output.append(text[end:])
    return "".join(output)


def anonymous_unused_relationships(query):
    """Keep a relationship name only when the complete query can observe it.

    Bound anonymous relationships have internal names too. Printing those
    names as user variables forces the engine to retain edge objects, even
    when the query needs only the adjacent vertex. A unique, unreferenced
    declaration may stay anonymous without changing path multiplicities.
    Count all identifier occurrences conservatively, including other scopes;
    repeated bindings, property reads and identity predicates keep their names.
    """
    ts = _tokens(query)
    # Wildcard projections observe every live binding without spelling its
    # name. Dropping an edge changes RETURN * columns and, more subtly, WITH
    # DISTINCT * grouping over parallel edges. Inspect all lexical scopes;
    # a star inside COUNT(*) is preceded by '(' and is not a wildcard here.
    if any(t['text'] == '*' and i and
           (key(ts[i - 1]) in (('keyword', 'WITH'), ('keyword', 'RETURN'),
                               ('keyword', 'DISTINCT')) or ts[i - 1]['text'] == ',')
           for i, t in enumerate(ts)):
        return query, []
    counts = Counter(decode(t['text']) for t in ts
                     if t['kind'] == 'word' or t['text'].startswith(BT))
    removed, edits = [], []
    for i, token in enumerate(ts):
        if (i < 2 or i + 1 >= len(ts) or key(token)[0] != 'name'
                or counts[decode(token['text'])] != 1
                or ts[i - 2]['text'] != '-' or ts[i - 1]['text'] != '['
                or ts[i + 1]['text'] not in (':', '*', ']', '{')):
            continue
        # Distinguish a relationship pattern from an expression/list. The
        # closing bracket must be followed by the relationship's other dash.
        end = next((j for j in range(i + 1, len(ts))
                    if ts[j]['text'] == ']' and ts[j]['depth'] == token['depth'] - 1), None)
        if end is None or end + 1 >= len(ts) or ts[end + 1]['text'] != '-':
            continue
        removed.append(decode(token['text']))
        edits.append((token['begin'], token['end']))
    for begin, end in reversed(edits):
        query = query[:begin] + query[end:]
    return query, removed


def zero_weight_presence_reads(use, stage, candidates, accesses):
    """Find count-presence tests redundant in a zero-preserving global COUNT.

    Only COUNT(*) recovered as a guarded SUM of COUNT(*) factors is admitted.
    Removing a positive-factor test then adds zero-weight rows. Grouped,
    OPTIONAL, DISTINCT, scalar, pipeline and unguarded-SUM cases retain every
    presence predicate: zero-valued groups/NULL extension are observable there.
    """
    part = use.get('query_part') or use.get('shared_query_part') or {}
    recipes = use.get('recoveries', [])
    if (stage.get('keyword') != 'RETURN' or stage.get('begin') != 0
            or stage.get('projection_tail', '').strip().rstrip(';').strip()
            or stage.get('distinct') or use.get('distinct') or use.get('group_by')
            or part.get('input_bindings') or len(stage.get('items', [])) != 1
            or len(use.get('outputs', [])) != 1 or len(recipes) != 1
            or any(c.get('optional') for c in part.get('clauses', []))
            or any(r.get('optional') for r in use.get('reads', []))):
        return set()
    recipe = recipes[0]
    aggregate = recipe.get('aggregate', {})
    if (recipe.get('rule') not in ('R2a', 'R7') or aggregate.get('distinct')
            or signature(aggregate.get('cypher', '')) != signature('COUNT(*)')
            or signature(use['outputs'][0].get('cypher', '')) != signature('COUNT(*)')
            or signature(stage['items'][0]['expression']) != signature('COUNT(*)')):
        return set()
    removable, factor_count = set(), 0
    for readno in recipe.get('reads', []):
        read = use['reads'][readno]
        candidate = candidates[use['candidate_ids'][readno]]
        access = accesses[use['candidate_ids'][readno]]
        indices = {read['columns'][column] for column in recipe['required_columns']
                   if column in read['columns']}
        factor_count += len(indices)
        if not indices or any(candidate['columns'][index].get('kind') != 1
                              or candidate['columns'][index].get('type') != 'INT64'
                              or candidate['columns'][index].get('distinct')
                              for index in indices):
            return set()
        proof = count_presence(candidate)
        if (proof is not None and proof == access.get('presence_proof')
                and proof.get('default') == 0 and proof['column'] in indices
                and signature(proof['expression']) == signature('COUNT(*)')
                and not access.get('presence_property')
                and access.get('presence_count_property') == access['value_properties'][proof['column']]):
            removable.add(readno)
    # With three or more factors, an added row could overflow an intermediate
    # multiplication before a later zero factor is reached. Keep its original
    # presence filters until a short-circuit zero guard is proved as well.
    return removable if factor_count <= 2 else set()



def rename_projection_tail(tail, items, names):
    """Keep ORDER BY references live when final result columns are renamed.

    Projected expressions and explicit aliases refer to output values after an
    aggregate or DISTINCT projection. Rewriting RETURN alone loses those names.
    Match complete lexical expressions; a property name after a dot is never a
    scalar alias, and inserted result names are not rewritten a second time.
    """
    expressions = {signature(item["expression"]): ident(name)
                   for item, name in zip(items, names)}
    aliases = {item["alias"]: name for item, name in zip(items, names)
               if item["alias"] is not None}
    # Explicit output aliases take precedence over an input variable of the
    # same spelling. Do not substitute an input expression through that shadow.
    patterns = []
    for pattern, replacement in expressions.items():
        roots = {token[1] for i, token in enumerate(pattern)
                 if token[0] == "name" and (i == 0 or pattern[i - 1][1] != ".")}
        if not roots.intersection(aliases):
            patterns.append((pattern, replacement))
    patterns.sort(key=lambda item: -len(item[0]))
    ts, output, end, i = _tokens(tail), [], 0, 0
    while i < len(ts):
        if i and ts[i - 1]["text"] == ".":
            i += 1
            continue
        matched = None
        for pattern, replacement in patterns:
            if pattern and tuple(key(t) for t in ts[i:i + len(pattern)]) == pattern:
                matched = (len(pattern), replacement)
                break
        if matched is None and key(ts[i])[0] == "name" and key(ts[i])[1] in aliases:
            matched = (1, ident(aliases[key(ts[i])[1]]))
        if matched:
            length, replacement = matched
            output.extend((tail[end:ts[i]["begin"]], replacement))
            end = ts[i + length - 1]["end"]
            i += length
        else:
            i += 1
    output.append(tail[end:])
    return "".join(output)


def top_keyword(ts, i, words):
    t = ts[i]
    return (t["depth"] == 0 and t["kind"] == "word" and t["text"].upper() in words
            and (i == 0 or ts[i - 1]["text"].upper() not in (".", "$", "AS", "STARTS", "ENDS")))


@lru_cache(maxsize=128)
def _cached_query_stages(query):
    ts = _tokens(query)
    if any(top_keyword(ts, i, {"UNION", "CALL"}) for i in range(len(ts))):
        raise Unsupported("UNION and CALL query scopes are not supported")
    projections = [i for i in range(len(ts)) if top_keyword(ts, i, {"WITH", "RETURN"})]
    stages, previous_tail = [], 0
    for projection in projections:
        i = projection + 1
        distinct = i < len(ts) and ts[i]["text"].upper() == "DISTINCT"
        if distinct:
            i += 1
        item_begin = ts[i]["begin"] if i < len(ts) else len(query)
        item_start, case_depth, items, alias = i, 0, [], None
        tail = len(query)

        def add_item(end):
            if item_start >= len(ts) or ts[item_start]["begin"] >= end:
                return
            begin = ts[item_start]["begin"]
            expression_end = ts[alias]["begin"] if alias is not None else end
            expression = query[begin:expression_end].strip()
            alias_name = decode(ts[alias + 1]["text"]) if alias is not None else None
            items.append({"expression": expression, "alias": alias_name,
                          "original": query[begin:end].strip()})

        for j in range(i, len(ts)):
            if ts[j]["depth"]:
                continue
            word = ts[j]["text"].upper()
            if ts[j]["kind"] == "word" and word == "CASE":
                case_depth += 1
            elif ts[j]["kind"] == "word" and word == "END":
                case_depth -= 1
            if case_depth:
                continue
            if word == "AS" and ts[j]["kind"] == "word":
                alias = j
            if word == ",":
                add_item(ts[j]["begin"])
                item_start, alias = j + 1, None
            elif word == ";" or top_keyword(ts, j, CLAUSES):
                add_item(ts[j]["begin"])
                tail = ts[j]["begin"]
                break
        else:
            add_item(len(query))
        reading = [t["begin"] for j, t in enumerate(ts)
                   if previous_tail <= t["begin"] < ts[projection]["begin"]
                   and top_keyword(ts, j, {"MATCH", "OPTIONAL", "UNWIND"})]
        begin = min(reading) if reading else ts[projection]["begin"]
        stages.append({"begin": begin, "projection": ts[projection]["begin"],
                       "tail": tail, "keyword": ts[projection]["text"].upper(),
                       "distinct": distinct, "items": items})
        previous_tail = tail
    return stages


def query_stages(query):
    # Stage fields are str/int/bool except the list of flat str/None items:
    # this structural copy equals copy.deepcopy without its generic dispatch.
    return [dict(stage, items=[dict(item) for item in stage["items"]])
            for stage in _cached_query_stages(query)]


def split_and(expression):
    if expression.get("kind") == 4 and expression.get("name", "").upper() == "AND":
        return [x for child in expression.get("children", []) for x in split_and(child)]
    return [expression]


def topk_count_column(stage, use, aggregate):
    """Whether a plain recovered COUNT is the first bounded sort key.

    The execution engine can preselect rows using an existing numeric column
    before evaluating the remaining sort expressions. A CASE or property read
    in that first projection does not have the same physical fast path.
    This is only a physical choice; callers must separately prove that SUM of
    the stored non-null count equals the one materialized row in each group.
    """
    tail = stage.get('projection_tail', '')
    ts = _tokens(tail)
    if not any(top_keyword(ts, i, {'LIMIT'}) for i in range(len(ts))):
        return False
    order = next((i for i in range(len(ts) - 1) if top_keyword(ts, i, {'ORDER'})
                  and ts[i + 1]['text'].upper() == 'BY'), None)
    if order is None or order + 2 >= len(ts):
        return False
    begin = ts[order + 2]['begin']
    end = next((t['begin'] for i, t in enumerate(ts[order + 2:], order + 2)
                if t['depth'] == 0 and (t['text'] == ',' or
                    top_keyword(ts, i, {'ASC', 'DESC', 'LIMIT', 'SKIP', 'WHERE'}))), len(tail))
    first = signature(tail[begin:end])
    for item, output in zip(stage['items'], use.get('outputs', [])):
        if signature(output.get('cypher', '')) != signature(aggregate.get('cypher', '')):
            continue
        names = [item['expression']]
        if item['alias'] is not None:
            names.append(ident(item['alias']))
        if first in [signature(name) for name in names]:
            return True
    return False


def bindings(expression):
    found = {expression["binding"]} if expression.get("binding") else set()
    for child in expression.get("children", []):
        found.update(bindings(child))
    return found


def zero_if_null(expression):
    # NeuG currently has no COALESCE scalar function.  Identical aggregates
    # are bound once and the explicit CASE preserves the global empty group.
    return f"CASE WHEN {expression} IS NULL THEN 0 ELSE {expression} END"


def source_part(use):
    try:
        single, part = use["source"].rsplit("/", 2)[1:]
        if single != "0":
            raise ValueError
        return int(part)
    except (ValueError, KeyError):
        raise Unsupported("Only one normalized single query is supported")


def read_access(candidate, read, access, row_name, aliases, key_override=None,
                *, presence_predicates=None):
    keys = candidate["keys"]
    inverse = {}
    for original, canonical in read.get("bindings", {}).items():
        if canonical in inverse:
            raise Unsupported("Ambiguous original binding for a canonical key")
        inverse[canonical] = original
    nodes = {node["binding"]: node["labels"] for node in candidate["nodes"]}
    names, key_patterns = [], []
    for i, canonical in enumerate(keys):
        if key_override:
            name = key_override[i]
        else:
            if canonical not in inverse:
                raise Unsupported("Missing original graph-key binding")
            name = aliases.get(inverse[canonical], inverse[canonical])
        labels = "".join(":" + ident(label) for label in nodes[canonical])
        names.append(name)
        key_patterns.append("(" + ident(name) + labels + ")")
    props = access.get("value_properties", [f"value_{i}" for i in range(len(candidate["columns"]))])
    if len(props) != len(candidate["columns"]):
        raise Unsupported("Virtual value-property arity differs from candidate columns")
    native = access.get("native_kind")
    if native == "vertex":
        if len(keys) != 1:
            raise Unsupported("Native vertex reads require one key")
        carrier = ident(names[0])
        try:
            present = presence_condition(access, carrier)
        except ValueError as error:
            raise Unsupported(str(error)) from error
        prop = access.get('presence_property')
        patterns = [key_patterns[0][:-1] + " {" + ident(prop) + ": true})"] if prop else [key_patterns[0]]
        if not prop:
            if presence_predicates is None:
                raise Unsupported('Count-based presence needs a MATCH-boundary predicate')
            presence_predicates.append(present)
        elif presence_predicates is not None and not read.get("optional"):
            # A boolean WHERE has exactly the same NULL/false rejection as
            # {present:true}. The latter introduces an equality-to-constant
            # expression that the binder can carry into a later OPTIONAL as
            # an extra correlated join key, preventing the indexed lookup.
            patterns = [key_patterns[0]]
            presence_predicates.append(carrier + "." + ident(prop))
        # The key can be bound before an OPTIONAL MATCH, so key IS NULL does
        # not detect an absent materialized group. Use the proved count test
        # or a separate bit to distinguish absence from stored NULL/zero.
        accepted = [present]
        if read.get("optional"):
            # An already-bound key survives a failed OPTIONAL boundary
            # predicate. Presence alone then incorrectly reports a match.
            # These residual predicates use retained boundary/input bindings;
            # their original three-valued truth must also accept the group.
            accepted.extend("(" + replace_tokens(predicate["cypher"], {}, aliases) + ")"
                            for predicate in read.get("match_predicates", []))
        missing = "CASE WHEN " + " AND ".join(accepted) + " THEN false ELSE true END"
    elif native in ("edge", "derived_edge"):
        relations = access.get("relationship_types", [])
        if len(keys) != 2 or not relations:
            raise Unsupported("Native relationship reads require two keys and typed relations")
        prop = access.get("presence_property")
        if native == "edge" and not prop:
            if presence_predicates is None:
                raise Unsupported('Count-based presence needs a MATCH-boundary predicate')
            try:
                presence_predicates.append(presence_condition(access, ident(row_name)))
            except ValueError as error:
                raise Unsupported(str(error)) from error
        predicate = " {" + ident(prop) + ": true}" if prop else ""
        patterns = [key_patterns[0] + "-[" + ident(row_name) + ":" +
                    "|".join(ident(rel) for rel in relations) + predicate + "]->" + key_patterns[1]]
        carrier = ident(row_name)
        missing = carrier + " IS NULL"
    elif native is not None:
        raise Unsupported("Unsupported native materialization kind")
    else:
        refs = access.get("key_relationship_types", access.get("key_relationships", []))
        if len(refs) != len(keys):
            raise Unsupported("Virtual key-reference arity differs from candidate keys")
        patterns = ["(" + ident(row_name) + ":" + ident(access["row_label"]) + ")-[:" +
                    ident(ref) + "]->" + pattern for ref, pattern in zip(refs, key_patterns)]
        carrier = ident(row_name)
        missing = carrier + " IS NULL"
    values = [carrier + "." + ident(prop) for prop in props]
    return patterns, values, missing


def destination_identity_lookup(candidate, read, access, part, aliases, values, column_no=0):
    """Recover R8's destination graph object from its typed primary-key value.

    DestinationId (column kind 5) is an enumerator proof witness, not an
    arbitrary projected property: it is emitted from the bound destination's
    primary key under the unique-destination/path contract. The bound adapter
    clears that key for multi-label destinations. A scalar ID therefore only
    supports one destination label; source keys remain typed graph objects.
    """
    if read.get('optional'):
        # A valid relational rewrite still needs a supported physical plan.
        # The current engine rejects this mixed outer/inner scalar correlation;
        # retaining the outer source in the inner MATCH can instead crash it.
        # Do not advertise OPTIONAL legality until engine execution supports it.
        raise Unsupported('Current engine does not support destination-ID lookup with mixed outer/inner OPTIONAL correlation')
    columns, keys, storage = candidate['columns'], candidate['keys'], candidate['storage']
    if (len(keys) != 1 or not columns or any(c.get('kind') != 5 for c in columns) or
            access.get('native_kind') != 'vertex' or
            not all(storage.get(flag) is True for flag in
                    ('unique_key', 'resolves_destination_id', 'preserves_group_presence'))):
        raise Unsupported('Destination-ID lookup requires a proved native vertex mapping and identity columns')
    expression = columns[column_no].get('expression', {})
    target = expression.get('binding')
    nodes = {node['binding']: node for node in candidate['nodes']}
    if (expression.get('kind') != 2 or expression.get('nullable') is not False or
            expression.get('children') or not expression.get('name') or
            expression.get('type') != columns[column_no].get('type') or
            expression.get('type') not in ('INT64', 'STRING') or
            target not in nodes or target in keys or not nodes.get(keys[0], {}).get('labels')):
        raise Unsupported('Destination-ID column lacks its non-null typed primary-key witness')
    labels = nodes[target].get('labels', [])
    if len(labels) != 1:
        raise Unsupported('Destination-ID lookup needs one destination label; scalar IDs cannot identify a multi-label domain')
    identity = {'binding': target, 'label': labels[0], 'property': expression['name'], 'value_column': column_no}
    witness = access.get('destination_identity') if len(columns) == 1 else next(
        (row for row in access.get('destination_identities', []) if row.get('value_column') == column_no), None)
    if witness != identity:
        raise Unsupported('Destination-ID lookup lacks matching typed catalog primary-key metadata')
    inverse = {canonical: original for original, canonical in read['bindings'].items()}
    original = inverse.get(target)
    bound_nodes = {node['binding']: node for node in part['nodes']}
    if (original not in bound_nodes or bound_nodes[original].get('labels') != labels or
            column_no not in read.get('columns', {}).values()):
        raise Unsupported('Destination-ID lookup lacks its typed original destination/column binding')
    name = ident(aliases.get(original, original))
    prop = ident(expression['name'])
    # This equality belongs to the same MATCH boundary as the materialized
    # presence read, including OPTIONAL null-extension. Never coalesce IDs
    # across labels, or replace the surviving destination graph object by ID.
    pattern = '(' + name + ':' + ident(labels[0]) + ' {' + prop + ': ' + values[column_no] + '})'
    return original, pattern, name + '.' + prop + ' = ' + values[column_no]


def complete_aggregate_columns(use, candidate, read, part):
    """Map exact whole-group aggregates to stored scalars, without regrouping.

    CompleteAggregate's AVG, floating SUM and DISTINCT columns are not partial
    statistics. The source group and the query group must identify the same
    typed keys and the physical carrier must contain one row per key.
    """
    storage = candidate.get('storage', {})
    if (len(use.get('reads', [])) != 1 or use.get('recoveries')
            or use.get('singleton_empty_input') is not True
            or part.get('input_bindings') or read.get('optional')
            or use.get('remaining_relationships') or use.get('remaining_filters')
            or any(c.get('optional') for c in part.get('clauses', []))
            or storage.get('unique_key') is not True
            or storage.get('preserves_group_presence') is not True):
        raise Unsupported('Complete aggregates require one unique whole-group read without regrouping or residual filters')
    relationships = part.get('relationships', [])
    nodes = part.get('nodes', [])
    if (not relationships or set(read['covered_relationships']) != set(range(len(relationships)))
            or {i for r in relationships for i in (r['source'], r['destination'])} != set(range(len(nodes)))):
        raise Unsupported('Complete aggregate read must cover every relationship and node')
    inverse = {canonical: original for original, canonical in read['bindings'].items()}
    keys = {inverse[k] for k in candidate['keys']}
    by_name = {n['binding']: n for n in nodes}
    groups = set()
    for expression in use.get('group_by', []):
        name = expression.get('binding')
        node = by_name.get(name, {})
        node_value = expression.get('kind') == 1 and (
            expression.get('type') == 'NODE' or expression.get('type', '').startswith('NODE('))
        primary_key = (expression.get('kind') == 2 and len(node.get('labels', [])) == 1
                       and bool(node.get('primary_key'))
                       and expression.get('name') == node['primary_key']
                       and expression.get('type') == node.get('primary_key_type'))
        if not node or not (node_value or primary_key):
            raise Unsupported('Complete aggregate grouping needs graph identities or typed primary keys')
        groups.add(name)
    if not keys or groups != keys:
        raise Unsupported('Complete aggregate grouping differs from the stored keys')
    kinds = {1: 'COUNT', 2: 'COUNT', 3: 'SUM', 4: 'AVG', 6: 'MIN', 7: 'MAX', 8: 'COUNT'}
    stored = {}
    for i, column in enumerate(candidate['columns']):
        kind = column['kind']
        if kind not in kinds:
            raise Unsupported('Complete aggregate contains a non-aggregate column')
        operand = None if kind == 1 else signature(replace_tokens(column['expression']['cypher'], {}, inverse))
        distinct = kind == 8 or column.get('distinct', False)
        stored[(kinds[kind], distinct, column['type'], operand)] = i
    mapped = []
    for aggregate in part.get('aggregates', []):
        children = aggregate.get('children', [])
        if len(children) > 1:
            raise Unsupported('Complete aggregate has multiple operands')
        operand = signature(children[0]['cypher']) if children else None
        key = (aggregate['name'].upper(), aggregate.get('distinct', False), aggregate['type'], operand)
        if key not in stored:
            raise Unsupported('Complete aggregate has no identical stored column')
        mapped.append((aggregate, stored[key]))
    if not mapped:
        raise Unsupported('Complete aggregate read has no aggregate outputs')
    return mapped


def render_stage(use, stage, accesses, candidates, row_prefix, *, reserved_names=None,
                 retain_zero_weight_presence=(), clause_projections=None):
    if use.get('demand_domain_read'):
        if __package__:
            from .index_candidate_domain_reads import render_domain_stage
        else:
            from index_candidate_domain_reads import render_domain_stage
        return render_domain_stage(use, stage, accesses, candidates, row_prefix,
                                   reserved_names=reserved_names)
    if use.get('label_partition'):
        return render_label_partition_stage(use, stage, accesses, candidates, row_prefix,
                                            reserved_names=reserved_names)
    part = use.get("query_part") or use.get("shared_query_part")
    if not part:
        raise Unsupported("Complete shared QueryPart metadata is required")
    if part.get("unsupported_reason"):
        raise Unsupported("Bound stage is unsupported: " + part["unsupported_reason"])
    if len(use.get("reads", [])) != len(use.get("candidate_ids", [])):
        raise Unsupported("Each definition needs its original ordered read witness")
    if len(stage["items"]) != len(use.get("outputs", [])):
        raise Unsupported("Parsed output arity differs from the bound QueryPart")
    if stage["distinct"] != use.get("distinct", False):
        raise Unsupported("Parsed DISTINCT differs from bound stage")
    aliases = dict(use.get("aliases", {}))
    reserved_names = set(aliases.values()) if reserved_names is None else reserved_names
    # Carried scalar expressions have internal identities such as COUNT(_x).
    # The original projection spelling supplies their live alias without guessing.
    for item, output in zip(stage["items"], use["outputs"]):
        its = _tokens(item["expression"])
        if output.get("kind") == 1 and len(its) == 1 and (
                its[0]["kind"] == "word" or its[0]["text"].startswith(BT)):
            aliases[output["binding"]] = decode(its[0]["text"])
    replacements, output_replacements = {}, {}
    covered, exposed, missing_reads, columns, read_patterns, read_clauses = set(), set(), [], [], [], []
    read_presence_predicates = []
    direct_vertex_reads, read_graph_bindings = set(), []
    relationships, nodes = part["relationships"], part["nodes"]
    clauses = part["clauses"]
    for number, (cid, read) in enumerate(zip(use["candidate_ids"], use["reads"])):
        candidate = candidates[cid]
        if candidate["kind"] not in (0, 1, 2, 3, 4):
            raise Unsupported("Local renderer supports projection, aggregate, complete aggregate, existence and endpoint-pair regions")
        destination_lookup = candidate['kind'] == 4 and len(candidate['keys']) == 1
        if candidate['kind'] == 4 and not destination_lookup and (len(candidate['keys']) != 2 or candidate['columns']):
            raise Unsupported('Endpoint-pair mappings require exactly two graph keys and no scalar columns')
        validation = candidate.get("validation", {})
        if validation.get("semantic_proof") != "rule_checked_under_declared_contracts" or validation.get("source_binding") != "passed":
            raise Unsupported("Enumerator proof and source binding evidence are required")
        edge_ids = set(read["covered_relationships"])
        if not edge_ids or covered & edge_ids:
            raise Unsupported("Empty or overlapping local regions")
        covered.update(edge_ids)
        positions = [i for i, clause in enumerate(clauses) if edge_ids & set(clause["relationships"])]
        if not positions:
            raise Unsupported("Local materialization has no original MATCH boundary")
        if len(positions) > 1:
            # An unfiltered mandatory QueryPart is a bag of inner joins. Its
            # enumerator-verified region can be replaced at its first MATCH;
            # subsequent exposed node identities remain bound to that row.
            # Keep filters, NULL extension, correlated inputs and recursion
            # outside this deliberately narrow commutation proof.
            if (read.get("optional") or part.get("input_bindings") or
                    any(clause.get("optional") or clause.get("predicates") for clause in clauses) or
                    any(rel.get("recursive") for rel in relationships)):
                raise Unsupported("A local materialization crossing MATCH clauses needs predicate-free mandatory joins without correlated inputs or recursion")
        position = positions[0]
        if read.get("optional"):
            if __package__:
                from .index_native_distinct_identity import permits_partial_optional_identity_read
                from .index_native_recursive_path_cut import permits_partial_optional_recursive_path_cut_read
            else:
                from index_native_distinct_identity import permits_partial_optional_identity_read
                from index_native_recursive_path_cut import permits_partial_optional_recursive_path_cut_read
            identity_residual = (permits_partial_optional_identity_read(candidate, read, part) or
                                 permits_partial_optional_recursive_path_cut_read(candidate, read, part))
            if (not clauses[position]["optional"] or
                    (edge_ids != set(clauses[position]["relationships"]) and not identity_residual)):
                raise Unsupported("OPTIONAL replacement must cover its complete original clause")
        elif clauses[position]["optional"]:
            raise Unsupported("Mandatory read cannot replace an OPTIONAL clause")
        inverse = {canonical: original for original, canonical in read["bindings"].items()}
        graph_bindings = {inverse[k] for k in candidate['keys'] if k in inverse}
        row = fresh_name(row_prefix + "_" + str(number), reserved_names)
        presence_predicates = []
        patterns, values, missing = read_access(candidate, read, accesses[cid], row, aliases,
                                               presence_predicates=presence_predicates)
        if candidate['kind'] == 2:
            for aggregate, colno in complete_aggregate_columns(use, candidate, read, part):
                replacements[signature(aggregate['cypher'])] = values[colno]
                output_replacements[signature(replace_tokens(aggregate['cypher'], {}, aliases))] = values[colno]
        read_presence_predicates.append(presence_predicates)
        bound_before = set(clauses[position].get('bound_before', [])) | set(part.get('input_bindings', []))
        if destination_lookup:
            source = inverse[candidate['keys'][0]]
            # Earlier mandatory clauses in this same rendered QueryPart
            # already establish this typed, non-null source graph object.
            # Repeating its isolated node pattern next to the residual graph
            # can make the engine build an independent Cartesian product
            # before joining back to the upstream source. Read its property
            # directly instead. Presence remains an explicit WHERE predicate;
            # the destination label/primary-key match is retained unchanged.
            previous = {nodes[i]['binding'] for clause in clauses[:position]
                        if not clause.get('optional') for i in clause['nodes']}
            if source in bound_before and source in previous:
                patterns = []
            for column_no in range(len(candidate['columns'])):
                target, pattern, equality = destination_identity_lookup(
                    candidate, read, accesses[cid], part, aliases, values, column_no)
                graph_bindings.add(target)
                patterns.append(pattern)
                # Several mappings may restore the same destination binding.
                # Repeated node property maps are merged by the binder and
                # cannot carry all equalities on their own. Keep every lookup
                # equality explicitly at this original MATCH boundary.
                presence_predicates.append(equality)
                missing = f'CASE WHEN ({missing}) = false AND ({equality}) THEN false ELSE true END'
        exposed.update(graph_bindings)
        read_graph_bindings.append(graph_bindings)
        if (not destination_lookup and read.get('optional') and accesses[cid].get('native_kind') == 'vertex' and
                len(candidate['keys']) == 1 and inverse.get(candidate['keys'][0]) in bound_before):
            # A prebound vertex already carries the property and presence bit.
            # Matching it again adds an unnecessary OPTIONAL join. Boundary
            # predicates remain part of read_access's three-valued missing test.
            patterns = []
            direct_vertex_reads.add(number)
        missing_reads.append(missing)
        columns.append(values)
        read_patterns.append(patterns)
        read_clauses.append(position)
        # Stored projection expressions are recovered at their exact expression
        # position, never by replacing an arbitrary equal-looking scalar name.
        for colno, column in enumerate(candidate["columns"]):
            if column["kind"] != 0 or "expression" not in column:
                continue
            original = replace_tokens(column["expression"]["cypher"], {}, inverse)
            value = values[colno]
            default = read.get("no_match_projections", {}).get(str(colno))
            if read.get("optional") and default:
                fallback = replace_tokens(default["cypher"], {}, aliases)
                value = f"CASE WHEN {missing} THEN {fallback} ELSE {value} END"
            replacements[signature(original)] = value
            output_replacements[signature(replace_tokens(original, {}, aliases))] = value

    hidden = {relationships[i]["binding"] for i in covered}
    hidden.update(nodes[relationships[i][side]]["binding"] for i in covered for side in ("source", "destination"))
    hidden.difference_update(exposed)

    def bound_expression(expression):
        text = replace_tokens(expression["cypher"], replacements)
        # Only remaining bindings are required to have live names. Anonymous
        # matched nodes retain their unique internal identifiers consistently.
        text = replace_tokens(text, {}, aliases)
        for name in bindings(expression):
            if name in part.get("input_bindings", []) and name not in aliases:
                if any(decode(t["text"]) == name for t in _tokens(text)):
                    raise Unsupported("Unknown live scalar/input alias: " + name)
        return text

    def padding(recipe, rule):
        operand = recipe.get("no_match_operand")
        if rule == "R2a":
            return "1"
        if operand is None:
            raise Unsupported("OPTIONAL aggregate has no NULL-extension operand")
        if rule in ("R2b", "R2c", "R2distinct", "R2partition") and operand.get("kind") == 0:
            return "0" if operand.get("nullable") else "1"
        value = bound_expression(operand)
        if rule in ("R2b", "R2c", "R2distinct", "R2partition"):
            return f"CASE WHEN {value} IS NULL THEN 0 ELSE 1 END"
        return value

    partition_projection = None
    deferred_partition_clause = None
    materialized_singleton = single_materialized_row(use, candidates, accesses)
    singleton_group = single_outer_row(use) or materialized_singleton
    for recipe in use.get("recoveries", []):
        rule, refs = recipe["rule"], []
        for readno in recipe["reads"]:
            read = use["reads"][readno]
            located = []
            for column in recipe["required_columns"]:
                if column in read["columns"]:
                    index = read["columns"][column]
                    if index not in located:
                        located.append(index)
            refs.extend((readno, columns[readno][index]) for index in located)
        if not refs:
            raise Unsupported("Aggregate recovery has no matching physical column")
        if rule == "R7":
            factors = []
            for readno, value in refs:
                if use["reads"][readno].get("optional"):
                    value = f"CASE WHEN {missing_reads[readno]} THEN 1 ELSE {value} END"
                factors.append("(" + value + ")")
            recovered = zero_if_null("SUM(" + " * ".join(factors) + ")")
        else:
            if len(recipe["reads"]) != 1:
                raise Unsupported("Non-R7 recovery needs exactly one aggregate read")
            readno, value = refs[0]
            outside = bound_expression(recipe["outside_expression"]) if "outside_expression" in recipe else None
            if rule == "R2c":
                value = f"({value}) * CASE WHEN {outside} IS NULL THEN 0 ELSE 1 END"
            elif rule in ("R3b", "R3c"):
                value = f"({value}) * ({outside})"
            if use["reads"][readno].get("optional"):
                value = f"CASE WHEN {missing_reads[readno]} THEN {padding(recipe, rule)} ELSE {value} END"
                # A positive COUNT used as native vertex presence starts at
                # zero on every real key. Its only absent-key case is the
                # OPTIONAL null binding; testing the stored value again merely
                # repeats a lookup and obscures the simple count expression.
                cid = use['candidate_ids'][readno]
                candidate, access = candidates[cid], accesses[cid]
                presence = count_presence(candidate) if rule == 'R2partition' and readno in direct_vertex_reads else None
                if (rule == 'R2partition' and readno in direct_vertex_reads
                        and presence is not None and presence == access.get('presence_proof')
                        and not access.get('presence_property') and not use['reads'][readno].get('match_predicates')
                        and len(refs) == 1 and refs[0][1] == columns[readno][presence['column']]
                        and access.get('presence_count_property') == access['value_properties'][presence['column']]):
                    inverse = {canonical: original for original, canonical in use['reads'][readno]['bindings'].items()}
                    key = ident(aliases.get(inverse[candidate['keys'][0]], inverse[candidate['keys'][0]]))
                    value = f"CASE WHEN {key} IS NULL THEN 0 ELSE {refs[0][1]} END"
            if rule in ("R2a", "R2b", "R2c"):
                if materialized_singleton and topk_count_column(stage, use, recipe['aggregate']):
                    # Nonempty keyed groups contain exactly one non-null COUNT.
                    # Keep the scalar aggregate column for first-key Top-N;
                    # the former empty-SUM CASE prevented that engine path.
                    recovered = f"SUM({value})"
                else:
                    recovered = value if singleton_group else zero_if_null(f"SUM({value})")
            elif rule in ("R3a", "R3b", "R3c"):
                recovered = f"SUM({value})"
            elif rule in ("R9min", "R9max"):
                recovered = f"{'MIN' if rule == 'R9min' else 'MAX'}({value})"
            elif rule == "R2distinct":
                recovered = zero_if_null(f"MAX({value})")
            elif rule == "DISTINCT_SAME_KEY":
                # All repetitions refer to the same stored SUM/AVG DISTINCT
                # group. Preserve NULL for an empty aggregate operand set.
                recovered = f"MAX({value})"
            elif rule == "R2partition":
                retained = recipe.get("deduplicate_bindings", [])
                known_nodes = {node["binding"] for node in nodes}
                candidate = candidates[use['candidate_ids'][readno]]
                key_bindings = {binding for binding, canonical in use['reads'][readno]['bindings'].items()
                                if canonical in candidate['keys']}
                group_bindings = set().union(*(bindings(expr) for expr in use.get('group_by', [])))
                if (len(use.get("recoveries", [])) != 1 or len(use["reads"]) != 1 or
                        len(part.get("aggregates", [])) != 1 or not retained or
                        len(set(retained)) != len(retained) or
                        not key_bindings or not key_bindings | group_bindings <= set(retained) or
                        not set(retained) <= known_nodes or set(retained) & hidden):
                    raise Unsupported("Partitioned DISTINCT requires one proved region and live group/key identities")
                retained_names = [ident(aliases.get(binding, binding)) for binding in retained]
                if partition_read_after_distinct(use, candidate, accesses[use['candidate_ids'][readno]]):
                    partition_projection = "WITH DISTINCT " + ", ".join(retained_names)
                    deferred_partition_clause = read_clauses[readno]
                    recovered = f"SUM({value})"
                    if not any(bindings(expression) for expression in use.get('group_by', [])):
                        recovered = zero_if_null(recovered)
                else:
                    value_name = fresh_name(row_prefix + "_partition_count", reserved_names)
                    partition_projection = "WITH DISTINCT " + ", ".join(
                        retained_names + [value + " AS " + ident(value_name)])
                    recovered = zero_if_null(f"SUM({ident(value_name)})")
            elif rule == "R4a" and len(refs) == 2:
                count = refs[1][1]
                if use["reads"][readno].get("optional"):
                    operand = bound_expression(recipe["no_match_operand"])
                    count = f"CASE WHEN {missing_reads[readno]} THEN CASE WHEN {operand} IS NULL THEN 0 ELSE 1 END ELSE {count} END"
                recovered = f"CASE WHEN ({zero_if_null(f'SUM({count})')})=0 THEN NULL ELSE CAST(SUM({value}),'DOUBLE') / SUM({count}) END"
            else:
                raise Unsupported("Unsupported recovery rule: " + rule)
        expression = recipe["aggregate"]
        replacements[signature(expression["cypher"])] = recovered
        output_replacements[signature(replace_tokens(expression["cypher"], {}, aliases))] = recovered

    remaining = set(use["remaining_relationships"])
    if covered & remaining or covered | remaining != set(range(len(relationships))):
        raise Unsupported("Usage does not partition the stage relationships")
    remaining_filters = {signature(x["cypher"]): x for x in use.get("remaining_filters", [])}
    zero_weight_reads = zero_weight_presence_reads(use, stage, candidates, accesses)
    retained_presence = set(retain_zero_weight_presence)
    if not retained_presence <= zero_weight_reads:
        raise Unsupported('Requested presence variant has no zero-weight COUNT proof')
    emitted_filters, rendered, deferred = set(), [], []
    for pos, clause in enumerate(clauses):
        patterns, mentioned = [], set()
        for index in clause["relationships"]:
            if index not in remaining:
                continue
            r = relationships[index]
            if r["recursive"] and r.get("path_semantics", "WALK") != "WALK":
                raise Unsupported("Non-WALK recursive residual needs original path semantics")
            ends = []
            for endpoint in ("source", "destination"):
                n = nodes[r[endpoint]]
                mentioned.add(n["binding"])
                ends.append("(" + ident(aliases.get(n["binding"], n["binding"])) +
                            "".join(":" + ident(label) for label in n["labels"]) + ")")
            types = ":" + "|".join(ident(t) for t in r["types"]) if r["types"] else ""
            bounds = ""
            if r["recursive"]:
                upper = "" if r["upper_bound"] >= 2**32 - 1 else str(r["upper_bound"])
                bounds = "*" + str(r["lower_bound"]) + ".." + upper
            patterns.append(ends[0] + "-[" + ident(aliases.get(r["binding"], r["binding"])) +
                            types + bounds + "]" + ("->" if r["directed"] else "-") + ends[1])
        for i, readpos in enumerate(read_clauses):
            if readpos == pos:
                patterns.extend(read_patterns[i])
                mentioned.update(read_graph_bindings[i])
        for index in clause["nodes"]:
            n = nodes[index]
            if n["binding"] not in hidden and n["binding"] not in mentioned:
                patterns.append("(" + ident(aliases.get(n["binding"], n["binding"])) +
                                "".join(":" + ident(label) for label in n["labels"]) + ")")
        preds = []
        local_reads = [i for i, readpos in enumerate(read_clauses) if readpos == pos]
        if clause["optional"] and local_reads:
            for i in local_reads:
                preds.extend(use["reads"][i].get("match_predicates", []))
        else:
            for expression in clause.get("predicates", []):
                for atom in split_and(expression):
                    sig = signature(atom["cypher"])
                    if clause["optional"] or sig in remaining_filters:
                        preds.append(atom)
                        emitted_filters.add(sig)
        if not patterns:
            if preds and not (clause['optional'] and local_reads and
                              set(local_reads) <= direct_vertex_reads):
                raise Unsupported("Filter lost its MATCH boundary")
            continue
        destination = deferred if pos == deferred_partition_clause else rendered
        if clause_projections and pos in clause_projections:
            destination.append(clause_projections[pos])
        destination.append(("OPTIONAL MATCH " if clause["optional"] else "MATCH ") + ", ".join(patterns))
        conditions = ["(" + bound_expression(p) + ")" for p in preds]
        conditions.extend('(' + bound_expression(row['expression']) + ')' for row in
                          use.get('edge_identity_predicates', []) if row['clause'] == clause.get('position', pos))
        for i in local_reads:
            redundant = None
            if i in zero_weight_reads and i not in retained_presence:
                proof = accesses[use['candidate_ids'][i]]['presence_proof']
                redundant = signature(columns[i][proof['column']] + ' <> 0')
            conditions.extend('(' + predicate + ')' for predicate in read_presence_predicates[i]
                              if redundant is None or signature(predicate) != redundant)
        if conditions:
            destination.append("WHERE " + " AND ".join(conditions))
    if set(remaining_filters) - emitted_filters:
        raise Unsupported("Remaining filter has no proved original clause position")
    if partition_projection is not None:
        rendered.append(partition_projection)
        rendered.extend(deferred)
    outputs = []
    for item, expression in zip(stage["items"], use["outputs"]):
        rewritten = replace_tokens(item["expression"], output_replacements)
        if signature(rewritten) == signature(item["expression"]) and bindings(expression) & hidden:
            # A user aggregate spelling may differ from the bound spelling;
            # fall back to the bound AST only if its dependencies can be named.
            rewritten = bound_expression(expression)
            if any(decode(t["text"]) in hidden for t in _tokens(rewritten)):
                raise Unsupported("Hidden binding remains in a stage output")
        alias = item["alias"]
        if alias:
            outputs.append(rewritten + " AS " + ident(alias))
        else:
            outputs.append(rewritten)
    rendered.append(stage["keyword"] + (" DISTINCT " if stage["distinct"] else " ") + ", ".join(outputs))
    return "\n".join(rendered) + "\n", output_replacements


def render_label_partition_stage(use, stage, accesses, candidates, row_prefix, *, reserved_names=None):
    """Read selected label counts and retain the original online remainder.

    The fallback OPTIONAL is false for a covered key, hence emits exactly one
    null row per upstream row. This lets SUM(stored_count) preserve bag
    multiplicity without multiplying it by the uncovered label's fanout.
    """
    if __package__:
        from .index_candidate_partitions import RULE, _eligible_use
    else:
        from index_candidate_partitions import RULE, _eligible_use
    proof = use['label_partition']
    if proof.get('rule') != RULE:
        raise Unsupported('Unknown key-label partition rule')
    part = use.get('query_part') or use.get('shared_query_part')
    ids = use.get('candidate_ids', [])
    if not ids or len(ids) != len(use.get('reads', [])):
        raise Unsupported('Label partitions need one read per selected carrier')
    selected = [candidates[cid] for cid in ids]
    normalized = copy.deepcopy(use)
    normalized['reads'] = [normalized['reads'][0]]
    normalized['recoveries'][0]['reads'] = [0]
    if not _eligible_use(normalized, selected[0], part):
        raise Unsupported('Key-label partition OPTIONAL/COUNT proof is incomplete')
    read = use['reads'][0]
    for other in use['reads'][1:]:
        comparable = dict(other, covered_relationships=read['covered_relationships'])
        if other.get('covered_relationships') or comparable != read:
            raise Unsupported('Label partitions must cover one original region exactly once')
    domain = proof['label_domain']
    labels = []
    aliases = dict(use.get('aliases', {}))
    for item, output in zip(stage['items'], use['outputs']):
        its = _tokens(item['expression'])
        if output.get('kind') == 1 and len(its) == 1 and (
                its[0]['kind'] == 'word' or its[0]['text'].startswith(BT)):
            aliases[output['binding']] = decode(its[0]['text'])
    key = proof['key_binding']
    key_name = ident(aliases.get(key, key))
    contributions = []
    for candidate in selected:
        split = candidate.get('label_partition', {})
        validation = candidate.get('validation', {})
        if (split.get('rule') != RULE or split.get('parent_definition_key') != proof['parent_definition_key'] or
                split.get('label_domain') != domain or split.get('label') not in domain or
                candidate.get('kind') != 1 or candidate.get('storage', {}).get('kind') != 'vertex' or
                candidate.get('keys') != [split.get('key_binding')] or
                read['bindings'].get(key) != split.get('key_binding') or
                len(candidate.get('columns', [])) != 1 or candidate['columns'][0].get('kind') != 1 or
                next((n['labels'] for n in candidate['nodes'] if n['binding'] == split['key_binding']), []) != [split['label']] or
                validation.get('semantic_proof') != 'rule_checked_under_declared_contracts' or
                validation.get('source_binding') != 'passed'):
            raise Unsupported('Unvalidated or inconsistent label-partition carrier')
        label = split['label']
        access = accesses[candidate['id']]
        if access.get('native_kind') != 'vertex':
            raise Unsupported('Partial label counts currently require native vertex properties')
        # This path reads an already-bound key through the missing-value CASE;
        # it deliberately emits no new MATCH or WHERE for the partition.
        _, values, missing = read_access(candidate, read, access, row_prefix, aliases,
                                         presence_predicates=[])
        label_test = 'label(' + key_name + ') = ' + "'" + label.replace("'", "''") + "'"
        contributions.append('CASE WHEN ' + label_test + ' THEN CASE WHEN ' + missing +
                             ' THEN 0 ELSE ' + values[0] + ' END ELSE 0 END')
        labels.append(label)
    if len(set(labels)) != len(labels) or sorted(labels) != sorted(proof['covered_labels']):
        raise Unsupported('Label partitions overlap or disagree with the selected domain')
    remaining_labels = set(domain) - set(labels)
    transformed = copy.deepcopy(use)
    transformed.pop('label_partition')
    transformed.update(candidate_ids=[], definitions=[], reads=[], recoveries=[])
    transformed['aliases'] = aliases
    transformed['query_part'] = copy.deepcopy(part)
    transformed.pop('shared_query_part', None)
    rewritten_part = transformed['query_part']
    target = rewritten_part['clauses'][-1]
    if remaining_labels:
        selected_test = ' OR '.join('label(' + key_name + ') = ' + "'" + label.replace("'", "''") + "'"
                                    for label in labels)
        target.setdefault('predicates', []).append({
            'kind': 4, 'name': 'NOT', 'binding': '', 'children': [], 'type': 'BOOL',
            'cypher': 'NOT (' + selected_test + ')'})
    else:
        removed = set(target['relationships'])
        mapping = {old: new for new, old in enumerate(i for i in range(len(part['relationships'])) if i not in removed)}
        rewritten_part['relationships'] = [r for i, r in enumerate(part['relationships']) if i not in removed]
        rewritten_part['clauses'].pop()
        for clause in rewritten_part['clauses']:
            clause['relationships'] = [mapping[i] for i in clause['relationships']]
    transformed['remaining_relationships'] = list(range(len(rewritten_part['relationships'])))
    body, _ = render_stage(transformed, stage, accesses, candidates, row_prefix,
                           reserved_names=reserved_names)
    aggregate = use['recoveries'][0]['aggregate']
    original = replace_tokens(aggregate['cypher'], {}, aliases)
    recovered = zero_if_null('SUM(' + ' + '.join('(' + value + ')' for value in contributions) + ')')
    if remaining_labels:
        recovered = '(' + recovered + ') + ' + original
    replacements = {signature(original): recovered,
                    signature(aggregate['cypher']): recovered}
    return replace_tokens(body, replacements), replacements


def total_projection_expression(expression):
    """Small bound-AST whitelist; arithmetic/casts/unknown calls stay online."""
    if expression.get('kind') in (0, 1, 2, 3):
        return True
    return (expression.get('kind') == 4 and expression.get('name', '').upper() in
            {'CASE', '=', '<>', '<', '<=', '>', '>=', 'AND', 'OR', 'NOT', 'IS NULL', 'IS NOT NULL'}
            and all(total_projection_expression(c) for c in expression.get('children', [])))


def fuse_count_projections(query, choices, accesses):
    """Inline only proved single-row COUNT recovery into adjacent projections.

    Keep filters, DISTINCT, ORDER/LIMIT, MATCH, and all unproved or partial
    original expressions at their boundaries. The inlined values are total
    COUNT/presence expressions; dropping or repeating them cannot hide errors.
    """
    eligible = [source_part(u) for u in choices
                if single_outer_row(u) and not u.get('label_partition')
                and ((not u.get('demand_domain_read') and
                      all(accesses[c].get('native_kind') == 'vertex' for c in u['candidate_ids']))
                     or (u.get('demand_domain_read') and len(u['candidate_ids']) == 2 and
                         all(accesses[c].get('native_kind') == 'edge' for c in u['candidate_ids'])))
                and all(r['rule'] in ('R2a', 'R2b') for r in u['recoveries'])
                and all(e.get('kind') in (1, 5) for e in u.get('outputs', []))]
    # A total scalar projection between recovered stages can be inlined too.
    # Only bound, projection-only parts qualify: even a vertex-only MATCH or
    # an UNWIND must retain its original cardinality/scope boundary.
    for use in choices:
        for index, part in enumerate(use.get('grouping_context', {}).get('previous_parts', [])):
            if (part and not part.get('clauses') and not part.get('aggregates')
                    and not part.get('distinct') and not part.get('unsupported_reason')
                    and part.get('outputs') and all(total_projection_expression(e) for e in part['outputs'])):
                eligible.append(index)
    fused = []
    for index in sorted(set(eligible), reverse=True):
        stages = query_stages(query)
        if index + 1 >= len(stages):
            continue
        current, following = stages[index:index + 2]
        if (current['keyword'] != 'WITH' or current['distinct'] or
                _tokens(query[current['tail']:following['projection']])):
            continue
        replacements = {}
        for item in current['items']:
            if item['alias'] and signature(item['expression']) != signature(ident(item['alias'])):
                replacements[item['alias']] = item['expression']
        if not replacements:
            continue
        items = []
        names_preserved = True
        for item in following['items']:
            expression = item['expression']
            ts = _tokens(expression)
            for position in range(len(ts) - 1, -1, -1):
                token = ts[position]
                name = decode(token['text'])
                if (name in replacements and (token['kind'] == 'word' or token['text'].startswith(BT))
                        and (not position or ts[position - 1]['text'] != '.')
                        and (position + 1 == len(ts) or ts[position + 1]['text'] != '(')):
                    expression = expression[:token['begin']] + '(' + replacements[name] + ')' + expression[token['end']:]
            if item['alias']:
                expression += ' AS ' + ident(item['alias'])
            elif expression != item['expression']:
                original = _tokens(item['expression'])
                if len(original) != 1 or not (original[0]['kind'] == 'word' or original[0]['text'].startswith(BT)):
                    names_preserved = False
                    break
                expression += ' AS ' + ident(decode(original[0]['text']))
            items.append(expression)
        if not names_preserved:
            continue
        replacement = following['keyword'] + (' DISTINCT ' if following['distinct'] else ' ') + ', '.join(items) + '\n'
        query = query[:current['projection']] + replacement + query[following['tail']:]
        fused.append(index)
    return query, fused


def _render_union_query(original_query, branches, separators, choices, accesses, candidates,
                        stage_count, output_columns):
    """Rewrite independent branches using their bound source coordinates.

    Branch-local grouping, OPTIONAL boundaries and projection tails are handled
    by the ordinary renderer. No binding or Usage proof crosses a UNION edge.
    The original set/bag operators remain in their original order.
    """
    isolation = ensure_catalog_isolation(original_query)
    texts = [original_query[branch['begin']:branch['end']] for branch in branches]
    stages = [query_stages(text) for text in texts]
    if any(not items or items[-1]['keyword'] != 'RETURN' or
           any(item['keyword'] != 'WITH' for item in items[:-1]) for items in stages):
        raise Unsupported('UNION requires independent branches ending in RETURN')
    if stage_count is not None and sum(map(len, stages)) != stage_count:
        raise Unsupported('Lexical UNION branch boundaries differ from bound QueryParts')
    arity = len(stages[0][-1]['items'])
    if any(len(items[-1]['items']) != arity for items in stages):
        raise Unsupported('UNION branches have different result column arities')
    grouped, owners = {}, set()
    for use in choices:
        try:
            owner, branch, part = use['source'].rsplit('/', 2)
            branch, part = int(branch), int(part)
        except (ValueError, KeyError, AttributeError):
            raise Unsupported('UNION Usage requires owner/branch/part source coordinates')
        if not owner or not 0 <= branch < len(branches) or not 0 <= part < len(stages[branch]):
            raise Unsupported('UNION Usage refers to an unknown branch or QueryPart')
        owners.add(owner)
        query_part = use.get('query_part') or use.get('shared_query_part') or {}
        if query_part.get('source', use['source']) != use['source']:
            raise Unsupported('UNION Usage and its bound QueryPart have different source coordinates')
        # The single-branch renderer deliberately accepts only branch zero.
        # Normalize this local coordinate after checking the outer branch;
        # all bound expressions, aliases and proofs remain unchanged.
        grouped.setdefault(branch, []).append(dict(use, source=f'{owner}/0/{part}'))
    if len(owners) > 1:
        raise Unsupported('UNION choices must belong to one original query')
    # UNION names are established by the first branch. Restore a supplied wire
    # contract on every branch, including unchanged branches; this also keeps
    # per-branch ORDER BY aliases live. Without metadata, do not invent aliases:
    # an unaliased bound expression can have a public name different from its
    # lexical spelling. The normal pending output-contract check still applies.
    rewritten, evidence, required, read_count = [], [], set(), 0
    for branch, (text, items) in enumerate(zip(texts, stages)):
        result = render_query(text, grouped.get(branch, []), accesses, candidates,
                              stage_count=len(items), output_columns=output_columns)
        if result['status'] != 'rewritten':
            raise Unsupported(f"UNION branch {branch}: {result.get('reason', 'rewrite unsupported')}")
        rewritten.append(result['cypher'])
        required.update(result['requires'])
        read_count += result['read_use_count']
        for record in result['evidence']['stages']:
            record = dict(record, branch=branch)
            owner, _, part = record['source'].rsplit('/', 2)
            record['source'] = f'{owner}/{branch}/{part}'
            evidence.append(record)
    result_text = rewritten[0]
    for separator, text in zip(separators, rewritten[1:]):
        result_text += '\n' + original_query[separator['begin']:separator['end']] + '\n' + text
    ids = sorted(required)
    return {'status': 'rewritten', 'cypher': result_text, 'requires': ids, 'explicit_views': ids,
            'read_use_count': read_count,
            'evidence': {'proof': 'independent enumerator Usage proofs per UNION branch; original set/bag operators preserved',
                         'stages': evidence, 'catalog_isolation': isolation,
                         'union_all': [separator['all'] for separator in separators],
                         'output_contract': 'supplied' if output_columns is not None else 'pending_baseline_wire_metadata',
                         'full_query_replanned': False, 'execution_equivalence': 'must_be_checked_separately'}}


def render_query(original_query, choices, accesses, candidates, *, stage_count=None, output_columns=None,
                 retain_zero_weight_presence=()):
    """Return rewritten whole-query Cypher or a diagnostic, never partial SQL.

    accesses[cid] = {row_label, key_relationship_types:[row->key...],
                     value_properties:[...]}.
    choices contain complete Usage objects with query_part/shared_query_part.
    """
    try:
        retained_presence = set(retain_zero_weight_presence)
        failure = next((use['native_lowering_error'] for use in choices
                        if use.get('native_lowering_error')), None)
        if failure is not None:
            raise Unsupported('Native physical Usage lowering failed: ' + failure)
        branches, separators = union_branches(original_query)
        if separators:
            if retained_presence:
                raise Unsupported('Presence variants require one complete non-UNION query')
            return _render_union_query(original_query, branches, separators, choices, accesses,
                                       candidates, stage_count, output_columns)
        isolation = ensure_catalog_isolation(original_query)
        stages = query_stages(original_query)
        reserved_names = {decode(token["text"]) for token in _tokens(original_query)
                          if token["kind"] == "word" or token["text"].startswith(BT)}
        if stage_count is not None and len(stages) != stage_count:
            raise Unsupported("Lexical projection boundaries differ from bound QueryParts")
        prefixes = [u for u in choices if u.get("scope") == "prefix"]
        if len(prefixes) > 1:
            raise Unsupported("Only one materialized prefix can feed a query")
        local = [u for u in choices if u.get("scope") == "local"]
        if len(local) + len(prefixes) != len(choices):
            raise Unsupported("Unknown Usage scope")
        if any(source not in {u['source'] for u in local} for source, _ in retained_presence):
            raise Unsupported('Presence variant references an unknown local Usage')
        parts = [source_part(u) for u in local]
        if len(parts) != len(set(parts)):
            raise Unsupported("Same-stage uses must be a single jointly proved Usage")
        cut = prefixes[0]["replaced_through_part"] if prefixes else -1
        if any(part <= cut or part >= len(stages) for part in parts):
            raise Unsupported("Local use overlaps the prefix or an unknown stage")
        edits, evidence = [], []
        for use in local:
            part = source_part(use)
            stage = dict(stages[part])
            next_begin = stages[part + 1]["begin"] if part + 1 < len(stages) else len(original_query)
            stage['projection_tail'] = original_query[stage['tail']:next_begin]
            body, tail_replacements = render_stage(use, stage, accesses, candidates, f"__iv_read_{part}",
                reserved_names=reserved_names,
                retain_zero_weight_presence={readno for source, readno in retained_presence
                                             if source == use['source']})
            edits.append((stage["begin"], stage["tail"], body))
            # ORDER/WHERE after a projection may repeat the aggregate itself.
            next_begin = stages[part + 1]["begin"] if part + 1 < len(stages) else len(original_query)
            tail = original_query[stage["tail"]:next_begin]
            corrected = replace_tokens(tail, tail_replacements)
            if corrected != tail:
                edits.append((stage["tail"], next_begin, corrected))
            evidence.append({"stage": part, "scope": "local", "source": use["source"],
                             "rules": [r["rule"] for r in use.get("recoveries", [])],
                             "candidate_ids": use["candidate_ids"]})
            if (len(use.get('candidate_ids', [])) == 1 and
                    partition_read_after_distinct(use, candidates[use['candidate_ids'][0]], accesses[use['candidate_ids'][0]])):
                evidence[-1]['partition_lookup_after_distinct'] = True
        rewritten = original_query
        for begin, end, replacement in sorted(edits, reverse=True):
            rewritten = rewritten[:begin] + replacement + rewritten[end:]
        if prefixes:
            use = prefixes[0]
            if len(use.get("candidate_ids", [])) != 1 or cut >= len(stages):
                raise Unsupported("Malformed prefix use")
            suffix = original_query[stages[cut]["tail"]:]
            residual = use["residual_query"]
            # The core legitimately restores unaliased projected expressions
            # under quoted result names, and rewrites this boundary's ORDER BY
            # accordingly. Compare lexical tails with that precise alias map;
            # later MATCH/WITH stages must still be unchanged. Requiring raw
            # suffix bytes rejected valid generalized BI4/BI6 prefixes.
            residual_stages = query_stages(residual)
            remaining_stages = len(stages) - cut - 1
            restored = len(residual_stages) - remaining_stages - 1
            if restored < 0:
                raise Unsupported("Prefix residual has too few projection boundaries")
            original_next = stages[cut + 1]["begin"] if remaining_stages else len(original_query)
            residual_next = residual_stages[restored + 1]["begin"] if remaining_stages else len(residual)
            original_head = original_query[stages[cut]["tail"]:original_next]
            residual_tail = residual_stages[restored]["tail"]
            residual_head = residual[residual_tail:residual_next]
            names = [item["alias"] or item["expression"] for item in stages[cut]["items"]]
            renamed_head = rename_projection_tail(original_head, stages[cut]["items"], names)
            if (signature(residual_head) not in (signature(original_head), signature(renamed_head)) or
                    signature(residual[residual_next:]) != signature(original_query[original_next:])):
                raise Unsupported("Prefix residual does not retain the original later-stage suffix")
            rewritten_suffix = original_query[stages[cut]["tail"]:]
            for begin, end, replacement in sorted(edits, reverse=True):
                start = stages[cut]["tail"]
                if begin < start:
                    raise Unsupported("Local replacement crosses prefix boundary")
                rewritten_suffix = rewritten_suffix[:begin - start] + replacement + rewritten_suffix[end - start:]
            residual = (residual[:residual_tail] + residual_head +
                        rewritten_suffix[len(original_head):])
            cid = use["candidate_ids"][0]
            candidate = candidates[cid]
            presence_predicates = [] if accesses[cid].get('presence_count_property') else None
            pats, values, _ = read_access(candidate, use["reads"][0], accesses[cid],
                                       fresh_name("__iv_prefix", reserved_names), {},
                                       [f"key_{i}" for i in range(len(candidate["keys"]))],
                                       presence_predicates=presence_predicates)
            projections = [f"key_{i}" for i in range(len(candidate["keys"]))]
            projections.extend(value + f" AS value_{i}" for i, value in enumerate(values))
            rewritten = ("MATCH " + ", ".join(pats) +
                         ("\nWHERE " + " AND ".join(presence_predicates) if presence_predicates else '') +
                         "\nWITH " + ", ".join(projections) + "\n" + residual)
            evidence.insert(0, {"stage": cut, "scope": "prefix", "source": use["source"],
                                "candidate_ids": [cid]})
        if not prefixes:
            rewritten, fused = fuse_count_projections(rewritten, local, accesses)
            for item in evidence:
                if item['stage'] in fused:
                    item['projection_fused_into_next'] = True
        if output_columns is not None:
            final = query_stages(rewritten)[-1]
            if final["keyword"] != "RETURN" or len(final["items"]) != len(output_columns):
                raise Unsupported("Original result column arity differs from rewritten RETURN")
            projections = []
            names = [column["name"] if isinstance(column, dict) else column
                     for column in output_columns]
            tail = rename_projection_tail(rewritten[final["tail"]:], final["items"], names)
            for item, name in zip(final["items"], names):
                separator = ("\n AS " if any(kind == "comment" and token.startswith("//")
                                               for kind, token in cypher_tokens(item["expression"])) else " AS ")
                projections.append(item["expression"] + separator + ident(name))
            # Result names may contain binder identities for an originally
            # unaliased expression. Preserve the actual public baseline names.
            rewritten = (rewritten[:final["projection"]] + "RETURN " +
                         ("DISTINCT " if final["distinct"] else "") + ", ".join(projections) +
                         "\n" + tail)
        removed_names = []
        if choices:
            rewritten, removed_names = anonymous_unused_relationships(rewritten)
        ids = sorted({cid for u in choices for cid in u["candidate_ids"]})
        return {"status": "rewritten", "cypher": rewritten, "requires": ids, "explicit_views": ids,
                "read_use_count": sum(len(u["reads"]) for u in choices),
                "evidence": {"proof": "atomic enumerator Usage under declared contracts; QueryPart and OPTIONAL boundaries preserved; unfiltered uncorrelated mandatory joins may commute",
                             "stages": evidence, "catalog_isolation": isolation, "full_query_replanned": False,
                             "unused_relationship_names_removed": removed_names,
                             "execution_equivalence": "must_be_checked_separately"}}
    except (Unsupported, KeyError, IndexError, TypeError, ValueError) as error:
        return {"status": "unsupported", "reason": str(error)}


def render_query_variants(original_query, choices, accesses, candidates, *, stage_count=None,
                          output_columns=None):
    """Render bounded physical alternatives for the same verified Usage.

    Zero-weight COUNT rows may be retained without changing the result, but
    they can make residual joins expensive. Neither retaining every presence
    test nor dropping every test dominates: a late predicate may require an
    extra property lookup while a selective starting predicate saves joins.
    Enumerate all subsets of at most two proved removable tests and let the
    independent whole-query estimator choose. No costs or rewrite results
    participate here. Read coordinates, not physical index IDs, identify tests.

    The first alternative preserves render_query's unfiltered default. Every
    returned alternative retains the guarded SUM and identical read regions.
    """
    options = {'stage_count': stage_count, 'output_columns': output_columns}
    base = render_query(original_query, choices, accesses, candidates, **options)
    if base.get('status') != 'rewritten' or union_branches(original_query)[1]:
        return [base]
    stages, eligible = query_stages(original_query), []
    for use in choices:
        if use.get('scope') != 'local':
            continue
        part = source_part(use)
        stage = dict(stages[part])
        next_begin = stages[part + 1]['begin'] if part + 1 < len(stages) else len(original_query)
        stage['projection_tail'] = original_query[stage['tail']:next_begin]
        for readno in sorted(zero_weight_presence_reads(use, stage, candidates, accesses)):
            eligible.append({'source': use['source'], 'read_index': readno,
                             'candidate_id': use['candidate_ids'][readno],
                             'bindings': copy.deepcopy(use['reads'][readno]['bindings'])})
    if not eligible:
        return [base]
    # The proof is deliberately restricted to one global COUNT with at most
    # two factors. Keep this outer bound explicit if its scope grows later.
    if len(eligible) > 2:
        raise ValueError('Presence variant proof exceeded the two-factor bound')
    variants, seen = [], set()
    for mask in range(1 << len(eligible)):
        retained = [(row['source'], row['read_index']) for i, row in enumerate(eligible)
                    if mask & (1 << i)]
        result = (base if not mask else render_query(original_query, choices, accesses, candidates,
                  retain_zero_weight_presence=retained, **options))
        if result.get('status') != 'rewritten':
            raise ValueError('A proved presence variant could not be rendered: ' + result.get('reason', 'unknown'))
        if result['cypher'] in seen:
            continue
        seen.add(result['cypher'])
        result['evidence']['zero_weight_presence_variant'] = {
            'proof': 'global COUNT recovered by guarded SUM of at most two nonnegative COUNT factors',
            'eligible_reads': copy.deepcopy(eligible),
            'retained_reads': [{'source': source, 'read_index': readno} for source, readno in retained],
            'subset_mask': mask, 'enumerated_subsets': 1 << len(eligible),
            'comparison': '<> 0', 'uses_costs': False}
        variants.append(result)
    return variants
