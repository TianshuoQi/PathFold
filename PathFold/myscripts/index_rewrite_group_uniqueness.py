"""Conservative proof that a recovered COUNT has one outer row per group.

No benchmark names, manual SQL or measurements enter this proof. Missing
contracts keep the original SUM regrouping, including parallel-edge bags.
"""
import json


def expression_key(expression):
    return json.dumps({k: v for k, v in expression.items() if k != 'cypher'}, sort_keys=True)


def partition_read_after_distinct(use, candidate, access):
    """A unique optional count lookup can follow deduplication of its keys.

    R2partition already proves disjoint counted sets and names every key that
    must survive. This additional proof only moves its final lookup: the
    remaining outer bag is deduplicated before reading the unique summary.
    Parallel existing edges and predicates depending on discarded bindings do
    not satisfy this contract.
    """
    part = use.get('query_part') or use.get('shared_query_part', {})
    reads, recipes = use.get('reads', []), use.get('recoveries', [])
    if (len(reads) != 1 or len(recipes) != 1 or recipes[0].get('rule') != 'R2partition'
            or not reads[0].get('optional') or reads[0].get('match_predicates')
            or candidate.get('storage', {}).get('unique_key') is not True
            or access.get('native_kind') not in ('vertex', 'derived_edge')
            or candidate.get('storage', {}).get('kind') != access.get('native_kind')):
        return False
    clauses = part.get('clauses', [])
    covered = set(reads[0].get('covered_relationships', []))
    if (not clauses or not clauses[-1].get('optional') or not covered
            or covered != set(clauses[-1].get('relationships', []))
            or clauses[-1].get('predicates')):
        return False
    retained = set(recipes[0].get('deduplicate_bindings', []))
    bound = set(clauses[-1].get('bound_before', [])) | set(part.get('input_bindings', []))
    keys = candidate.get('keys', [])
    inverse = {canonical: original for original, canonical in reads[0].get('bindings', {}).items()}
    return bool(keys) and all(inverse.get(key) in retained & bound for key in keys)


def single_materialized_row(use, candidates, accesses):
    """Prove a mandatory full-region COUNT read is already one row per group.

    A native vertex or freshly grouped derived edge has one physical row per
    typed key. When those exact graph keys are the query's complete grouping
    key, summing the one stored COUNT again is redundant. Do not infer physical
    key uniqueness for a property on a potentially parallel existing edge.
    """
    part = use.get('query_part') or use.get('shared_query_part', {})
    reads, ids = use.get('reads', []), use.get('candidate_ids', [])
    recipes, group = use.get('recoveries', []), use.get('group_by', [])
    if (use.get('singleton_empty_input') is not True
            or len(reads) != 1 or len(ids) != 1 or reads[0].get('optional')
            or part.get('input_bindings') or use.get('remaining_relationships')
            or not group or not recipes or len(recipes) != len(part.get('aggregates', []))
            or any(r.get('rule') not in ('R2a', 'R2b') or r.get('reads') != [0] for r in recipes)
            or any(c.get('optional') for c in part.get('clauses', []))):
        return False
    candidate, access = candidates.get(ids[0], {}), accesses.get(ids[0], {})
    storage = candidate.get('storage', {})
    if (storage.get('unique_key') is not True
            or access.get('native_kind') not in ('vertex', 'derived_edge')
            or storage.get('kind') != access.get('native_kind')
            or candidate.get('validation', {}).get('source_binding') != 'passed'
            or candidate.get('validation', {}).get('semantic_proof') != 'rule_checked_under_declared_contracts'):
        return False
    key_domains = {n['binding']: n.get('labels', []) for n in candidate.get('nodes', [])}
    keys = candidate.get('keys', [])
    if not keys or any(len(key_domains.get(k, [])) != 1 for k in keys):
        return False
    query_keys = [q for q, c in reads[0].get('bindings', {}).items() if c in keys]
    if (len(query_keys) != len(keys) or len(set(query_keys)) != len(keys)
            or {reads[0]['bindings'][q] for q in query_keys} != set(keys)):
        return False
    if (len(group) != len(keys) or any(e.get('kind') != 1 or
            not (e.get('type') == 'NODE' or e.get('type', '').startswith('NODE(')) for e in group)
            or {e.get('binding') for e in group} != set(query_keys)):
        return False
    relationships, nodes = part.get('relationships', []), part.get('nodes', [])
    if set(reads[0].get('covered_relationships', [])) != set(range(len(relationships))):
        return False
    covered_nodes = {nodes[r[side]]['binding'] for r in relationships for side in ('source', 'destination')}
    if any(n['binding'] not in set(query_keys) | covered_nodes for n in nodes):
        return False
    def dependencies(expression):
        result = {expression['binding']} if expression.get('binding') else set()
        for child in expression.get('children', []):
            result.update(dependencies(child))
        return result
    return all(dependencies(p) <= set(query_keys) for p in use.get('remaining_filters', []))


