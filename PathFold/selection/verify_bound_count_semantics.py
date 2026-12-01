"""Independently verify finite implicit COUNT rewrites from bound identities.

No graph database is opened. Every public count occurrence is expanded into a
fresh copy of its actual FILL source, sharing only its ordered keys. The whole
expanded multigraph, including residual relationships and isolated nodes, must
be isomorphic to the original bound COUNT query. Unknown syntax fails closed.
"""
from __future__ import annotations

import argparse
from collections import Counter
import copy
import json
from pathlib import Path

import yaml

from selection.audit_plan_reachability import digest, load, write_json
from selection.count_graph_semantics import build_count_catalog, exact_graph_isomorphism


class Unproved(ValueError):
    """A missing contract or unsupported shape; never a semantic success."""


def require(condition, message):
    if not condition:
        raise Unproved(message)


def expr_key(e):
    """Expression meaning; wire aliases/aggregate unique names are not owners."""
    if e is None:
        return None
    return (e.get('kind'), e.get('type'), e.get('function'), e.get('distinct'),
            e.get('owner_uid'), e.get('property'),
            tuple(sorted(e.get('table_ids', []))),
            json.dumps(e.get('literal'), sort_keys=True),
            tuple(expr_key(c) for c in e.get('children', [])),
            tuple((expr_key(a['when']), expr_key(a['then'])) for a in e.get('alternatives', [])),
            expr_key(e.get('else')))


def zero(e):
    return bool(e and e.get('kind') == 'LITERAL' and e.get('type') == 'INT64'
                and not e.get('unsupported') and not e.get('children')
                and e.get('literal', {}).get('is_null') is False
                and e['literal'].get('text') == '0')


def unwrap_zero(e):
    """Accept precisely CASE WHEN x IS NULL THEN 0 ELSE x END."""
    guarded = False
    while e and e.get('kind') == 'CASE_ELSE':
        require(not e.get('unsupported') and e.get('type') == 'INT64', 'Unsupported CASE type')
        alts = e.get('alternatives', [])
        require(len(alts) == 1 and zero(alts[0]['then']), 'Unsupported CASE value')
        condition = alts[0]['when']
        require(condition.get('kind') == 'IS_NULL' and condition.get('type') == 'BOOL'
                and not condition.get('unsupported') and len(condition.get('children', [])) == 1,
                'CASE is not an exact null-to-zero guard')
        require(expr_key(condition['children'][0]) == expr_key(e.get('else')),
                'CASE null test and ELSE refer to different bound expressions')
        e = e['else']
        guarded = True
    return e, guarded


def factors(e):
    e, _ = unwrap_zero(e)
    require(isinstance(e, dict) and not e.get('unsupported'), 'Unsupported count operand')
    require(e.get('type') == 'INT64', 'Count operand is not INT64')
    if e.get('function') == '*':
        require(e.get('kind') == 'SCALAR_FUNCTION', 'Product is not a scalar function')
        require(len(e.get('children', [])) == 2, 'Count product is not binary')
        return [f for c in e['children'] for f in factors(c)]
    require(e.get('kind') == 'PROPERTY' and not e.get('children'),
            'SUM operand is not a product of public count properties')
    require(e.get('owner_uid') and e.get('property'), 'Property lacks unique owner')
    return [e]


def aggregate(e):
    e, guarded = unwrap_zero(e)
    require(e and not e.get('unsupported') and e.get('kind') == 'AGGREGATE_FUNCTION',
            'Output is not a global aggregate')
    require(e.get('type') == 'INT64' and e.get('distinct') is False,
            'Aggregate is not ordinary INT64')
    children = e.get('children', [])
    if e.get('function') in ('COUNT', 'COUNT_STAR') and not children:
        return dict(kind='count', factors=[], empty_zero='COUNT_star')
    require(e.get('function') == 'SUM' and len(children) == 1,
            'Aggregate is outside weighted COUNT scope')
    return dict(kind='sum', factors=factors(children[0]),
                empty_zero='explicit_zero_guard' if guarded else 'nonnullable_count_operand_SUM')


def conjuncts(e):
    if e is None:
        return []
    if e.get('kind') == 'AND' or e.get('function') == 'AND':
        require(not e.get('unsupported') and e.get('type') == 'BOOL'
                and len(e.get('children', [])) == 2, 'Malformed AND')
        return [p for c in e['children'] for p in conjuncts(c)]
    return [e]


def verify_predicates(predicates, fs):
    """Removing zero-weight rows preserves an ordinary global SUM."""
    allowed = {expr_key(f) for f in fs}
    checked = []
    for p in predicates:
        require(not p.get('unsupported') and p.get('type') == 'BOOL' and (p.get('kind') == 'NOT_EQUALS'
                or p.get('function') == 'NOT_EQUALS'), 'Non-presence predicate')
        children = p.get('children', [])
        require(len(children) == 2, 'Malformed presence predicate')
        value = children[0] if zero(children[1]) else children[1] if zero(children[0]) else None
        require(value is not None and expr_key(value) in allowed,
                'Presence predicate does not reference a weighted count owner')
        checked.append(dict(owner_uid=value['owner_uid'], property=value['property']))
    return checked


