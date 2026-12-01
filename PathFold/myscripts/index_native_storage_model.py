"""Metadata space estimates for native columns and bidirectional CSR layouts.

Capacity rules follow the transactional AP FILL path, PropertyGraph::Open,
and the bulk CSR rebuild performed when an existing inline property is split
into columns. The old property-free bulk-reserve hint is not a FILL contract.
No selected-view measurement or manual-candidate identity is an input.
"""
import itertools
from fractions import Fraction as F
import math


MAINTENANCE_LAYOUT_VERSION = 'native_fill_internal_states_v8_computed_boolean'
ROW_BOUND_VERSION = 'native_source_binding_bound_v3_tree_degree_extensions'


def maintenance_layout(candidate, schema=None):
    """Price private columns added by the current native FILL binder.

    This is a structural contract, not a fitted multiplier. Canonical aggregate
    FILLs retain an independent INT64 witness count even when the public COUNT
    supplies query presence. Exact typed-label aggregate wrappers and proved
    identity-grouped COUNT/SUM pipelines also retain this state. Unknown
    routes fail explicitly so budget admission cannot assume zero private bytes.
    """
    from .estimate_bi_index_costs import key_labels
    from .index_native_presence import count_presence
    from .rewrite_index_query import query_stages, tokens

    def result(route, count=False):
        record = {'version': MAINTENANCE_LAYOUT_VERSION, 'route': route,
                'internal_columns': ([{'type': 'INT64', 'role': 'group_row_count'}]
                                     if count else []),
                'evidence': 'native_binder_contract', 'uses_measured_storage': False}
        if route.startswith('source_recompute_'):
            record['maintenance_strategy'] = 'source_query_recompute'
            record['maintenance_cost_scope'] = 'Reevaluate the persisted source for affected keys; no constant-time delta-cost claim.'
        return record

    columns = candidate['columns']
    kind = candidate['storage']['kind']
    if not columns:
        if _distinct_node_presence(candidate):
            return result('distinct_node_presence', True)
        if kind == 'edge':
            # Existing-edge membership is rendered as endpoint keys + true.
            # The native binder maintains that Boolean from the complete source
            # and appends one INT64 state, even when there are no public values.
            return result('source_recompute_relationship_presence', True)
        return result('no_aggregate_values')
    domains = key_labels(candidate)
    typed_split = any(len(domain) != 1 for domain in domains)
    source = candidate['source_query'].strip().rstrip(';')
    stages = query_stages(source)
    if not stages:
        raise ValueError('Cannot determine native FILL aggregation layout')
    signed = all(c['type'] in ('INT32', 'INT64') for c in columns)
    has_presence = kind != 'derived_edge' and count_presence(candidate) is None
    edge_distinct_count = _single_edge_distinct_count(candidate)
    recompute_route = _source_recompute_finalizer(stages, len(candidate['keys']), has_presence,
                                                normalized_distinct_count=edge_distinct_count,
                                                output_types=[c['type'] for c in columns])
    if recompute_route:
        return result('source_recompute_' + recompute_route, True)
    if len(stages) != 1 or stages[0]['distinct']:
        if (not typed_split and kind in ('vertex', 'derived_edge') and
                all(c['type'] == 'INT64' for c in columns) and
                _flattened_count_pipeline(source, stages, len(candidate['keys']))):
            return result('flattened_count_pipeline', True)
        return result('workload_typed_label_split' if typed_split else
                      'workload_query_parts_or_distinct')
    if typed_split:
        # The renderer keeps graph identities through grouping, then dispatches
        # LABEL(key) before projecting each table's primary key. The binder can
        # normalize precisely this two-part aggregate wrapper. A Boolean
        # presence value or a non-node grouping key prevents that normalization.
        keys = stages[0]['items'][:len(candidate['keys'])]
        if (has_presence or any(len(tokens(item['expression'])) != 1 or
                tokens(item['expression'])[0]['normalized'][0] != 'name'
                for item in keys)):
            return result('workload_typed_label_split')
    body = tokens(source[:stages[0]['projection']])
    if any(t['depth'] == 0 and t['kind'] == 'word' and
           t['text'].upper() in ('OPTIONAL', 'UNWIND', 'CALL', 'UNION') for t in body):
        return result('workload_reading_clause')
    relationships = []
    for i, token in enumerate(body):
        if token['depth'] != 0 or token['text'] != '[':
            continue
        end = next((j for j in range(i + 1, len(body))
                    if body[j]['depth'] == 0 and body[j]['text'] == ']'), None)
        if end is None:
            raise ValueError('Unclosed native relationship pattern')
        edge = body[i + 1:end]
        if any(t['depth'] == 1 and t['text'] == '*' for t in edge):
            return result('workload_recursive')
        labels = [edge[j + 1]['normalized'][1] for j, t in enumerate(edge[:-1])
                  if t['depth'] == 1 and t['text'] in (':', '|') and
                  edge[j + 1]['normalized'][0] == 'name']
        relationships.append(labels)
    if not relationships:
        return result('workload_no_relationship')
    if not signed:
        return result('workload_target_type')

    items = stages[0]['items'][len(candidate['keys']):]
    if len(items) != len(columns):
        raise ValueError('Native FILL public aggregate projection is incomplete')
    for column, item in zip(columns, items):
        value = tokens(item['expression'])
        if (len(value) < 3 or value[0]['normalized'][0] != 'function' or
                value[1]['text'] != '(' or value[-1]['text'] != ')' or
                value[-1]['depth'] != 0 or
                any(t['depth'] == 0 for t in value[2:-1])):
            return result('workload_nonaggregate_output')
        name = value[0]['normalized'][1]
        distinct = column.get('distinct') or any(
                t['depth'] == 1 and t['normalized'] == ('keyword', 'DISTINCT')
                for t in value[2:-1])
        if name not in ('COUNT', 'SUM') or distinct and not edge_distinct_count:
            return result('workload_noncanonical_aggregate')
        if name == 'SUM':
            expression = column.get('expression')
            if expression is None:
                raise ValueError('SUM storage route needs its bound argument metadata')
            if _affine_shape(expression)[1]:
                return result('workload_computed_aggregate')

    if has_presence:
        if (not typed_split and kind == 'vertex' and
                all(c['type'] == 'INT64' for c in columns) and
                _flattened_count_pipeline(source, stages, len(candidate['keys']))):
            return result('flattened_count_presence', True)
        return result('workload_presence_output')
    if kind == 'edge':
        relationship = candidate['storage'].get('relationship_type')
        if any(not labels for labels in relationships):
            raise ValueError('Untyped existing-edge FILL storage route is unknown')
        if any(relationship in labels for labels in relationships):
            tables = (schema or {}).get('schema', {}).get('edge_types', [])
            table = next((t for t in tables if t['type_name'] == relationship), None)
            pairs = [] if table is None else table.get('vertex_type_pair_relations', [])
            if len(pairs) != 1:
                raise ValueError('Existing-edge FILL storage needs its typed multiplicity')
            relation = pairs[0].get('relation', '').upper()
            if relation in ('MANY_TO_MANY', 'MANY_MANY'):
                return result('workload_parallel_edge_carrier')
            if relation not in ('ONE_TO_ONE', 'ONE_TO_MANY', 'MANY_TO_ONE',
                                'ONE_ONE', 'ONE_MANY', 'MANY_ONE'):
                raise ValueError('Unknown existing-edge FILL multiplicity: ' + relation)
    return result('canonical_typed_label_aggregate' if typed_split else
                  'canonical_aggregate', True)


