"""Metadata space estimates for native columns and bidirectional CSR layouts.

Capacity rules come from PropertyGraph::Open and MutableCsr::batch_put_edges.
No selected-view measurement or manual-candidate identity is an input.
"""
import itertools
from fractions import Fraction as F
import math


MAINTENANCE_LAYOUT_VERSION = 'native_fill_internal_states_v2_normalized_projection'
ROW_BOUND_VERSION = 'native_source_binding_bound_v1'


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
        return {'version': MAINTENANCE_LAYOUT_VERSION, 'route': route,
                'internal_columns': ([{'type': 'INT64', 'role': 'group_row_count'}]
                                     if count else []),
                'evidence': 'native_binder_contract', 'uses_measured_storage': False}

    columns = candidate['columns']
    kind = candidate['storage']['kind']
    if not columns:
        return result('no_aggregate_values')
    domains = key_labels(candidate)
    typed_split = any(len(domain) != 1 for domain in domains)
    source = candidate['source_query'].strip().rstrip(';')
    stages = query_stages(source)
    if not stages:
        raise ValueError('Cannot determine native FILL aggregation layout')
    signed = all(c['type'] in ('INT32', 'INT64') for c in columns)
    has_presence = kind != 'derived_edge' and count_presence(candidate) is None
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
        if name not in ('COUNT', 'SUM') or column.get('distinct') or any(
                t['depth'] == 1 and t['normalized'] == ('keyword', 'DISTINCT')
                for t in value[2:-1]):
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
                _, labels, i = entity(ts, i + 1, '[', ']')
                if i >= len(ts) or ts[i]['text'] != '-':
                    raise ValueError('Unsupported relationship orientation')
                i += 1
                outgoing = i < len(ts) and ts[i]['text'] == '>'
                i += int(outgoing)
                if incoming and outgoing:
                    raise ValueError('Unsupported relationship orientation')
                right, _, i = entity(ts, i, '(', ')')
                edges.append({'left': left, 'right': right, 'types': set(labels),
                              'direction': 'IN' if incoming else 'OUT' if outgoing else 'BOTH'})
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
    choices = []
    for pattern in patterns:
        if not pattern['types'] <= {key[0] for key in tables}:
            raise ValueError('Source relationship is absent from base statistics')
        alternatives = []
        for (relation, source, destination), count in tables.items():
            if relation not in pattern['types']:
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
                alternatives.append({'count': count, 'endpoints': endpoints})
        choices.append(alternatives)
    counts = [sum(a['count'] for a in alternatives) for alternatives in choices]
    incident = {p[k] for p in patterns for k in ('left', 'right')}
    isolated = math.prod(sum(vertices[label] for label in labels)
                         for node, labels in nodes.items() if node not in incident)
    upper = math.prod(counts) * isolated
    evidence = [{'method': 'oriented_edge_product', 'rows': upper,
                 'edge_binding_counts': counts, 'isolated_node_product': isolated}]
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
    return {'rows': upper, 'evidence': evidence, 'source_filters': 'ignored_conservatively'}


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
                if not pattern['types'] <= {key[0] for key in tables}:
                    continue
                count, branches = 0, []
                for key, raw_count in tables.items():
                    relation, src, dst = key
                    if relation not in pattern['types']:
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
    return max(4096,n+(n+4)//5)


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


def storage_bytes(kind, domains, columns, rows, stats, *, presence=False, relationship=None, pairs=None, exact_empty_batch=False, internal_columns=(), row_bound=None):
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
        for s,d in pairs:
            count=stats.edges[relationship,s,d]
            cap=edge_capacity(count)
            components.append({'carrier':[relationship,s,d],'capacity':cap,'columns_bytes':column_bytes(cap),
                               'internal_columns_bytes':column_bytes(cap, private_fields)})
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
            nbr_width=16 if fields else 8
            exact_batch = exact_empty_batch and not fields
            outgoing=count if exact_batch else adjacency_capacity_bound(count,stats.vertices[s])
            incoming=count if exact_batch else adjacency_capacity_bound(count,stats.vertices[d])
            arrays = 1 if exact_batch else 2
            adjacency=(allocated(outgoing*nbr_width)+allocated(incoming*nbr_width)
                       +arrays*allocated(vertex_capacity(stats.vertices[s])*4)
                       +arrays*allocated(vertex_capacity(stats.vertices[d])*4)+8192)
            components.append({'carrier':[s,d],'rows':count,'capacity':edge_capacity(count),
                'columns_bytes':column_bytes(edge_capacity(count)),'adjacency_bytes':adjacency,
                'internal_columns_bytes':column_bytes(edge_capacity(count), private_fields),
                'neighbor_record_bytes':nbr_width,'outgoing_slots':outgoing,'incoming_slots':incoming,
                'exact_empty_batch':exact_batch})
    return {'estimated_bytes':sum(c['columns_bytes']+c.get('adjacency_bytes',0) for c in components)+4096,
            'physical_layout_model':'native_capacity_csr_degree_bound_v3','allocation_unit':4096,
            'components':components,'shared_catalog_reserve_bytes':4096,
            'internal_columns':list(internal_columns), 'row_bound': row_bound,
            'assumptions':['CSR padding bounded for arbitrary integer degree; row bound supplied separately.',
                           'Degree/capacity arrays include vertex capacity after PropertyGraph::Open, not only live vertices.',
                           'Fresh bulk FILL; subsequent graph updates are outside this snapshot budget.',
                           '32-byte average STRING payload; no measured per-candidate footprint.',
                           'Independent catalog reserve makes the additive model conservative for shared metadata.']}