def table_names(entity):
    names = tuple(sorted(t['name'] for t in entity['tables']))
    require(names and len(names) == len(set(names)), 'Empty or duplicate table domain')
    require(sorted(t['id'] for t in entity['tables']) == sorted(entity['table_ids']),
            'Table names and IDs disagree')
    return names


def graph_from_entities(nodes, relationships):
    graph = dict(nodes={}, edges=[])
    node_entities, rel_entities = {}, {}
    for n in nodes:
        require(n.get('kind') == 'NODE' and not n.get('unsupported'), 'Unsupported graph node')
        uid = n['uid']
        labels = table_names(n)
        require(uid not in graph['nodes'] or graph['nodes'][uid] == labels, 'Inconsistent node domain')
        require(uid not in node_entities or node_entities[uid] == n, 'Inconsistent repeated node identity')
        graph['nodes'][uid] = labels
        node_entities[uid] = n
    for r in relationships:
        require(r.get('kind') == 'REL' and not r.get('recursive') and not r.get('unsupported'),
                'Unsupported source relationship')
        require(r['direction'] in ('SINGLE', 'BOTH'), 'Unknown relationship direction')
        require(r['src'] in graph['nodes'] and r['dst'] in graph['nodes'], 'Unbound relationship endpoint')
        require(r['uid'] not in node_entities, 'Node and relationship share a unique identity')
        edge = dict(uid=r['uid'], src=r['src'], dst=r['dst'], types=table_names(r),
                    directed=r['direction'] == 'SINGLE')
        if r['uid'] in rel_entities:
            require(rel_entities[r['uid']] == r, 'Inconsistent repeated relationship identity')
            continue
        rel_entities[r['uid']] = r
        graph['edges'].append(edge)
    return graph, node_entities, rel_entities


def statement_state(statement):
    require(isinstance(statement, dict) and not statement.get('unsupported'), 'Missing bound statement')
    require(not statement.get('pre_parts') and not statement.get('pre_expressions')
            and not statement.get('post_query') and not statement.get('union_all'), 'Multi-stage/UNION scope')
    singles = statement.get('single_queries', [])
    require(len(singles) == 1 and len(singles[0].get('parts', [])) == 1, 'Expected one query part')
    part = singles[0]['parts'][0]
    require(part['updating_clause_count'] == 0 and part.get('predicate') is None,
            'Updates or post-aggregate predicates')
    nodes, relationships, predicates, available = [], [], [], set()
    for clause in part['reading_clauses']:
        require(not clause.get('unsupported') and clause.get('kind') == 'MATCH' and clause.get('optional') is False,
                'Non-mandatory reading clause')
        for graph in clause['graphs']:
            require(not graph.get('unsupported'), 'Unsupported query graph')
            nodes.extend(graph['nodes'])
            relationships.extend(graph['relationships'])
            available.update(e['uid'] for e in graph['nodes'] + graph['relationships'])
        clause_predicates = conjuncts(clause.get('predicate'))
        def check_scope(expression):
            if expression.get('owner_uid') is not None:
                require(expression['owner_uid'] in available, 'Predicate references a later or unbound graph owner')
            for child in expression.get('children', []):
                check_scope(child)
            for alternative in expression.get('alternatives', []):
                check_scope(alternative['when'])
                check_scope(alternative['then'])
            if expression.get('else') is not None:
                check_scope(expression['else'])
        for expression in clause_predicates:
            check_scope(expression)
        predicates.extend(clause_predicates)
    graph, ns, rs = graph_from_entities(nodes, relationships)
    p = part.get('projection')
    require(p and p.get('distinct') is False and not p.get('group_by') and not p.get('order_by')
            and p.get('skip') is None and p.get('limit') is None, 'Not a plain global aggregate')
    require(len(p['expressions']) == len(p['aggregates']) == 1, 'Expected one COUNT output')
    projected = aggregate(p['expressions'][0])
    computed = aggregate(p['aggregates'][0])
    require(unwrap_zero(p['expressions'][0])[0]['uid'] == unwrap_zero(p['aggregates'][0])[0]['uid'],
            'Projected aggregate is not the registered aggregate binding')
    require(projected['kind'] == computed['kind'] and
            [expr_key(f) for f in projected['factors']] == [expr_key(f) for f in computed['factors']],
            'Projected aggregate differs from bound computed aggregate')
    return dict(graph=graph, nodes=ns, relationships=rs, predicates=predicates,
                aggregate=projected, projection=p)


def state_key(state):
    """Exact semantic continuity across observer snapshots, independent of ordering."""
    return dict(nodes=sorted(state['graph']['nodes'].items()),
        edges=sorted((e['uid'], e['src'], e['dst'], tuple(e['types']), e['directed'])
                     for e in state['graph']['edges']),
        predicates=sorted((expr_key(p) for p in state['predicates']), key=repr),
        output=expr_key(state['projection']['expressions'][0]))