def _source_recompute_finalizer(stages, key_count, has_presence, *, normalized_distinct_count=False,
                                output_types=()):
    """Track bound output kinds through plain projection aliases.

    A final MIN/MAX, scalar function/CASE with public Boolean presence, or
    property projection without that Boolean uses SOURCE_QUERY_RECOMPUTE and
    owns a private INT64 state column. SUM over original source tuples plus
    Boolean presence also needs this state; COUNT/SUM-of-COUNT pipelines retain
    their existing separately proved route. Track bound aggregate lineage
    through aliases, rather than confusing SUM(count) with a leaf SUM. Ordinary
    computed REL Boolean values use the same private state, independently of
    whether their public value is true or false. Nullable/unknown expressions
    still require the native binder's independent non-NULL proof.
    """
    from .rewrite_index_query import tokens
    scope = {}

    aggregate_names = {'MIN', 'MAX', 'COUNT', 'SUM', 'AVG', 'COLLECT'}

    def expression_info(expression):
        value = tokens(expression)
        while (len(value) >= 2 and value[0]['text'] == '(' and value[-1]['text'] == ')' and
               all(t['depth'] > value[0]['depth'] for t in value[1:-1])):
            value = value[1:-1]
        if len(value) == 1 and value[0]['normalized'][0] == 'name':
            return scope.get(value[0]['normalized'][1], ('unknown', False))
        if not value:
            return 'unknown', False
        if len(value) == 1 and value[0]['normalized'] == ('keyword', 'TRUE'):
            return 'true_literal', False
        def contains_aggregate(part):
            return any((t['normalized'][0] == 'function' and
                        t['normalized'][1] in aggregate_names) or
                       (t['normalized'][0] == 'name' and (i == 0 or part[i - 1]['text'] != '.') and
                        scope.get(t['normalized'][1], ('unknown', False))[1])
                       for i, t in enumerate(part))
        if (len(value) == 3 and value[0]['normalized'][0] == 'name' and
                value[1]['text'] == '.' and value[2]['normalized'][0] == 'name'):
            return 'property', False
        depth = min(t['depth'] for t in value)
        if (len(value) >= 3 and value[0]['normalized'][0] == 'function' and
                value[1]['text'] == '(' and value[-1]['text'] == ')' and
                all(t['depth'] > depth for t in value[2:-1])):
            name = value[0]['normalized'][1]
            nested = contains_aggregate(value[2:-1])
            kind = ('SUM_STAGED' if name == 'SUM' and nested else name) if name in aggregate_names else 'computed'
            if name in aggregate_names and name not in ('MIN', 'MAX') and value[2]['normalized'] == ('keyword', 'DISTINCT'):
                kind = name + '_DISTINCT'
            return kind, name in aggregate_names or nested
        if (value[0]['normalized'] == ('keyword', 'CASE') or
                any(t['depth'] == depth and (t['text'] in ('+', '-', '*', '/', '%', '^', '=', '<', '>', '<=', '>=', '<>', '!=') or
                    t['normalized'] in {('keyword', k) for k in ('AND', 'OR', 'NOT', 'IN', 'IS')} or
                    (t['kind'] == 'word' and t['text'].upper() == 'XOR')) for t in value)):
            return 'computed', contains_aggregate(value)
        return 'unknown', contains_aggregate(value)

    for stage in stages:
        kinds = [expression_info(item['expression']) for item in stage['items']]
        output = {}
        for item, kind in zip(stage['items'], kinds):
            value = tokens(item['expression'])
            name = item['alias'] or (value[0]['normalized'][1]
                if len(value) == 1 and value[0]['normalized'][0] == 'name' else None)
            if name is not None:
                output[name] = kind if name not in output else ('unknown', False)
        scope = output
    final = [kind for kind, _ in kinds[key_count:]]
    if key_count == 2 and any(kind == 'computed' and value_type == 'BOOL'
                             for kind, value_type in zip(final, output_types)):
        return 'computed_boolean_value'
    if key_count == 2 and final and all(kind == 'true_literal' for kind in final):
        return 'relationship_presence'
    if has_presence and any(kind in ('computed', 'MIN', 'MAX') for kind in final):
        return 'computed_presence'
    if has_presence and any(kind in ('SUM', 'SUM_DISTINCT') for kind in final):
        return 'sum_presence'
    if any(kind in ('MIN', 'MAX') for kind in final):
        return 'min_max'
    if not has_presence and 'property' in final:
        return 'property_projection'
    if not has_presence and any(kind.endswith('_DISTINCT') and
            not (kind == 'COUNT_DISTINCT' and normalized_distinct_count) for kind in final):
        return 'distinct_aggregate'
    return None


def _closed_single_match(candidate):
    """Shared source shape for the binder's two identity normalizations.

    This prices private state only. Registration and rewrite applicability
    still require the independent bound-AST proofs in the engine.
    """
    from .rewrite_index_query import query_stages, tokens
    source = candidate['source_query'].strip().rstrip(';')
    stages = query_stages(source)
    if (len(stages) != 1 or stages[0]['keyword'] != 'RETURN' or
            tokens(source[stages[0]['tail']:])):
        return None
    body = tokens(source[:stages[0]['projection']])
    if sum(t['depth'] == 0 and t['normalized'] == ('keyword', 'MATCH')
           for t in body) != 1:
        return None
    try:
        nodes, edges = _flat_source_graph(candidate)
    except (KeyError, TypeError, ValueError):
        return None
    incident = {edge[end] for edge in edges for end in ('left', 'right')}
    if not edges or set(nodes) != incident:
        return None
    return stages[0], body, nodes, edges


def _distinct_node_presence(candidate):
    """RETURN DISTINCT node becomes PK,true with one private witness count.

    Multi-label nodes are split by the native renderer while they still have
    typed entity identity; each emitted carrier gets its own dense state.
    """
    from .rewrite_index_query import tokens
    if (candidate['storage']['kind'] != 'vertex' or candidate['columns'] or
            len(candidate['keys']) != 1):
        return False
    shape = _closed_single_match(candidate)
    if shape is None:
        return False
    stage, _, nodes, _ = shape
    if not stage['distinct'] or len(stage['items']) != 1:
        return False
    key = tokens(stage['items'][0]['expression'])
    return (len(key) == 1 and key[0]['normalized'][0] == 'name' and
            key[0]['normalized'][1] in nodes and
            key[0]['normalized'][1] == candidate['keys'][0])


def _single_edge_distinct_count(candidate):
    """One directed physical edge contributes once to its endpoint group.

    Parallel edges retain different identities and each contributes one; no
    endpoint uniqueness assumption is used. Additional joins and undirected
    traversals do not satisfy this proof.
    """
    from .rewrite_index_query import tokens
    if (candidate['storage']['kind'] != 'derived_edge' or
            len(candidate['keys']) != 2 or len(candidate['columns']) != 1):
        return False
    shape = _closed_single_match(candidate)
    if shape is None:
        return False
    stage, body, nodes, edges = shape
    if (stage['distinct'] or len(stage['items']) != 3 or len(nodes) != 2 or
            len(edges) != 1 or edges[0]['direction'] == 'BOTH' or
            edges[0]['left'] == edges[0]['right'] or
            set(candidate['keys']) != set(nodes) or
            any(t['text'] in ('{', '}') and t['depth'] == 0 or
                t['normalized'] == ('keyword', 'MATCH') and t['depth'] > 0
                for t in body)):
        return False
    for item, name in zip(stage['items'][:2], candidate['keys']):
        key = tokens(item['expression'])
        if len(key) != 1 or key[0]['normalized'] != ('name', name):
            return False
    value = tokens(stage['items'][2]['expression'])
    return (len(value) == 5 and value[0]['normalized'] == ('function', 'COUNT')
            and value[1]['text'] == '(' and value[-1]['text'] == ')'
            and value[2]['normalized'] == ('keyword', 'DISTINCT')
            and edges[0].get('binding') is not None
            and value[3]['normalized'] == ('name', edges[0]['binding']))