def single_outer_row(use):
    context = use.get('grouping_context', {})
    part = use.get('query_part') or use.get('shared_query_part', {})
    group = use.get('group_by', [])
    reads = use.get('reads', [])
    recipes = use.get('recoveries', [])
    domain = bool(use.get('demand_domain_read'))
    if (not context or not group or not reads or (len(reads) != 1 and not domain) or not reads[0].get('optional')
            or not recipes or any(r['rule'] not in ('R2a', 'R2b', 'R2c') for r in recipes)
            or len(recipes) != len(part.get('aggregates', []))):
        return False
    # Graph grouping identities survive aliasing; an arbitrary scalar property
    # is not a node key. The previous aggregation proves input bag uniqueness
    # only when every one of its grouping expressions is still a group key.
    groups = {expression_key(e) for e in group}
    if part.get('input_bindings'):
        previous_parts = context.get('previous_parts') or [context.get('previous_part', {})]
        retained = set(groups)
        input_unique = False
        for previous in reversed(previous_parts):
            if not previous:
                break
            retained &= {expression_key(e) for e in previous.get('outputs', [])}
            if previous.get('aggregates'):
                previous_keys = {expression_key(e) for e in previous.get('group_by', [])}
                input_unique = bool(previous_keys) and previous_keys <= retained
                break
            if previous.get('relationships') or previous.get('unsupported_reason'):
                break
        if not input_unique:
            return False
    known = {e['binding'] for e in group if e.get('kind') == 1 and
             (e.get('type') == 'NODE' or e.get('type', '').startswith('NODE('))}
    known_edges = {e['binding'] for e in group if e.get('kind') == 1 and
                   (e.get('type') == 'REL' or e.get('type', '').startswith('REL('))}
    nodes = part.get('nodes', [])
    by_name = {n['binding']: n for n in nodes}
    constraints = context.get('constraints', {})
    for predicate in part.get('predicates', []):
        if predicate.get('kind') != 4 or predicate.get('name') != '=' or len(predicate.get('children', [])) != 2:
            continue
        for prop, value in (predicate['children'], list(reversed(predicate['children']))):
            if (prop.get('kind') != 2 or value.get('kind') not in (0, 3)
                    or (value.get('kind') == 0 and value.get('nullable'))
                    or prop.get('type') != value.get('type')):
                continue
            labels = by_name.get(prop.get('binding'), {}).get('labels', [])
            if (len(labels) == 1 and prop['name'] in constraints.get('unique_properties', {}).get(labels[0], [])
                    and prop['name'] in constraints.get('non_null_properties', {}).get(labels[0], [])):
                known.add(prop['binding'])
    remaining = set(use.get('remaining_relationships', []))
    if any(c.get('optional') and remaining.intersection(c['relationships']) for c in part.get('clauses', [])):
        return False
    edges = []
    for index in remaining:
        edge = part['relationships'][index]
        if edge.get('recursive'):
            return False
        proof = next((p for p in constraints.get('relationships', [])
                      if set(p['types']) == set(edge['types'])), {})
        if not edge.get('directed', True):
            # The ordered endpoints and retained relationship identity fix
            # one orientation. Do not assume self-loop traversal multiplicity.
            if edge['binding'] not in known_edges or not proof.get('no_self_loops'):
                return False
        elif not any(proof.get(k) for k in ('unique_endpoints', 'at_most_one_outgoing', 'at_most_one_incoming')):
            return False
        edges.append((nodes[edge['source']]['binding'], nodes[edge['destination']]['binding'], proof))
    changed = True
    while changed:
        before = set(known)
        for source, target, proof in edges:
            if source in known and proof.get('at_most_one_outgoing'):
                known.add(target)
            if target in known and proof.get('at_most_one_incoming'):
                known.add(source)
        changed = before != known
    if any(source not in known or target not in known for source, target, _ in edges):
        return False
    # A disconnected scan can multiply the input even with no residual edges.
    covered = set(reads[0]['covered_relationships'])
    hidden = {nodes[part['relationships'][i][side]]['binding']
              for i in covered for side in ('source', 'destination')}
    if any(n['binding'] not in known and n['binding'] not in hidden for n in nodes):
        return False
    return True