def original_scope_graph(enumeration, query_id):
    """Fix WALK and independent relationship occurrence premises explicitly."""
    parts = [p for key, p in enumeration['query_parts'].items() if key.startswith(query_id + '/')]
    require(len(parts) == 1, 'Original enumeration contains multiple query parts')
    part = parts[0]
    require(not any(part.get(k) for k in ('unsupported_reason', 'input_bindings', 'distinct',
        'group_by', 'predicates', 'forbid_edge_reuse', 'edge_identity_predicates')),
        'Original query has unproved cross-binding restrictions')
    edges = part['relationships']
    covered = []
    for clause in part['clauses']:
        require(not clause.get('optional') and not clause.get('predicates')
                and len(clause.get('relationships', [])) == 1,
                'Original query is not one independent mandatory edge per MATCH')
        covered.extend(clause['relationships'])
    require(sorted(covered) == list(range(len(edges))), 'Original MATCH clauses do not partition relationship occurrences')
    nodes = {n['binding']: tuple(n['labels']) for n in part['nodes']}
    require(len(nodes) == len(part['nodes']), 'Duplicate original node identity')
    result = []
    for edge in edges:
        require(not edge.get('recursive') and edge.get('path_semantics') == 'WALK'
                and edge['lower_bound'] == edge['upper_bound'] == 1,
                'Original relationship is not fixed-hop WALK')
        result.append(dict(uid=edge['binding'], src=part['nodes'][edge['source']]['binding'],
            dst=part['nodes'][edge['destination']]['binding'], types=tuple(edge['types']),
            directed=edge['directed']))
    require(len({r['uid'] for r in result}) == len(result), 'Repeated original relationship binding')
    return dict(nodes=nodes, edges=result)


class Verifier:
    def __init__(self, catalog, schema):
        self.catalog = catalog
        self.properties = {}
        self.carriers = {}
        for cid, definition in catalog.items():
            key = (definition['table'], definition['property'])
            require(key not in self.properties, 'Ambiguous count property ownership')
            self.properties[key] = definition
            if definition['storage_kind'] == 'derived_edge':
                require(definition['table'] not in self.carriers, 'Ambiguous derived carrier ownership')
                self.carriers[definition['table']] = definition
        self.edge_domains = {}
        for table in schema['schema']['edge_types']:
            self.edge_domains[table['type_name']] = {
                (e['source_vertex'], e['destination_vertex']) for e in table['vertex_type_pair_relations']}

    def canonical_graph(self, graph):
        graph = copy.deepcopy(graph)
        for e in graph['edges']:
            require(len(e['types']) == 1, 'Multiple relationship type alternatives')
            left, right = graph['nodes'][e['src']], graph['nodes'][e['dst']]
            require(len(left) == len(right) == 1, 'Multiple node type alternatives')
            domains = self.edge_domains.get(e['types'][0])
            require(domains is not None, 'Source relationship has no schema domain')
            forward, reverse = (left[0], right[0]) in domains, (right[0], left[0]) in domains
            require(forward if e['directed'] else forward or reverse, 'Impossible source edge direction/domain')
            # With disjoint endpoint types and one physical direction, BOTH
            # and that legal direction denote exactly the same matches.
            if left != right and forward != reverse:
                e['directed'] = False
        return graph

    def expand(self, state):
        graph = copy.deepcopy(state['graph'])
        fs = state['aggregate']['factors']
        evidence, weighted_carriers = [], set()
        counts = Counter()
        for i, f in enumerate(fs):
            owner = f['owner_uid']
            entity = state['nodes'].get(owner) or state['relationships'].get(owner)
            require(entity is not None, 'Count factor owner is not bound in the current graph: ' + owner)
            tables = table_names(entity)
            require(len(tables) == 1, 'Count owner has multiple possible tables')
            definition = self.properties.get((tables[0], f['property']))
            require(definition is not None, 'Factor is not a checked public COUNT property')
            require(sorted(f['table_ids']) == sorted(entity['table_ids']), 'Factor property table differs from its owner')
            if definition['storage_kind'] == 'vertex':
                require(owner in state['nodes'] and len(definition['keys']) == 1,
                        'NODE count bound to a non-node owner')
                require(definition.get('default_zero') is True, 'NODE count lacks checked zero default')
                bindings = {definition['keys'][0]: owner}
            else:
                require(owner in state['relationships'] and entity['direction'] == 'SINGLE'
                        and len(definition['keys']) == 2, 'REL count lacks an ordered pair carrier')
                bindings = dict(zip(definition['keys'], (entity['src'], entity['dst'])))
                weighted_carriers.add(owner)
            for name, labels in definition['nodes'].items():
                if name in bindings:
                    require(tuple(labels) == tuple(graph['nodes'][bindings[name]]), 'FILL key domain differs from bound owner')
                else:
                    fresh = f'@factor:{i}:node:{name}'
                    require(fresh not in graph['nodes'], 'Fresh binding collision')
                    bindings[name] = fresh
                    graph['nodes'][fresh] = tuple(labels)
            new_edges = []
            for j, source in enumerate(definition['edges']):
                edge = dict(source, uid=f'@factor:{i}:edge:{j}',
                            src=bindings[source['src']], dst=bindings[source['dst']])
                graph['edges'].append(edge)
                new_edges.append(edge['uid'])
            counts[definition['id']] += 1
            evidence.append(dict(occurrence=i, candidate_id=definition['id'], owner_uid=owner,
                property=f['property'], key_bindings={k: bindings[k] for k in definition['keys']},
                expanded_relationships=new_edges))
        residual = []
        for edge in state['graph']['edges']:
            if any(t in self.carriers for t in edge['types']):
                require(edge['uid'] in weighted_carriers,
                        'Unweighted carrier imposes an unproved presence constraint: ' + edge['uid'])
            else:
                residual.append(edge['uid'])
        graph['edges'] = [e for e in graph['edges'] if e['uid'] not in weighted_carriers]
        predicates = verify_predicates(state['predicates'], fs)
        return self.canonical_graph(graph), dict(factors=evidence, factor_counts=dict(counts),
            residual_relationship_uids=residual, presence_predicates=predicates,
            empty_input_contract=state['aggregate']['empty_zero'])

    def prove_state(self, state, original):
        expanded, evidence = self.expand(state)
        mapping = exact_graph_isomorphism(expanded, original)
        require(mapping is not None, 'Expanded actual query is not isomorphic to the original COUNT graph')
        evidence['expanded_to_original_node_mapping'] = mapping
        evidence['expanded_graph'] = expanded
        return evidence