def _flattened_count_pipeline(source, stages, key_count):
    """Mirror the native identity-grouped COUNT -> SUM proof on emitted text.

    This only classifies private storage; it does not authorize registration.
    Scope identities, aggregation arguments and every grouping boundary are
    checked instead of trusting a candidate definition-key prefix.
    """
    from .rewrite_index_query import tokens
    if not stages or stages[-1]['keyword'] != 'RETURN':
        return False
    scope, declared, relationships = {}, {}, set()
    count, last_aggregate, last_groups = None, -1, set()
    previous_tail = 0
    has_relationship = False
    for index, stage in enumerate(stages):
        if stage['distinct'] or tokens(source[previous_tail:stage['begin']]):
            return False
        body = tokens(source[stage['begin']:stage['projection']])
        if any(t['depth'] == 0 and t['kind'] == 'word' and
               t['text'].upper() in ('OPTIONAL', 'UNWIND', 'CALL', 'UNION', 'USING')
               for t in body):
            return False
        in_match = False
        for i, token in enumerate(body):
            if token['depth'] != 0:
                continue
            if token['normalized'] == ('keyword', 'MATCH'):
                in_match = True
            elif token['normalized'] == ('keyword', 'WHERE'):
                in_match = False
            if not in_match or token['text'] not in ('(', '['):
                continue
            if token['text'] == '[':
                has_relationship = True
                end = next((j for j in range(i + 1, len(body))
                            if body[j]['depth'] == 0 and body[j]['text'] == ']'), None)
                if end is None or any(t['text'] == '*' and t['depth'] == 1
                                      for t in body[i + 1:end]):
                    return False
                if i + 1 < len(body) and body[i + 1]['normalized'][0] == 'name':
                    name = body[i + 1]['normalized'][1]
                    if name in relationships:
                        return False
                    relationships.add(name)
            elif i + 1 < len(body) and body[i + 1]['normalized'][0] == 'name':
                name = body[i + 1]['normalized'][1]
                identity = scope.get(name)
                if identity is None:
                    if name in declared:  # A dropped variable would be rebound.
                        return False
                    identity = ('node', name)
                if identity[0] != 'node' or (name in declared and declared[name] != identity):
                    return False
                declared[name] = identity
                scope[name] = identity
        output, aliases, aggregates, groups = [], {}, set(), set()
        for item in stage['items']:
            value = tokens(item['expression'])
            identity = None
            if len(value) == 1 and value[0]['normalized'][0] == 'name':
                identity = scope.get(value[0]['normalized'][1])
            elif len(value) == 1 and value[0]['normalized'] == ('keyword', 'TRUE'):
                identity = ('true', None)
            elif (len(value) == 4 and value[0]['normalized'][0] == 'function' and
                  value[1]['text'] == '(' and value[-1]['text'] == ')'):
                name = value[0]['normalized'][1]
                argument = scope.get(value[2]['normalized'][1]) if value[2]['normalized'][0] == 'name' else None
                if count is None and name == 'COUNT' and (
                        value[2]['text'] == '*' or argument is not None and argument[0] == 'node'):
                    identity = ('count', index)
                elif name == 'SUM' and count is not None and argument == count:
                    identity = ('count', index)
                if identity is not None:
                    aggregates.add((name, tuple(t['normalized'] for t in value[2:-1])))
            if identity is None:
                return False
            if identity[0] == 'node':
                groups.add(identity)
            elif identity[0] == 'count' and identity != count and identity != ('count', index):
                return False
            output.append(identity)
            alias = item['alias'] or (value[0]['normalized'][1] if len(value) == 1 else None)
            if alias is not None:
                if alias in aliases and aliases[alias] != identity:
                    return False
                aliases[alias] = identity
        if aggregates:
            if len(aggregates) != 1 or not groups:
                return False
            count, last_aggregate, last_groups = ('count', index), index, groups
            if any(value[0] == 'count' and value != count for value in output):
                return False
        if count is None and any(value[0] == 'count' for value in output):
            return False
        scope = aliases
        previous_tail = stage['tail']
    if not has_relationship or count is None or tokens(source[previous_tail:]):
        return False
    if any(tokens(source[s['begin']:s['projection']]) for s in stages[last_aggregate + 1:]):
        return False
    return (len(output) > key_count and all(value[0] == 'node' for value in output[:key_count]) and
            set(output[:key_count]) == last_groups and
            all(value == count or value == ('true', None) for value in output[key_count:]))


def _affine_shape(expression):
    """Mirror getFillAffineShape on already-bound candidate expression trees."""
    import json
    base = json.dumps(expression, sort_keys=True, separators=(',', ':'))
    if (expression.get('kind') == 0 and expression.get('type') in
            ('INT8', 'INT16', 'INT32', 'INT64', 'FLOAT', 'DOUBLE') and
            expression.get('cypher', '').upper() != 'NULL'):
        return None, False
    name, children = expression.get('name'), expression.get('children', [])
    if expression.get('kind') != 4 or name not in ('+', '-', '*'):
        return base, False
    if len(children) == 1 and name in ('+', '-'):
        child, _ = _affine_shape(children[0])
        return child, child is not None
    if len(children) != 2:
        return base, False
    left, _ = _affine_shape(children[0]); right, _ = _affine_shape(children[1])
    if left is None and right is None:
        return None, False
    if left is None or right is None:
        return left if left is not None else right, True
    if name != '*' and left == right:
        return left, True
    return base, False


def _flat_source_graph(candidate):
    """Recognize a closed flat MATCH source; unsupported syntax stays unknown.

    WHERE predicates only remove bindings. No expression parser or selectivity
    assumption is needed, but every MATCH pattern is consumed in full. Scope
    changes, OPTIONAL, recursive paths and expanding operators are excluded.
    """
    from .rewrite_index_query import query_stages, tokens
    source = candidate['source_query'].strip().rstrip(';')
    stages = query_stages(source)
    if (len(stages) != 1 or stages[0]['keyword'] != 'RETURN' or
            tokens(source[stages[0]['tail']:])):
        raise ValueError('Source is not a closed flat MATCH/RETURN')
    body = tokens(source[:stages[0]['projection']])
    clauses = [(i, t['normalized'][1]) for i, t in enumerate(body)
               if t['depth'] == 0 and t['normalized'] in
               {('keyword', k) for k in ('MATCH', 'WHERE', 'OPTIONAL', 'UNWIND',
                 'CALL', 'UNION', 'WITH', 'LOAD', 'CREATE', 'MERGE', 'USING')}]
    if not clauses or clauses[0] != (0, 'MATCH') or any(
            kind not in ('MATCH', 'WHERE') for _, kind in clauses):
        raise ValueError('Source requires an unsupported reading clause')
    declared = {n['binding']: set(n['labels']) for n in candidate['nodes']}
    nodes, edges = {}, []

    def entity(ts, i, opening, closing):
        if i >= len(ts) or ts[i]['text'] != opening:
            raise ValueError('Unsupported graph pattern boundary')
        end = next((j for j in range(i + 1, len(ts))
                    if ts[j]['depth'] == 0 and ts[j]['text'] == closing), None)
        if end is None:
            raise ValueError('Unclosed graph pattern')
        inner = ts[i + 1:end]
        name, labels, p = None, [], 0
        if inner and inner[0]['normalized'][0] == 'name':
            name, p = inner[0]['normalized'][1], 1
        while p < len(inner):
            # Inline property maps become scalar filters in the bound MATCH.
            # They cannot increase its binding count. Consume the complete
            # map instead of mistaking it for a new graph atom; the engine
            # still validates every expression and maintenance dependency.
            if inner[p]['text'] == '{' and inner[p]['depth'] == 1:
                finish = next((j for j in range(p + 1, len(inner))
                               if inner[j]['text'] == '}' and inner[j]['depth'] == 1), None)
                if finish != len(inner) - 1:
                    raise ValueError('Unsupported inline graph property map')
                p = len(inner)
                continue
            if (p + 1 >= len(inner) or inner[p]['text'] not in (':', '|') or
                    inner[p + 1]['normalized'][0] != 'name'):
                raise ValueError('Storage row bound needs fixed typed graph atoms')
            labels.append(inner[p + 1]['normalized'][1]); p += 2
        if opening == '(':
            if name is None:
                name = ('anonymous', len(nodes))
            domain = set(labels) or declared.get(name, set())
            previous = nodes.get(name)
            if previous is not None:
                domain = previous & domain if domain else previous
            if not domain:
                raise ValueError('Unknown or contradictory source node domain')
            nodes[name] = domain
        elif not labels:
            raise ValueError('Untyped source relationship')
        return name, labels, end + 1

    for ordinal, (start, kind) in enumerate(clauses):
        finish = clauses[ordinal + 1][0] if ordinal + 1 < len(clauses) else len(body)
        if kind == 'WHERE':
            if finish == start + 1:
                raise ValueError('Empty source filter')
            continue
        ts, i = body[start + 1:finish], 0
        while i < len(ts):
            left, _, i = entity(ts, i, '(', ')')
            while i < len(ts) and ts[i]['text'] != ',':
                incoming = ts[i]['text'] == '<'
                if incoming:
                    i += 1
                if i >= len(ts) or ts[i]['text'] != '-':
                    raise ValueError('Unsupported relationship orientation')
                source_begin = ts[i + 1]['begin']
                binding, labels, i = entity(ts, i + 1, '[', ']')
                if i >= len(ts) or ts[i]['text'] != '-':
                    raise ValueError('Unsupported relationship orientation')
                i += 1
                outgoing = i < len(ts) and ts[i]['text'] == '>'
                i += int(outgoing)
                if incoming and outgoing:
                    raise ValueError('Unsupported relationship orientation')
                right, _, i = entity(ts, i, '(', ')')
                edges.append({'left': left, 'right': right, 'binding': binding, 'types': set(labels),
                              'direction': 'IN' if incoming else 'OUT' if outgoing else 'BOTH',
                              'source_begin': source_begin})
                left = right
            if i < len(ts):
                i += 1
                if i == len(ts):
                    raise ValueError('Trailing graph pattern separator')
    return nodes, edges


def _validate_base_counts(statistics):
    rows = list(statistics['vertex_type_statistics']) + [p
        for edge in statistics['edge_type_statistics'] for p in edge['vertex_type_pair_statistics']]
    if any(type(row.get('count')) is not int or row['count'] < 0 for row in rows):
        raise ValueError('Base statistics counts must be nonnegative integers')