def verify_logical(plan, state, verifier):
    """Validate the actual unary plan, including value scope and scan direction.

    Logical entity declarations do not themselves materialize their bindings:
    EDGE produces a relationship, GET_V binds its selected endpoint, and VERTEX
    directly produces that endpoint. Projection may discard all other values.
    """
    chain = []
    while plan is not None:
        require(not plan.get('unsupported'), 'Unsupported logical operator')
        children = plan.get('children', [])
        require(len(children) <= 1, 'Nonlinear logical plan is outside the checked scope')
        chain.append(plan)
        plan = children[0] if children else None
    available_entities, available_values = set(), {}
    aliases, entity_aliases = {}, {}
    visited_nodes, scanned_rels, predicates = set(), {}, []
    aggregates, projections = [], []
    seen_aggregate, head = False, None
    expected = state['aggregate']

    def bind_entity(uid):
        available_entities.add(uid)
        entity = state["nodes"].get(uid) or state["relationships"].get(uid)
        if entity.get("raw"):
            entity_aliases.setdefault(entity["raw"], set()).add(uid)

    def bind_value(e):
        uid = e['uid']
        require(uid not in available_values or expr_key(available_values[uid]) == expr_key(e),
                'A computed value UID is rebound to another expression')
        available_values[uid] = e
        if e.get('alias'):
            alias = e['alias']
            require(alias not in aliases or aliases[alias] == uid,
                    'Ambiguous projected alias can resolve to another value')
            aliases[alias] = uid

    def available(e):
        require(isinstance(e, dict) and not e.get('unsupported'), 'Unsupported scoped expression')
        # GExprConverter first resolves a computed unique name, then its alias.
        # Verify that a cached value has the same meaning before using it.
        uid = e.get('uid')
        cached = available_values.get(uid)
        if cached is None and e.get('alias') in aliases:
            cached = available_values.get(aliases[e['alias']])
        if cached is None and (uid in available_entities or e.get("alias") in entity_aliases):
            require(e.get("kind") == "PATTERN",
                    "Scalar expression UID/alias resolves to a graph entity")
        if cached is not None and e.get('kind') != 'PATTERN':
            require(expr_key(cached) == expr_key(e), 'Computed value reference resolves to different semantics')
            return
        kind = e.get('kind')
        if kind == 'PROPERTY':
            owner = e.get('owner_uid')
            require(owner in available_entities, 'Property owner was never produced or was projected away: ' + str(owner))
            entity = state['nodes'].get(owner) or state['relationships'].get(owner)
            require(entity is not None, 'Unknown property owner')
            if e.get('property') == '_ID':
                require(e.get('type') == 'INTERNAL_ID' and not e.get('children'), 'Malformed internal identity access')
            else:
                require(sorted(e.get('table_ids', [])) == sorted(entity['table_ids']),
                        'Scoped property table differs from its bound owner')
                require(any(expr_key(e) == expr_key(f) for f in expected['factors']),
                        'Projection evaluates a property outside the checked COUNT operands')
            return
        if kind == 'PATTERN':
            entity = e.get('entity', {})
            require(entity.get('uid') in available_entities, 'Projection references an unavailable graph entity')
            reference = state['nodes'].get(entity.get('uid')) or state['relationships'].get(entity.get('uid'))
            require(entity == reference, 'Projected graph entity changes its domain or endpoints')
            return
        require(kind != 'AGGREGATE_FUNCTION', 'Aggregate output does not refer to the computed aggregate UID')
        if kind == 'LITERAL':
            require(zero(e), 'Projection evaluates an unchecked literal')
            return
        if kind == 'CASE_ELSE':
            unwrap_zero(e)
            for alternative in e.get('alternatives', []):
                available(alternative['when'])
                available(alternative['then'])
            available(e['else'])
            return
        require((e.get('function') == '*' and kind == 'SCALAR_FUNCTION')
                or kind in ('IS_NULL', 'NOT_EQUALS', 'AND'), 'Unchecked scoped scalar operation')
        for child in e.get('children', []):
            available(child)

    def local_predicate(op, entity):
        """Pushed predicates use DEFAULT_ALIAS_NAME for the current scan item.

        FilterPushDownPattern only permits the scanned entity; convertParams
        encodes this as the untagged edge/node property of that scan. The
        default owner must never be normalized outside this local context.
        """
        def normalize(e):
            if e is None:
                return None
            result = copy.deepcopy(e)
            if result.get('kind') == 'PROPERTY':
                require(result.get('owner_uid') in (entity['uid'], '__default_alias_name__'),
                        'Scan-local predicate refers to another entity')
                require(sorted(result.get('table_ids', [])) == sorted(entity['table_ids']),
                        'Scan-local predicate property has the wrong table')
                result['owner_uid'] = entity['uid']
                result['uid'] = entity['uid'] + '.' + result['property']
            result['children'] = [normalize(c) for c in result.get('children', [])]
            if 'alternatives' in result:
                result['alternatives'] = [dict(when=normalize(a['when']), then=normalize(a['then']))
                                          for a in result['alternatives']]
                result['else'] = normalize(result.get('else'))
            return result
        terms = conjuncts(normalize(op.get('predicate')))
        verify_predicates(terms, expected['factors'])
        predicates.extend(terms)

    def node_id(op):
        e = op.get('node_id', {})
        require(e.get('kind') == 'PROPERTY' and e.get('property') == '_ID'
                and e.get('type') == 'INTERNAL_ID' and not e.get('children')
                and not e.get('unsupported'), 'Scan node identifier is not a bound internal identity')
        uid = e.get('owner_uid')
        require(uid and e.get('uid') == uid + '._ID', 'Internal node ID wire identity differs from its owner')
        require(uid in state['nodes'], 'Logical node is absent from bound query')
        require(sorted(op['table_ids']) == sorted(state['nodes'][uid]['table_ids']),
                'Logical node domain differs from bound query')
        # Virtual _ID properties have no per-table infos in the compiler.
        require(not e.get('table_ids') or sorted(e['table_ids']) == sorted(op['table_ids']),
                'Internal node ID has an inconsistent table domain')
        return uid

    def extend_direction(op, rel, left, right):
        require(op.get('extend_from_source') is (left['uid'] == rel['src']),
                'EXTEND source flag disagrees with its bound endpoint')
        actual = op.get('direction')
        require(actual in (0, 1, 2), 'Unknown physical extension direction')
        if rel['direction'] == 'SINGLE':
            expected_direction = 0 if left['uid'] == rel['src'] else 1
            require(actual == expected_direction, 'Directed relationship scanned in the wrong direction')
            return
        require(rel['direction'] == 'BOTH', 'Unsupported bound relationship direction')
        types, left_types, right_types = table_names(rel), table_names(left), table_names(right)
        require(len(types) == len(left_types) == len(right_types) == 1,
                'Extension direction with alternative labels is unproved')
        domains = verifier.edge_domains.get(types[0])
        require(domains is not None, 'Undirected scan has no checked physical schema domain')
        legal = set()
        if (left_types[0], right_types[0]) in domains:
            legal.add(0)
        if (right_types[0], left_types[0]) in domains:
            legal.add(1)
        covered = legal if actual == 2 else legal & {actual}
        require(legal and covered == legal, 'Physical extension omits a legal undirected orientation')

    for op in reversed(chain):
        kind = op['kind']
        require(not op.get('optional', False), 'Optional logical scan')
        require(not op.get('nonempty_column_predicate_sets', 0)
                and all(p.get('empty') is True for p in op.get('column_predicate_sets', [])),
                'Unexamined storage predicate')
        if kind in ('SCAN_NODE_TABLE', 'EXTEND'):
            require(isinstance(op.get('nonempty_column_predicate_sets'), int)
                    and isinstance(op.get('column_predicate_sets'), list),
                    'Missing storage predicate evidence')
        if kind == 'SCAN_NODE_TABLE':
            require(not seen_aggregate and not visited_nodes and not scanned_rels,
                    'Multiple seeds or graph scan above aggregate')
            require(op.get('scan_type') == 0 and op.get('node_id_scan') is False
                    and op.get('has_extra_info') is False and 'primary_key' not in op,
                    'Restricted or primary-key seed scan')
            uid = node_id(op)
            visited_nodes.add(uid)
            bind_entity(uid)
            head = dict(kind='NODE', uid=uid)
            local_predicate(op, state['nodes'][uid])
        elif kind == 'GET_V':
            require(not seen_aggregate, 'GET_V above aggregate')
            uid = node_id(op)
            rel_uid = op.get('bound_rel_uid')
            require(head is not None and rel_uid in scanned_rels and head.get('rel_uid') == rel_uid,
                    'GET_V does not consume the current extension result')
            require(uid == head['nbr_uid'], 'GET_V binds the wrong relationship endpoint')
            if head['kind'] == 'REL':
                require(op.get('get_v_option') == {0: 1, 1: 0, 2: 2}[head['direction']],
                        'GET_V selection disagrees with physical extension direction')
                require(uid not in available_entities, 'GET_V overwrites an already bound endpoint')
            else:
                require(head.get('vertex_extend') and head['uid'] == uid and op.get('get_v_option') == 4,
                        'GET_V ITSELF does not read its vertex extension result')
            bind_entity(uid)
            head = dict(kind='NODE', uid=uid)
            local_predicate(op, state['nodes'][uid])
        elif kind == 'EXTEND':
            require(not seen_aggregate, 'EXTEND above aggregate')
            rel, left, right = op['relationship'], op['bound_node'], op['nbr_node']
            require(left['uid'] in available_entities, 'EXTEND starting endpoint is unavailable')
            require(rel['uid'] in state['relationships'], 'Logical relationship absent from bound query')
            require(rel == state['relationships'][rel['uid']], 'Logical relationship binding differs from bound query')
            require({left['uid'], right['uid']} == {rel['src'], rel['dst']}, 'EXTEND uses wrong endpoints')
            require(rel['uid'] not in scanned_rels, 'Repeated scan of the same relationship binding')
            require(right['uid'] not in visited_nodes, 'Already-bound endpoint needs an explicit equality proof')
            for entity in (left, right):
                require(entity == state['nodes'].get(entity['uid']), 'EXTEND node domain differs')
            extend_direction(op, rel, left, right)
            option = op.get('extend_option')
            require(option in (0, 1), 'Degree extension changes row multiplicity')
            require(isinstance(op.get('scan_nbr_id'), bool), 'Missing extension scan mode')
            visited_nodes.add(right['uid'])
            scanned_rels[rel['uid']] = rel
            if option == 0:  # VERTEX emits one neighbor occurrence per edge.
                bind_entity(right['uid'])
                head = dict(kind='NODE', uid=right['uid'], rel_uid=rel['uid'],
                            nbr_uid=right['uid'], vertex_extend=True)
            else:  # EDGE emits the relationship; GET_V produces its endpoint.
                bind_entity(rel['uid'])
                head = dict(kind='REL', uid=rel['uid'], rel_uid=rel['uid'],
                            nbr_uid=right['uid'], direction=op['direction'])
            # scan_nbr_id is factorized-schema bookkeeping; the physical
            # converter's EDGE/VERTEX option determines the emitted item.
            local_predicate(op, rel)
        elif kind == 'PROJECTION':
            expressions = op['expressions']
            require(isinstance(op.get('append'), bool), 'Missing projection append/drop contract')
            for e in expressions:
                available(e)
            projections.append((seen_aggregate, expressions))
            # convertProject explicitly skips an empty expression list.
            if expressions:
                if not op['append']:
                    available_entities.clear()
                    available_values.clear()
                    aliases.clear()
                    entity_aliases.clear()
                for e in expressions:
                    if e.get('kind') == 'PATTERN':
                        available_entities.add(e['entity']['uid'])
                    bind_value(e)
                head = None
        elif kind == 'AGGREGATE':
            require(not seen_aggregate and not op['keys'] and len(op['aggregates']) == 1,
                    'Multiple or grouped logical aggregates')
            e = op['aggregates'][0]
            for child in e.get('children', []):
                available(child)
            aggregates.append(aggregate(e))
            seen_aggregate = True
            available_entities.clear()
            available_values.clear()
            aliases.clear()
            entity_aliases.clear()
            bind_value(e)
            head = None
        elif kind == 'FILTER':
            require(not seen_aggregate, 'Post-aggregate filtering changes the output contract')
            terms = conjuncts(op.get('predicate'))
            for term in terms:
                available(term)
            verify_predicates(terms, expected['factors'])
            predicates.extend(terms)
        else:
            raise Unproved('Logical operator outside the verified chain: ' + kind)
    require(seen_aggregate and visited_nodes == set(state['nodes']), 'Logical plan loses or adds a node binding')
    require(set(scanned_rels) == set(state['relationships']), 'Logical plan loses or adds a relationship binding')
    require(aggregates[0]['kind'] == expected['kind'] and
            [expr_key(f) for f in aggregates[0]['factors']] == [expr_key(f) for f in expected['factors']],
            'Actual aggregate factors differ from rewritten bound expressions')
    verify_predicates(predicates, expected['factors'])
    above = [expressions for is_above, expressions in projections if is_above]
    require(len(above) == 1 and len(above[0]) == 1, 'Unexpected final projection shape')
    output = aggregate(above[0][0])
    require(output['kind'] == expected['kind'] and
            [expr_key(f) for f in output['factors']] == [expr_key(f) for f in expected['factors']],
            'Logical output references a different aggregate')
    return dict(status='proved', operator_count=len(chain),
                relationship_uids=sorted(scanned_rels), node_uids=sorted(visited_nodes),
                aggregate_factor_owners=[f['owner_uid'] for f in expected['factors']],
                projection_scopes_checked=True, scan_directions_checked=True,
                get_v_endpoints_checked=True, scan_local_predicates_checked=True)