def _source_equalities(candidate):
    """Only mandatory scalar equalities implied by flat WHERE conjunctions.

    Parse the source text rather than trusting an optional candidate predicate
    annotation. OR, NOT, functions, subqueries and unfamiliar literal escaping
    cannot supply a smaller storage bound.
    """
    from .rewrite_index_query import query_stages, tokens
    import re
    source = candidate['source_query'].strip().rstrip(';')
    body = tokens(source[:query_stages(source)[0]['projection']])

    def conjuncts(ts):
        while (len(ts) >= 2 and ts[0]['text'] == '(' and ts[-1]['text'] == ')' and
               all(t['depth'] > ts[0]['depth'] for t in ts[1:-1])):
            ts = ts[1:-1]
        if not ts:
            return []
        depth = min(t['depth'] for t in ts)
        if any(t['depth'] == depth and t['normalized'] == ('keyword', 'OR') for t in ts):
            return []
        split = [i for i, t in enumerate(ts)
                 if t['depth'] == depth and t['normalized'] == ('keyword', 'AND')]
        if split:
            positions = [-1, *split, len(ts)]
            return [part for a, b in zip(positions, positions[1:]) for part in conjuncts(ts[a+1:b])]
        return [ts]

    def property_name(ts):
        if (len(ts) == 3 and ts[0]['normalized'][0] == 'name' and
                ts[1]['text'] == '.' and ts[2]['normalized'][0] == 'name'):
            return ts[0]['normalized'][1], ts[2]['normalized'][1]
        return None

    def literal(ts):
        text = ''.join(t['text'] for t in ts)
        if len(ts) == 1:
            if ts[0]['normalized'] in (('keyword', 'TRUE'), ('keyword', 'FALSE')):
                return bool, ts[0]['normalized'][1] == 'TRUE'
            if (len(text) >= 2 and text[0] in ('\"', "'") and text[-1] == text[0] and
                    '\\' not in text[1:-1] and text[0] not in text[1:-1]):
                return str, text[1:-1]
        if re.fullmatch(r'-?(0|[1-9][0-9]*)', text) and len(ts) in (1, 2):
            return int, int(text)
        return None

    clauses = [i for i, t in enumerate(body) if t['depth'] == 0 and
               t['normalized'] in (('keyword', 'MATCH'), ('keyword', 'WHERE'))]
    result = []
    for i, start in enumerate(clauses):
        if body[start]['normalized'] != ('keyword', 'WHERE'):
            continue
        finish = clauses[i+1] if i+1 < len(clauses) else len(body)
        for part in conjuncts(body[start+1:finish]):
            equal = [i for i, t in enumerate(part) if t['text'] == '=']
            if len(equal) != 1:
                continue
            a, b = part[:equal[0]], part[equal[0]+1:]
            for left, right in ((a, b), (b, a)):
                prop, value = property_name(left), literal(right)
                if prop is not None and value is not None:
                    result.append((*prop, *value))
    return result


def _source_property_bounds(candidate, statistics, nodes, vertices):
    """Validate complete typed source dictionaries before using a zero/total."""
    synopsis = statistics.get('property_statistics', {})
    if (synopsis.get('version') != 1 or
            synopsis.get('scope') != 'visible_typed_vertex_properties'):
        return {}
    equalities = _source_equalities(candidate)
    wanted = {(label, name) for binding, name, _, _ in equalities
              for label in nodes.get(binding, [])}
    if not wanted:
        return {}
    properties = {}
    duplicate = set()
    for prop in synopsis.get('properties', []):
        key = prop.get('vertex_type'), prop.get('property')
        if key not in wanted:
            continue
        value_type = {'STRING': str, 'BOOL': bool, 'INT32': int, 'INT64': int}.get(prop.get('type'))
        if (key[0] not in vertices or prop.get('complete') is not True or
                type(prop.get('vertex_count')) is not int or prop['vertex_count'] != vertices[key[0]] or
                type(prop.get('null_count')) is not int or prop['null_count'] < 0 or value_type is None):
            continue
        values = prop.get('values', [])
        if (not isinstance(values, list) or any(type(v.get('value')) is not value_type or
                type(v.get('count')) is not int or v['count'] < 0 for v in values) or
                len({v['value'] for v in values}) != len(values) or
                sum(v['count'] for v in values) + prop['null_count'] != vertices[key[0]]):
            continue
        if key in properties:
            duplicate.add(key)
        properties[key] = (value_type, {v['value']: v for v in values})
    for key in duplicate:
        properties.pop(key)
    result = {}
    for binding, name, value_type, value in equalities:
        for label in nodes.get(binding, []):
            prop = properties.get((label, name))
            if prop is None or prop[0] is not value_type:
                continue
            entry = prop[1].get(value, {'value': value, 'count': 0, 'endpoint_degrees': []})
            result.setdefault((binding, label), []).append((name, entry, prop[1]))
    return result


def _source_relationship_tables(names, tables):
    """Resolve catalogue group names and exact typed child-table aliases.

    The binder spells a group child as GROUP_SOURCE_DESTINATION. Construct
    those spellings from known typed statistics, rather than splitting names
    on underscores. A collision between distinct catalogue identities cannot
    establish a safe bound. Repeated group/child alternatives denote the same
    physical table and are counted once.
    """
    groups, children = {}, {}
    for key in tables:
        groups.setdefault(key[0], set()).add(key)
        children.setdefault('_'.join(key), set()).add(key)
    selected = set()
    for name in names:
        group, child = groups.get(name), children.get(name)
        if group is None and child is None:
            raise ValueError('Source relationship is absent from base statistics')
        if child is not None and (len(child) != 1 or group is not None and group != child):
            raise ValueError('Source relationship name has ambiguous typed statistics')
        selected.update(group if group is not None else child)
    return selected


def _edge_seeded_tree_bound(nodes, patterns, choices, counts, vertices, tables, endpoints):
    """Extend one physical edge binding through a connected source tree.

    A bound vertex contributes at most its complete typed maximum degree to
    the next atom. Different physical labels cannot belong to that same
    vertex, while relationship alternatives and both undirected incidences
    must add. Starting with an actual edge count keeps parallel bindings;
    this is valid for bags as well as grouped or distinct outputs. Missing
    maximum-degree evidence falls back to the whole filtered atom count.
    """
    if (not patterns or len(patterns) != len(nodes) - 1 or
            any(p['left'] == p['right'] for p in patterns)):
        return None
    caps = {}

    def extension(index, parent):
        cache_key = index, parent
        if cache_key in caps:
            return caps[cache_key]
        maxima, branches = {}, []
        for alternative in choices[index]:
            key = alternative['endpoints'][parent]
            owner = key[1] if key[3] == 'OUT' else key[2]
            maximum = endpoints.get(key, {}).get('max_degree')
            exact = (type(maximum) is int and 0 <= maximum <= tables[key[:3]] and
                     maximum * vertices[owner] >= tables[key[:3]])
            value = min(maximum, alternative['count']) if exact else alternative['count']
            maxima[owner] = maxima.get(owner, 0) + value
            branches.append(dict(endpoint=list(key), maximum_extensions=value,
                                 statistic='complete_max_degree' if exact else 'filtered_atom_count'))
        caps[cache_key] = max(maxima.values(), default=0), branches
        return caps[cache_key]

    best = None
    for seed, pattern in enumerate(patterns):
        reached = {pattern['left'], pattern['right']}
        pending = set(range(len(patterns))) - {seed}
        rows, extensions = counts[seed], []
        while pending:
            index = next((i for i in sorted(pending)
                          if (patterns[i]['left'] in reached) !=
                             (patterns[i]['right'] in reached)), None)
            if index is None:
                return None  # A disconnected component or cycle is not a tree.
            atom = patterns[index]
            parent = atom['left'] if atom['left'] in reached else atom['right']
            child = atom['right'] if parent == atom['left'] else atom['left']
            maximum, branches = extension(index, parent)
            rows *= maximum
            extensions.append(dict(edge_occurrence=index, from_binding=parent,
                                   to_binding=child, maximum_extensions=maximum, branches=branches))
            reached.add(child)
            pending.remove(index)
        if reached != set(nodes):
            return None
        if best is None or rows < best['rows']:
            best = dict(method='edge_seeded_tree_degree_bound', rows=rows,
                        seed_edge_occurrence=seed, seed_binding_rows=counts[seed],
                        tree_extensions=extensions, uses_measured_candidate_rows=False)
    return best


def source_binding_bound(candidate, statistics):
    """Bound flat-source bindings using base counts and same-vertex moments.

    An edge occurrence chooses an oriented physical edge; a pair sharing a
    node chooses two edges from that node's adjacency lists. Their counts are
    E and sum_v(deg_a(v)*deg_b(v)), respectively. Extra identity predicates,
    repeated variables, cycles and filters can only reduce these products.
    Undirected occurrences retain both allowed orientations, including loops.
    """
    _validate_base_counts(statistics)
    nodes, patterns = _flat_source_graph(candidate)
    vertices = {v['type_name']: int(v['count']) for v in statistics['vertex_type_statistics']}
    tables = {(e['type_name'], p['source_vertex'], p['destination_vertex']): int(p['count'])
              for e in statistics['edge_type_statistics'] for p in e['vertex_type_pair_statistics']}
    if any(not labels <= vertices.keys() for labels in nodes.values()):
        raise ValueError('Source node domain is absent from base statistics')
    filters = _source_property_bounds(candidate, statistics, nodes, vertices)
    degrees = statistics.get('degree_statistics', {})
    endpoint_synopses = {}
    if (degrees.get('version') == 1 and
            degrees.get('scope') == 'visible_typed_directed_endpoint_degrees'):
        for endpoint in degrees.get('endpoints', []):
            key = tuple(endpoint.get(k) for k in
                        ('relationship', 'source_vertex', 'destination_vertex', 'direction'))
            owner = key[1] if key[3] == 'OUT' else key[2]
            if (key[:3] in tables and key[3] in ('OUT', 'IN') and
                    endpoint.get('edge_count') == tables[key[:3]] and
                    endpoint.get('vertex_count') == vertices[owner]):
                endpoint_synopses[key] = endpoint
    filtered_evidence = []

    def filtered_edges(count, endpoints):
        upper = count
        for binding, key in endpoints.items():
            label = key[1] if key[3] == 'OUT' else key[2]
            for name, selected, dictionary in filters.get((binding, label), []):
                supported = selected['count']
                bound = 0 if supported == 0 else count
                maximum = endpoint_synopses.get(key, {}).get('max_degree')
                if (type(maximum) is int and 0 <= maximum <= count and
                        maximum * vertices[label] >= count):
                    bound = min(bound, supported * maximum)
                # A conditional edge count is valid only for the same typed,
                # directed base table. Validate every published value's total
                # before using an individual frequency bucket.
                conditional = []
                valid = True
                for row in dictionary.values():
                    matching = [e for e in row.get('endpoint_degrees', []) if tuple(e.get(k) for k in
                        ('relationship', 'source_vertex', 'destination_vertex', 'direction')) == key]
                    if (len(matching) != 1 or type(matching[0].get('edge_count')) is not int or
                            not 0 <= matching[0]['edge_count'] <= count or
                            row['count'] == 0 and matching[0]['edge_count'] != 0):
                        valid = False
                        break
                    conditional.append((row['value'], matching[0]['edge_count']))
                total = sum(v for _, v in conditional)
                # With no NULL vertices the dictionary partitions the entire
                # endpoint domain: every edge must belong to exactly one
                # bucket. A deficient sum is stale/inconsistent evidence, not
                # proof that a filtered candidate is smaller.
                covers_domain = sum(row['count'] for row in dictionary.values()) == vertices[label]
                if valid and total <= count and (not covers_domain or total == count):
                    bound = min(bound, dict(conditional).get(selected['value'], 0))
                if bound < count:
                    filtered_evidence.append(dict(method='source_property_filtered_edge_bound',
                        binding=binding, vertex_type=label, property=name, value=selected['value'],
                        matching_vertices=supported, endpoint=list(key), edge_binding_rows=bound,
                        uses_measured_candidate_rows=False))
                upper = min(upper, bound)
        return upper

    choices = []
    for pattern in patterns:
        selected = _source_relationship_tables(pattern['types'], tables)
        alternatives = []
        for (relation, source, destination), count in tables.items():
            if (relation, source, destination) not in selected:
                continue
            for direction, left, right in (('OUT', source, destination), ('IN', destination, source)):
                if (pattern['direction'] not in ('BOTH', direction) or
                        left not in nodes[pattern['left']] or right not in nodes[pattern['right']]):
                    continue
                endpoints = {
                    pattern['left']: (relation, source, destination, direction),
                    pattern['right']: (relation, source, destination, 'IN' if direction == 'OUT' else 'OUT')}
                # A self-loop variable has two incidences. Do not select an
                # arbitrary incidence for a pair-moment proof.
                if pattern['left'] == pattern['right']:
                    endpoints = {}
                alternatives.append({'count': filtered_edges(count, endpoints), 'endpoints': endpoints})
        choices.append(alternatives)
    counts = [sum(a['count'] for a in alternatives) for alternatives in choices]
    incident = {p[k] for p in patterns for k in ('left', 'right')}
    isolated = math.prod(sum(min([vertices[label]] + [f[1]['count']
                         for f in filters.get((node, label), [])]) for label in labels)
                         for node, labels in nodes.items() if node not in incident)
    upper = math.prod(counts) * isolated
    evidence = [{'method': 'oriented_edge_product', 'rows': upper,
                 'edge_binding_counts': counts, 'isolated_node_product': isolated}]
    evidence.extend(filtered_evidence)
    degrees = statistics.get('degree_statistics', {})
    def endpoint_key(endpoint):
        return tuple(endpoint[k] for k in ('relationship', 'source_vertex', 'destination_vertex', 'direction'))
    endpoints, moments = {}, {}
    if (degrees.get('version') == 1 and degrees.get('complete') is True and
            degrees.get('scope') == 'visible_typed_directed_endpoint_degrees'):
        for endpoint in degrees.get('endpoints', []):
            key = endpoint_key(endpoint)
            owner = key[1] if key[3] == 'OUT' else key[2]
            if (key[:3] in tables and key[3] in ('OUT', 'IN') and
                    type(endpoint.get('edge_count')) is int and type(endpoint.get('vertex_count')) is int and
                    endpoint.get('edge_count') == tables[key[:3]] and
                    endpoint.get('vertex_count') == vertices[owner]):
                endpoints[key] = endpoint
        for pair in degrees.get('pairs', []):
            first, second = endpoint_key(pair['first']), endpoint_key(pair['second'])
            value = pair.get('degree_product_sum')
            if (first in endpoints and second in endpoints and isinstance(value, int) and
                    not isinstance(value, bool) and value >= 0):
                moments[first, second] = value
    for i, j in itertools.combinations(range(len(patterns)), 2):
        shared = {patterns[i]['left'], patterns[i]['right']} & {patterns[j]['left'], patterns[j]['right']}
        for node in shared:
            joined, used = 0, []
            complete = True
            for left, right in itertools.product(choices[i], choices[j]):
                a, b = left['endpoints'].get(node), right['endpoints'].get(node)
                if a is None or b is None:
                    complete = False; break
                owner_a = a[1] if a[3] == 'OUT' else a[2]
                owner_b = b[1] if b[3] == 'OUT' else b[2]
                if owner_a != owner_b:
                    continue  # One binding cannot have two physical labels.
                value = moments.get((a, b), moments.get((b, a)))
                if value is None:
                    complete = False; break
                joined += value
                used.append({'first': list(a), 'second': list(b), 'degree_product_sum': value})
            if complete:
                bound = joined * math.prod(counts[k] for k in range(len(counts)) if k not in (i, j)) * isolated
                upper = min(upper, bound)
                evidence.append({'method': 'shared_vertex_degree_product', 'rows': bound,
                                 'edge_occurrences': [i, j], 'shared_binding': node,
                                 'moments': used})
    tree = _edge_seeded_tree_bound(nodes, patterns, choices, counts, vertices, tables, endpoints)
    if tree is not None and tree['rows'] < upper:
        upper = tree['rows']
        evidence.append(tree)
    return {'rows': upper, 'evidence': evidence,
            'source_filters': 'complete_source_property_statistics' if filters else 'ignored_conservatively'}