def prove_final_count_normalization(before, after, verifier, original):
    """Prove the precise final COUNT presence/empty-result normalization.

    This is an independent equivalence proof, not an invented observer event.
    Both endpoints must separately expand to the original checked COUNT graph.
    Entity identities, aggregate UID and the ordered expression tree cannot
    change. Presence predicates may change only with at most two COUNT factors;
    larger products permit only an exact null-to-zero guard and alias migration.
    The existing representable-INT64 arithmetic premise remains unchanged.
    """
    factor_count = len(before['aggregate']['factors'])
    require(before['aggregate']['kind'] == after['aggregate']['kind'] == 'sum'
            and factor_count >= 1,
            'Final normalization requires COUNT factors in global SUM')
    predicates_unchanged = ([expr_key(p) for p in before['predicates']] ==
                            [expr_key(p) for p in after['predicates']])
    require(factor_count <= 2 or predicates_unchanged,
            'Final normalization with more than two COUNT factors cannot change presence predicates')
    require(before['nodes'] == after['nodes'] and before['relationships'] == after['relationships'],
            'Final normalization changes a bound entity or relationship')
    before_output, _ = unwrap_zero(before['projection']['expressions'][0])
    after_output, after_guarded = unwrap_zero(after['projection']['expressions'][0])
    require(after_guarded, 'Final normalization lacks an explicit empty-input zero guard')
    require(before_output['uid'] == after_output['uid'] and expr_key(before_output) == expr_key(after_output),
            'Final normalization changes aggregate identity or ordered COUNT operands')
    require({key: value for key, value in before['projection'].items() if key not in ('expressions', 'aggregates')} ==
            {key: value for key, value in after['projection'].items() if key not in ('expressions', 'aggregates')},
            'Final normalization changes the output contract or aggregate registration')
    before_projected = before['projection']['expressions'][0]
    after_projected = after['projection']['expressions'][0]
    require(before_projected.get('alias', '') == after_projected.get('alias', ''),
            'Final normalization changes the public output alias')
    before_registered = before['projection']['aggregates'][0]
    after_registered = after['projection']['aggregates'][0]
    require(before_registered['uid'] == after_registered['uid'] and
            expr_key(before_registered) == expr_key(after_registered),
            'Final normalization changes the registered aggregate')
    old_alias, new_alias = before_output.get('alias', ''), after_output.get('alias', '')
    require(old_alias == new_alias or (not new_alias and old_alias == before_projected.get('alias', '')),
            'Final normalization changes an internal aggregate alias outside the exact guard migration')
    require(before_registered.get('alias', '') == old_alias and after_registered.get('alias', '') == new_alias,
            'Final normalization registry and output use different aggregate aliases')
    # Verifier.expand checks every FILL's COUNT(*) body and bound factor owner,
    # the zero default of vertex carriers, and ordered unique relationship keys.
    # Its predicate whitelist permits only these exact nonnegative factors <> 0.
    # Each complete expanded graph must still equal the original query graph.
    before_proof = verifier.prove_state(before, original)
    after_proof = verifier.prove_state(after, original)
    rule = ('at_most_two_COUNT_factors_presence_subset_and_exact_empty_zero_guard'
            if factor_count <= 2 else 'unchanged_COUNT_expression_and_predicates_exact_empty_zero_guard')
    return dict(status='proved', provenance='independent_final_state_equivalence_not_observer_event',
                rule=rule, count_factor_count=factor_count,
                entity_bindings_unchanged=True, aggregate_uid_unchanged=True,
                ordered_count_operands_unchanged=True, output_contract_unchanged=True,
                predicates_unchanged=predicates_unchanged,
                aggregate_alias_migration=dict(before=old_alias, after=new_alias,
                                               public=after_projected.get('alias', '')),
                before=before_proof, after=after_proof,
                arithmetic_scope='nonnegative INT64 counts with representable intermediates')