def key_pair_domain_bound(candidate, statistics):
    """Bound unique output identities by a mandatory base edge's pair domain.

    Trace only plain node aliases backwards across projections. Aggregation
    may change multiplicity, but cannot create a new pair of these retained
    identities. A matched edge between the two keys therefore bounds their
    final distinct pair count, even after a COUNT/SUM pipeline. Unknown scope
    changes and computed keys stop the proof rather than borrowing a name.
    """
    from .estimate_bi_index_costs import key_labels
    from .rewrite_index_query import query_stages, tokens
    _validate_base_counts(statistics)
    if (len(candidate['keys']) != 2 or candidate['kind'] not in (1, 2, 3, 4, 5) or
            candidate['storage'].get('unique_key') is False):
        return None
    domains = key_labels(candidate)
    source = candidate['source_query'].strip().rstrip(';')
    stages = query_stages(source)
    if not stages or stages[-1]['keyword'] != 'RETURN' or tokens(source[stages[-1]['tail']:]):
        return None
    def plain(expression):
        ts = tokens(expression)
        return ts[0]['normalized'][1] if len(ts) == 1 and ts[0]['normalized'][0] == 'name' else None
    names = [plain(item['expression']) for item in stages[-1]['items'][:2]]
    if len(names) != 2 or None in names or len(set(names)) != 2:
        return None
    tables = {(edge['type_name'], p['source_vertex'], p['destination_vertex']): p['count']
              for edge in statistics['edge_type_statistics'] for p in edge['vertex_type_pair_statistics']}
    vertices = {v['type_name']: v['count'] for v in statistics['vertex_type_statistics']}
    degrees, distinct = statistics.get('degree_statistics', {}), {}
    if (degrees.get('version') == 1 and degrees.get('complete') is True and
            degrees.get('distinct_pair_count_complete') is True and
            degrees.get('scope') == 'visible_typed_directed_endpoint_degrees'):
        for endpoint in degrees.get('endpoints', []):
            key = tuple(endpoint[k] for k in ('relationship', 'source_vertex', 'destination_vertex'))
            direction = endpoint.get('direction')
            owner = key[1] if direction == 'OUT' else key[2]
            count = endpoint.get('distinct_endpoint_pair_count')
            if (key in tables and direction in ('OUT', 'IN') and
                    type(endpoint.get('edge_count')) is int and endpoint['edge_count'] == tables[key] and
                    type(endpoint.get('vertex_count')) is int and endpoint['vertex_count'] == vertices[owner] and
                    type(count) is int and 0 <= count <= tables[key]):
                distinct[key] = count
    evidence = []
    for index in range(len(stages) - 1, -1, -1):
        stage = stages[index]
        # Include the entire reading region, not just the first MATCH. An
        # UNWIND/OPTIONAL or an unrecognized binding boundary stops tracing.
        begin = 0 if index == 0 else stages[index - 1]['tail']
        body = source[begin:stage['projection']]
        ts = tokens(body)
        if ts:
            probe = {'source_query': body + '\nRETURN 1',
                     'nodes': [dict(binding=n, labels=d) for n, d in zip(names, domains)]}
            try:
                nodes, patterns = _flat_source_graph(probe)
            except (ValueError, KeyError, TypeError, IndexError):
                break
            for pattern in patterns:
                if {pattern['left'], pattern['right']} != set(names):
                    continue
                try:
                    selected = _source_relationship_tables(pattern['types'], tables)
                except ValueError:
                    continue
                count, branches = 0, []
                for key, raw_count in tables.items():
                    relation, src, dst = key
                    if key not in selected:
                        continue
                    for direction, left, right in (('OUT', src, dst), ('IN', dst, src)):
                        if (pattern['direction'] not in ('BOTH', direction) or
                                left not in nodes[pattern['left']] or right not in nodes[pattern['right']]):
                            continue
                        value = distinct.get(key, raw_count)
                        count += value
                        branches.append(dict(table=list(key), direction=direction, rows=value,
                            statistic='distinct_endpoint_pair_count' if key in distinct else 'edge_count'))
                evidence.append(dict(method='mandatory_base_edge_unique_key_pair_domain', rows=count,
                    stage=index, key_bindings=list(names), branches=branches))
        if index == 0:
            break
        projection = {}
        for item in stages[index - 1]['items']:
            name = plain(item['expression'])
            output = item['alias'] or name
            if output in projection:
                projection[output] = None  # Ambiguous projection identity.
            elif output is not None:
                projection[output] = name
        names = [projection.get(name) for name in names]
        if None in names or len(set(names)) != 2:
            break
    return {'rows': min(row['rows'] for row in evidence), 'evidence': evidence} if evidence else None


def terminal_functional_path_bound(candidate, statistics):
    """Bound a functional path and fixed-hop tree extensions from its source.

    This proof consumes only complete base degree observations. Several
    relationship tables may form the path alphabet: pair moments must prove
    that their nonzero outgoing domains do not overlap. Cycles are harmless
    for this particular bound because a cycle in a functional graph cannot
    also escape to a terminal vertex. No unique-path assertion from a query
    or a materialized candidate is trusted here.
    """
    import re
    from .rewrite_index_query import query_stages, tokens
    source = candidate['source_query'].strip().rstrip(';')
    stages = query_stages(source)
    if len(stages) != 1 or stages[0]['keyword'] != 'RETURN':
        return None
    body = tokens(source[:stages[0]['projection']])
    stars = [i for i, t in enumerate(body) if t['text'] == '*' and t['depth'] == 1]
    if len(stars) != 1:
        return None
    star = stars[0]
    close = next((i for i in range(star+1, len(body))
                  if body[i]['text'] == ']' and body[i]['depth'] == 0), None)
    if close is None:
        return None
    quantifier = ''.join(t['text'] for t in body[star:close])
    if re.fullmatch(r'\*(?:(?:[0-9]+)?\.\.(?:[0-9]+)?|[0-9]+)?', quantifier) is None:
        return None
    flat = dict(candidate, source_query=source[:body[star]['begin']] + source[body[close]['begin']:])
    try:
        nodes, edges = _flat_source_graph(flat)
    except (ValueError, KeyError, TypeError, IndexError):
        return None
    opening = next((i for i in range(star - 1, -1, -1)
                    if body[i]['text'] == '[' and body[i]['depth'] == 0), None)
    recursive = [edge for edge in edges if opening is not None and
                 edge['source_begin'] == body[opening]['begin']]
    if (len(recursive) != 1 or recursive[0]['direction'] == 'BOTH' or
            len(edges) != len(nodes) - 1):
        return None
    edge = recursive[0]
    start, end = ((edge['left'], edge['right']) if edge['direction'] == 'OUT'
                  else (edge['right'], edge['left']))
    vertices = {v['type_name']: v['count'] for v in statistics['vertex_type_statistics']}
    tables = {(e['type_name'], p['source_vertex'], p['destination_vertex']): p['count']
              for e in statistics['edge_type_statistics'] for p in e['vertex_type_pair_statistics']}
    if not all(domain <= vertices.keys() for domain in nodes.values()):
        return None
    try:
        selected_keys = _source_relationship_tables(edge['types'], tables)
    except ValueError:
        return None
    selected = {key: count for key, count in tables.items() if key in selected_keys}
    # Endpoints are terminal for the whole relationship alphabet, not merely
    # for the final concrete relationship table seen in one source branch.
    if any(source_label in nodes[end] and count != 0
           for (_, source_label, _), count in selected.items()):
        return None
    degrees = statistics.get('degree_statistics', {})
    if (degrees.get('version') != 1 or
            degrees.get('scope') != 'visible_typed_directed_endpoint_degrees'):
        return None
    def identity(value):
        return tuple(value.get(k) for k in
                     ('relationship', 'source_vertex', 'destination_vertex', 'direction'))
    endpoints = {}
    for endpoint in degrees.get('endpoints', []):
        key = identity(endpoint)
        if (key[3] == 'OUT' and key[:3] in selected and
                type(endpoint.get('vertex_count')) is int and endpoint['vertex_count'] == vertices[key[1]] and
                type(endpoint.get('edge_count')) is int and endpoint['edge_count'] == selected[key[:3]] and
                type(endpoint.get('max_degree')) is int and 0 <= endpoint['max_degree'] <= 1 and
                endpoint['max_degree'] * vertices[key[1]] >= selected[key[:3]]):
            endpoints[key] = endpoint
    moments = {}
    for pair in degrees.get('pairs', []):
        a, b, value = identity(pair['first']), identity(pair['second']), pair.get('degree_product_sum')
        if a in endpoints and b in endpoints and type(value) is int and value >= 0:
            moments[a, b] = value
    reachable, previous = set(nodes[start]), None
    while previous != reachable:
        previous = set(reachable)
        reachable |= {destination for (_, source_label, destination), count in selected.items()
                      if source_label in reachable and count != 0}
    used = []
    for label in sorted(reachable):
        incidences = [(*key, 'OUT') for key, count in selected.items() if key[1] == label and count != 0]
        if any(key not in endpoints for key in incidences):
            return None
        for a, b in itertools.combinations(incidences, 2):
            if moments.get((a, b), moments.get((b, a))) != 0:
                return None
        used.extend(dict(endpoint=list(key), max_degree=endpoints[key]['max_degree']) for key in incidences)
    source_rows = sum(vertices[label] for label in nodes[start])
    rows, extensions = source_rows, []
    if len(edges) != 1:
        # Join a recursive source to fixed-hop atoms only along a tree. For
        # each already bound vertex, a new atom contributes at most its exact
        # typed maximum degree (or its whole-table count when unavailable).
        # The POST <- CONTAINEROF step is therefore one extension per root
        # when source statistics prove one forum per post. Repeated/cyclic
        # atoms need a different multiplicity proof and remain unsupported.
        all_endpoints = {}
        for endpoint in degrees.get('endpoints', []):
            key = identity(endpoint)
            owner = key[1] if key[3] == 'OUT' else key[2]
            maximum = endpoint.get('max_degree')
            if (key[:3] in tables and key[3] in ('OUT', 'IN') and
                    type(endpoint.get('edge_count')) is int and
                    type(endpoint.get('vertex_count')) is int and
                    endpoint.get('edge_count') == tables[key[:3]] and
                    endpoint.get('vertex_count') == vertices[owner] and
                    type(maximum) is int and 0 <= maximum <= tables[key[:3]] and
                    maximum * vertices[owner] >= tables[key[:3]]):
                all_endpoints[key] = maximum
        reached = {start}
        pending = list(edges)
        while pending:
            matched = next((atom for atom in pending
                if (atom['left'] in reached) != (atom['right'] in reached)), None)
            if matched is None:
                return None
            pending.remove(matched)
            parent = matched['left'] if matched['left'] in reached else matched['right']
            child = matched['right'] if parent == matched['left'] else matched['left']
            if matched is edge:
                if parent != start or child != end:
                    return None
                maximum, branches = 1, []
            else:
                selected_keys = _source_relationship_tables(matched['types'], tables)
                maxima, branches = {}, []
                for key in sorted(selected_keys):
                    _, src, dst = key
                    for direction, left, right in (('OUT', src, dst), ('IN', dst, src)):
                        if (matched['direction'] not in ('BOTH', direction) or
                                left not in nodes[matched['left']] or right not in nodes[matched['right']]):
                            continue
                        owner = left if parent == matched['left'] else right
                        endpoint = (*key, direction if parent == matched['left'] else
                                    'IN' if direction == 'OUT' else 'OUT')
                        value = all_endpoints.get(endpoint, tables[key])
                        maxima[owner] = maxima.get(owner, 0) + value
                        branches.append(dict(endpoint=list(endpoint), maximum_extensions=value,
                            statistic='max_degree' if endpoint in all_endpoints else 'edge_count'))
                maximum = max(maxima.values(), default=0)
            rows *= maximum
            extensions.append(dict(from_binding=parent, to_binding=child,
                                   maximum_extensions=maximum, branches=branches))
            reached.add(child)
        if reached != set(nodes):
            return None
    method = ('terminal_functional_recursive_source' if len(edges) == 1 else
              'terminal_functional_recursive_tree_source')
    return dict(rows=rows, evidence=[dict(method=method, rows=rows,
        source_vertex_count=source_rows, tree_extensions=extensions,
        source_binding=start, source_labels=sorted(nodes[start]), terminal_labels=sorted(nodes[end]),
        functional_outgoing_endpoints=used, disjoint_endpoint_supports_proved=True,
        uses_measured_candidate_rows=False)])


def materialized_row_bound(candidate, statistics):
    """Keep storage admission bounds separate from query-cost point estimates."""
    from .estimate_bi_index_costs import Statistics, key_labels
    _validate_base_counts(statistics)
    stats = Statistics(statistics)
    unique = candidate['kind'] in (1, 2, 3, 4, 5) and candidate['storage'].get('unique_key') is not False
    evidence, limits = [], []
    if unique:
        domain = math.prod(stats.domain(labels) for labels in key_labels(candidate))
        limits.append(domain)
        evidence.append({'method': 'declared_unique_graph_key_domain', 'rows': domain})
    try:
        source = source_binding_bound(candidate, statistics)
        limits.append(source['rows']); evidence.extend(source['evidence'])
        source_error = None
    except (ValueError, KeyError, TypeError, IndexError) as error:
        source_error = str(error)
    try:
        recursive = terminal_functional_path_bound(candidate, statistics)
        if recursive is not None:
            limits.append(recursive['rows']); evidence.extend(recursive['evidence'])
    except (ValueError, KeyError, TypeError, IndexError):
        pass  # Unsupported query scopes cannot invalidate the other bounds.
    if unique:
        try:
            pair = key_pair_domain_bound(candidate, statistics)
            if pair is not None:
                limits.append(pair['rows']); evidence.extend(pair['evidence'])
        except (ValueError, KeyError, TypeError, IndexError):
            pass  # The declared unique-key domain remains the conservative fallback.
    if not limits:
        raise ValueError('No metadata row bound for native bag: ' + str(source_error))
    return {'version': ROW_BOUND_VERSION, 'rows': min(limits), 'is_proven_row_bound': True,
            'unique_graph_keys': unique, 'evidence': evidence,
            'unsupported_source_bound': source_error,
            'uses_measured_candidate_rows': False, 'changes_query_cost_cardinality': False}


def allocated(n):
    return (int(n)+4095)//4096*4096