def verify_query(row, verifier):
    trace = row.get('bound_rewrite_trace', {})
    require(trace.get('version') == 1 and not trace.get('capture_error'), 'Missing complete bound trace')
    require(row.get('planned') and row.get('output_contract_preserved'), 'Compilation or output contract failure')
    original_state = statement_state(trace.get('before'))
    require(original_state['aggregate']['kind'] == 'count' and not original_state['predicates'],
            'Original query is not predicate-free mandatory global COUNT(*)')
    original = verifier.canonical_graph(original_state['graph'])
    baseline_trace = row.get('baseline_bound_rewrite_trace', {})
    require(baseline_trace.get('version') == 1 and not baseline_trace.get('capture_error'),
            'Missing independent no-index bound query')
    baseline = statement_state(baseline_trace.get('before'))
    require(baseline['aggregate']['kind'] == 'count' and not baseline['predicates'],
            'No-index baseline is not a plain COUNT')
    require(exact_graph_isomorphism(original, verifier.canonical_graph(baseline['graph'])) is not None,
            'Indexed binder input differs from the fresh no-index original')
    steps, consumed = [], set()
    previous = original_state
    for position, step in enumerate(trace['steps']):
        before = statement_state(step['before'])
        after = statement_state(step['after'])
        require(state_key(previous) == state_key(before), 'Gap before an observed rewrite step')
        before_proof = verifier.prove_state(before, original)
        after_proof = verifier.prove_state(after, original)
        removed = set(before_proof['residual_relationship_uids']) - set(after_proof['residual_relationship_uids'])
        matched = [r['matched_query_uid'] for r in step['index']['source_pattern']['relationships']]
        require(removed and None not in matched and len(matched) == len(set(matched))
                and removed == set(matched), 'Matched source relationships differ from actual consumed bindings')
        require(not (consumed & removed), 'Successive rewrites consume the same original relationship binding')
        consumed |= removed
        steps.append(dict(position=position, index=step['index']['name'],
            removed_source_relationship_uids=sorted(removed),
            before=before_proof, after=after_proof))
        previous = after
    final = statement_state(trace.get('after'))
    normalization = None
    if state_key(previous) != state_key(final):
        normalization = prove_final_count_normalization(previous, final, verifier, original)
    final_proof = normalization['after'] if normalization else verifier.prove_state(final, original)
    require(set(final_proof['factor_counts']).issubset(set(row['catalog_candidate_ids'])),
            'Actual weighted count does not belong to the registered catalog')
    logical = verify_logical(row['structured_logical_plan'], final, verifier)
    return dict(status='proved_under_checked_count_contracts', steps=steps,
                original_graph=original, final=final_proof, logical=logical,
                step_chain_complete=True, source_applications_disjoint=True,
                observed_index_step_chain_complete=True,
                final_state_observed_in_last_index_step=normalization is None,
                independently_proved_final_normalization=normalization,
                bound_expression_identity_proven=True, executes_queries=False,
                arithmetic_scope='nonnegative INT64 counts with representable intermediates',
                materialization_scope='actual FILL definition and complete unique keyed COUNT contract; contents not executed')