def vertex_capacity(n):
    return max(4096,n+n//4)


def edge_capacity(n):
    """Capacity requested by PropertyGraph::Open for an existing edge table."""
    return max(4096,n+(n+4)//5)


def transactional_edge_capacity(n):
    """Bound a fresh FILL's unbundled columns, including subsequent reopen.

    AP BatchAddEdges(supplier) delegates to UpdateTransaction::AddEdge, which
    grows a full column table from 4096 by c += floor(c/4). For n insertions
    the first capacity >= n is exact, independent of row order. Reopen retains
    that capacity and requests at least ceil(6*n/5). Both functions are
    monotone, so a source row upper bound can replace n without observation.
    """
    capacity = 4096
    while capacity < n:
        capacity += capacity // 4
    return max(capacity, edge_capacity(n))


def transactional_adjacency_capacity_bound(rows, vertices):
    """Bound all degree skews for MutableCsr::put_edge's 8,12,18,... growth.

    A nonempty list starts at 8 slots. If it grows at degree d>8, the preceding
    capacity c is <= d-1 and the new capacity is floor(3*c/2). Hence every
    final list satisfies C(d) <= (3*d+13)/2, including d=1 where equality is
    attained. At most min(rows,vertices) lists are nonempty; summing and taking
    the integer floor proves this bound. No degree distribution is assumed.
    """
    if rows <= 0 or vertices <= 0:
        return 0
    return (3 * rows + 13 * min(rows, vertices)) // 2


def uniform_adjacency_capacity(rows, vertices):
    """Sum ceil(1.2*degree) under a uniform integer degree prior."""
    if not vertices:return 0
    q,r=divmod(rows,vertices)
    return (vertices-r)*((6*q+4)//5)+r*((6*(q+1)+4)//5)


def adjacency_capacity_bound(rows, vertices):
    """Bound a fresh bulk FILL's CSR slots for every possible degree skew.

    MutableCsr uses ceil(float(degree) * 1.2f). Binary32's 1.2 is exactly
    5033165/4194304; each conversion/multiplication rounds by at most 2^-24
    relatively. Sum ceil(x_i) <= ceil(sum x_i) + nonzero_count - 1.
    This includes floating-point rounding at multiples of five, where using
    the rational 6/5 alone can be one slot too small for an adjacency list.
    """
    if rows <= 0 or vertices <= 0:
        return 0
    factor = F(5033165, 4194304) * F(16777217, 16777216) ** 2
    exact = rows * factor
    return -(-exact.numerator // exact.denominator) + min(rows, vertices) - 1


def _bundled(fields):
    # EdgeSchema::is_bundled: zero/one primitive property lives in the CSR.
    return not fields or len(fields) == 1 and fields[0] != 'STRING'


def _neighbor_record_bytes(fields):
    from .estimate_bi_index_costs import type_width
    if not fields:
        return 8  # vid_t + timestamp_t, MutableNbr<EmptyType> specialization.
    width = type_width(fields[0]) if _bundled(fields) else 8  # uint64 row id.
    alignment = max(4, width)
    return ((8 + width + alignment - 1) // alignment) * alignment


def _source_edge_fields(schema, relationship):
    """Read the pre-candidate carrier schema, never a hypothetical new REL.

    None means absent metadata. Its caller charges the worst bundled-to-column
    conversion instead of assuming the existing carrier already has columns.
    More than one property or a STRING proves unbundled storage without needing
    to decode unrelated source value types.
    """
    tables = (schema or {}).get('schema', {}).get('edge_types', [])
    table = next((table for table in tables if table['type_name'] == relationship), None)
    if table is None or 'properties' not in table:
        return None
    properties = table['properties']
    if len(properties) > 1:
        return ['existing_unbundled_property'] * len(properties)
    if not properties:
        return []
    spec = properties[0]['property_type']
    if 'string' in spec:
        return ['STRING']
    if 'temporal' in spec:
        temporal = spec['temporal']
        return ['DATE' if 'date' in temporal else 'INTERVAL' if 'interval' in temporal else 'TIMESTAMP']
    primitive = spec.get('primitive_type', '')
    types = {**{'DT_SIGNED_INT' + str(width): 'INT' + str(width) for width in (8,16,32,64)},
             **{'DT_UNSIGNED_INT' + str(width): 'UINT' + str(width) for width in (8,16,32,64)},
             'DT_BOOL':'BOOL', 'DT_FLOAT':'FLOAT', 'DT_DOUBLE':'DOUBLE'}
    if primitive not in types:
        raise ValueError('Unknown source edge storage type: ' + str(spec))
    return [types[primitive]]


def _source_edge_strategies(schema, relationship, source, destination):
    tables = (schema or {}).get('schema', {}).get('edge_types', [])
    table = next((table for table in tables if table['type_name'] == relationship), {})
    pair = next((pair for pair in table.get('vertex_type_pair_relations', [])
                 if pair['source_vertex'] == source and pair['destination_vertex'] == destination), {})
    relation = pair.get('relation', '').upper().replace('_TO_', '_')
    return {'MANY_MANY':('multiple','multiple'), 'ONE_MANY':('multiple','single'),
            'MANY_ONE':('single','multiple'), 'ONE_ONE':('single','single')}.get(
                relation, ('unknown','unknown'))


def _rebuilt_csr_growth(rows, vertices, old_width, new_width, strategy):
    # The old .nbr file has at least one slot per live edge. Its degree file
    # has at least one INT32 per live vertex; an old .cap file may be absent.
    slots = adjacency_capacity_bound(rows, vertices)
    reserved = vertex_capacity(vertices)
    multiple = (max(0, allocated(slots*new_width)-allocated(rows*old_width)) +
                allocated(reserved*4) +
                max(0, allocated(reserved*4)-allocated(vertices*4)))
    # SingleMutableCsr stores one neighbor record per reserved vertex even
    # when very few source vertices have an edge. It has no deg/cap arrays.
    single = max(0, allocated(reserved*new_width)-allocated(vertices*old_width))
    if strategy == 'single':
        return reserved, single
    if strategy == 'multiple':
        return slots, multiple
    # No multiplicity evidence means either implementation must be covered.
    return max(slots,reserved), max(multiple,single)


def storage_bytes(kind, domains, columns, rows, stats, *, presence=False, relationship=None, pairs=None, exact_empty_batch=False, internal_columns=(), row_bound=None, schema=None):
    from .estimate_bi_index_costs import type_width
    fields=[c['type'] for c in columns]+(['BOOL'] if presence else [])
    private_fields=[c['type'] for c in internal_columns]
    fields += private_fields
    def column_bytes(capacity, selected_fields=None):
        # Primitive nulls use reserved values in this backend. String columns
        # have an item array plus variable-width payload; retain the explicit
        # 32-byte payload prior until projected-value lengths are available.
        return sum(allocated(capacity*type_width(t)) if t!='STRING' else
                   allocated(capacity*8)+allocated(capacity*32)+4096
                   for t in (fields if selected_fields is None else selected_fields))
    components=[]
    if kind=='vertex':
        for label in domains[0]:
            cap=vertex_capacity(stats.vertices[label])
            components.append({'carrier':label,'capacity':cap,'columns_bytes':column_bytes(cap),
                               'internal_columns_bytes':column_bytes(cap, private_fields)})
    elif kind=='edge':
        pairs=pairs or [(s,d) for s,d in itertools.product(*domains) if (relationship,s,d) in stats.edges]
        source_fields = _source_edge_fields(schema, relationship)
        for s,d in pairs:
            count=stats.edges[relationship,s,d]
            cap=edge_capacity(count)
            component = {'carrier':[relationship,s,d],'capacity':cap,'columns_bytes':column_bytes(cap),
                         'internal_columns_bytes':column_bytes(cap, private_fields),
                         'capacity_route':'existing_unbundled_columns',
                         'source_property_count':None if source_fields is None else len(source_fields)}
            if source_fields is None or _bundled(source_fields):
                # Adding the first/second primitive property rebuilds both CSRs
                # from the complete existing edge set with bulk 1.2 padding.
                # Existing inline payload becomes a new column if unbundled.
                # Unknown metadata takes the wider conversion with one INT64
                # source payload and the smallest possible old CSR record.
                old_fields = ['INT64'] if source_fields is None else source_fields
                final_fields = old_fields + fields
                final_bundled = _bundled(final_fields)
                old_width = 8 if source_fields is None else _neighbor_record_bytes(old_fields)
                new_width = _neighbor_record_bytes(final_fields)
                strategies = _source_edge_strategies(schema, relationship, s, d)
                outgoing, out_growth = _rebuilt_csr_growth(count, stats.vertices[s], old_width, new_width, strategies[0])
                incoming, in_growth = _rebuilt_csr_growth(count, stats.vertices[d], old_width, new_width, strategies[1])
                component.update(capacity_route=('existing_bundled_bulk_rebuild' if source_fields is not None
                                                  else 'unknown_source_layout_conservative_bulk_rebuild'),
                    columns_bytes=0 if final_bundled else column_bytes(cap)+column_bytes(cap,old_fields),
                    internal_columns_bytes=0 if final_bundled else column_bytes(cap,private_fields),
                    bundled=final_bundled, neighbor_record_bytes=new_width,
                    outgoing_slots=outgoing, incoming_slots=incoming,
                    adjacency_bytes=out_growth+in_growth, csr_strategies=list(strategies),
                    moved_source_columns_bytes=0 if final_bundled else column_bytes(cap,old_fields),
                    statistics_file_bytes=0 if final_bundled else 4096,
                    source_schema_evidence='provided_carrier_properties' if source_fields is not None else 'unknown')
            components.append(component)
    else:
        pairs=pairs or list(itertools.product(*domains))
        weights=[stats.vertices[s]*stats.vertices[d] for s,d in pairs];total=sum(weights)
        exact=[F(rows*w,total) if total else F(0) for w in weights]
        counts=[int(x) for x in exact]
        for i in sorted(range(len(pairs)),key=lambda i:(-(exact[i]-counts[i]),i))[:rows-sum(counts)]:counts[i]+=1
        if row_bound is not None:
            # A global upper bound cannot be split by a uniform type prior.
            # Charge each branch's possible maximum; their maxima need not be
            # simultaneously attainable, which only makes this conservative.
            counts = [min(rows, weight) if row_bound['unique_graph_keys'] else rows for weight in weights]
        for (s,d),count in zip(pairs,counts):
            bundled = _bundled(fields)
            nbr_width = _neighbor_record_bytes(fields)
            # Both supplier and internal-ID AP routes insert transactionally.
            # Private columns are added before the first fresh derived row;
            # rebuilding the empty CSR does not grant a bulk-load capacity.
            outgoing=transactional_adjacency_capacity_bound(count,stats.vertices[s])
            incoming=transactional_adjacency_capacity_bound(count,stats.vertices[d])
            arrays = 2
            adjacency=(allocated(outgoing*nbr_width)+allocated(incoming*nbr_width)
                       +arrays*allocated(vertex_capacity(stats.vertices[s])*4)
                       +arrays*allocated(vertex_capacity(stats.vertices[d])*4)+8192)
            cap = transactional_edge_capacity(count)
            components.append({'carrier':[s,d],'rows':count,'capacity':cap,
                'columns_bytes':0 if bundled else column_bytes(cap),'adjacency_bytes':adjacency,
                'internal_columns_bytes':0 if bundled else column_bytes(cap, private_fields),
                'bundled':bundled, 'statistics_file_bytes':0 if bundled else 4096,
                'capacity_route':'transactional_fresh_' + ('bundled_scalar' if fields else 'bundled_empty')
                                  if bundled else 'transactional_fresh_unbundled',
                'neighbor_record_bytes':nbr_width,'outgoing_slots':outgoing,'incoming_slots':incoming,
                'exact_empty_batch':False})
    return {'estimated_bytes':sum(c['columns_bytes']+c.get('adjacency_bytes',0)+c.get('statistics_file_bytes',0)
                                 for c in components)+4096,
            'physical_layout_model':'native_transactional_fill_capacity_v4','allocation_unit':4096,
            'components':components,'shared_catalog_reserve_bytes':4096,
            'internal_columns':list(internal_columns), 'row_bound': row_bound,
            'legacy_exact_empty_batch_hint_ignored':bool(exact_empty_batch),
            'assumptions':['Transactional fresh CSR padding bounded for arbitrary degree; row bound supplied separately.',
                           'Fresh column capacity follows AddEdge 5/4 growth then the 6/5 minimum requested at reopen.',
                           'Existing bundled-property conversion follows the separate bulk CSR rebuild, with old inline values moved to columns.',
                           'Existing source carrier capacities use the normalized snapshot Open prior; no graph updates or source tombstone slack is inferred.',
                           'Degree/capacity arrays include vertex capacity after PropertyGraph::Open, not only live vertices.',
                           'Fresh transactional FILL; subsequent graph updates and transient WAL/RAM are outside this checkpoint budget.',
                           '32-byte average STRING payload; no measured per-candidate footprint.',
                           'Catalog/file-system metadata reserves are explicit estimates, not a proven filesystem byte bound.']}