def run(campaign, audit, output, previous=None):
    enumeration = load(campaign / 'plans/native-enumeration.json')
    builds = load(campaign / 'plans/native-builds.json')
    catalog = build_count_catalog(enumeration, builds)
    schema = yaml.safe_load((campaign / 'prepare/schema.yaml').read_text())
    verifier = Verifier(catalog, schema)
    audit_report = load(audit / 'report.json')
    old = {} if previous is None else {p['plan_id']: p for p in load(previous)['plans']}
    checked, results, probes = {}, [], {}
    for record in audit_report['plans']:
        folder = record['artifacts']
        if folder not in probes:
            probes[folder] = {q['id']: q for q in load(Path(folder) / 'result.json')['queries']}
        identity = (folder, record['query_id'])
        if identity not in checked:
            try:
                require(record['combination_semantics']['status'] == 'proved_under_candidate_contracts',
                        'Original combination lies outside the checked COUNT scope')
                query = probes[folder][record['query_id']]
                enumerated = verifier.canonical_graph(original_scope_graph(enumeration, record['query_id']))
                actual = verifier.canonical_graph(statement_state(query['bound_rewrite_trace']['before'])['graph'])
                require(exact_graph_isomorphism(actual, enumerated) is not None,
                        'Bound original graph differs from the checked independent WALK occurrences')
                checked[identity] = verify_query(query, verifier)
            except (KeyError, IndexError, TypeError, ValueError) as error:
                checked[identity] = dict(status='unproved', reason=str(error))
        proof = checked[identity]
        results.append(dict(plan_id=record['plan_id'], query_id=record['query_id'],
            query_names=record['query_names'], artifacts=folder,
            original_classification=old.get(record['plan_id'], {}).get('classification'),
            requires=record['requires'], missing_views=record['missing_views'],
            proof=proof))
    residual = [r for r in results if r['original_classification'] == 'residual_regions_require_bound_identity_proof']
    report = dict(format_version=1, compile_only=True, executes_queries=False, executes_fills=False,
        opens_database=False, input_to_production='original_query_and_registered_index_catalog_only',
        algorithm='actual_bound_count_source_expansion_and_exact_labeled_multigraph_isomorphism',
        candidate_contract_count=len(catalog), plan_count=len(results),
        unique_query_catalog_count=len(checked),
        status_counts=dict(Counter(r['proof']['status'] for r in results)),
        previously_residual_count=len(residual),
        previously_residual_status_counts=dict(Counter(r['proof']['status'] for r in residual)),
        unproved_reasons=dict(Counter(r['proof'].get('reason') for r in results if r['proof']['status'] == 'unproved')),
        provenance=dict(engine=audit_report['provenance'],
            input_sha256={str(p): digest(p) for p in [campaign / 'plans/native-enumeration.json',
                campaign / 'plans/native-builds.json', campaign / 'prepare/schema.yaml', audit / 'report.json']},
            implementation_sha256={str(p): digest(p) for p in [Path(__file__), Path(__file__).with_name('count_graph_semantics.py')]}),
        limitations=['Finite predicate-free mandatory fixed-hop bag COUNT workload only.',
                     'Requires complete, current, unique keyed COUNT materializations; no stored data is inspected.',
                     'Arithmetic proof is stated for representable nonnegative INT64 intermediates.',
                     'Unary logical-plan structure and true bound property owners are checked; no query is executed.'],
        plans=results)
    write_json(output, report)
    print(json.dumps({k: v for k, v in report.items() if k not in ('plans', 'provenance')}, indent=2))
    return report


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument('--campaign', type=Path, required=True)
    p.add_argument('--audit', type=Path, required=True)
    p.add_argument('--output', type=Path, required=True)
    p.add_argument('--previous', type=Path)
    args = p.parse_args()
    run(args.campaign, args.audit, args.output, args.previous)


if __name__ == '__main__':
    main()
