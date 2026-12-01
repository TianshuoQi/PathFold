"""Represent endpoint associations without assuming a single scalar destination.

Only source syntax and typed primary-key identities are used. A fixed MATCH
stores one derived edge per source row, including parallel matches. A recursive
mapping retains its endpoint set and remains subject to the rewriter's separate
proof that the consuming query is insensitive to path duplication.
"""
import copy


def endpoint_pair_realization(original, primary_keys=None):
    if __package__:
        from .rewrite_index_query import ident, query_stages, tokens
    else:
        from rewrite_index_query import ident, query_stages, tokens

    candidate = copy.deepcopy(original)
    residual = _pair_projection_realization(original)
    if residual is not None:
        return residual
    if (candidate.get('kind') not in (0, 4) or
            candidate.get('storage', {}).get('kind') != 'vertex' or
            len(candidate.get('keys', [])) != 1 or not candidate.get('columns')):
        return candidate, None
    columns = candidate['columns']
    if candidate['kind'] == 4 and len(columns) > 1:
        partial = _partial_endpoint_realization(original, primary_keys)
        if partial is not None:
            return partial
    column = columns[0]
    expression = column.get('expression', {})
    if (any(c.get('kind') not in (0, 5) or c.get('expression', {}).get('kind') != 2 or
            c.get('expression', {}).get('children') for c in columns) or
            any(c['expression'].get('binding') != expression.get('binding') for c in columns)):
        return candidate, None
    source = candidate['source_query'].strip().rstrip(';')
    stages = query_stages(source)
    if (len(stages) != 1 or stages[0]['keyword'] != 'RETURN' or
            tokens(source[stages[0]['tail']:]) or
            len(stages[0]['items']) != len(columns) + 1):
        return candidate, None
    stage = stages[0]
    key = tokens(stage['items'][0]['expression'])
    values = [tokens(item['expression']) for item in stage['items'][1:]]
    value = values[0]
    if (len(key) != 1 or key[0]['normalized'][0] != 'name' or
            any(len(v) != 3 or v[0]['normalized'][0] != 'name' or
                v[1]['text'] != '.' or v[2]['normalized'] != ('name', c['expression'].get('name'))
                for c, v in zip(columns, values)) or
            any(v[0]['normalized'] != value[0]['normalized'] for v in values)):
        return candidate, None
    nodes = {node['binding']: node for node in candidate['nodes']}
    anchor, destination = candidate['keys'][0], expression.get('binding')
    labels = nodes.get(destination, {}).get('labels', [])
    if (destination == anchor or anchor not in nodes or not labels or
            not nodes[anchor].get('labels') or any(
                c['expression'].get('type') != c.get('type') for c in columns)):
        return candidate, None
    if candidate['kind'] == 4 and (len(columns) != 1 or len(labels) != 1 or
            expression.get('nullable') is not False or column.get('kind') != 5):
        return candidate, None
    if (candidate['kind'] == 4 and primary_keys is not None and
            primary_keys.get(labels[0]) != expression.get('name')):
        raise ValueError('Endpoint-pair lowering requires the typed destination catalog primary key')
    body = tokens(source[:stage['projection']])
    if (not body or body[0]['normalized'] != ('keyword', 'MATCH') or any(
            t['depth'] == 0 and t['kind'] == 'word' and t['text'].upper() in
            ('OPTIONAL', 'UNWIND', 'CALL', 'UNION', 'WITH', 'USING') for t in body)):
        return candidate, None
    relationships = []
    for i, token in enumerate(body):
        if token['depth'] == 0 and token['text'] == '[':
            end = next((j for j in range(i + 1, len(body))
                        if body[j]['depth'] == 0 and body[j]['text'] == ']'), None)
            if end is None:
                raise ValueError('Unclosed endpoint source relationship')
            relationships.append(body[i + 1:end])
    if not relationships:
        return candidate, None
    recursive = any(any(t['depth'] == 1 and t['text'] == '*' for t in edge)
                    for edge in relationships)
    if recursive and (candidate['kind'] != 4 or len(relationships) != 1 or
                      len(nodes) != 2 or not stage['distinct'] or
                      any(t['normalized'] == ('keyword', 'WHERE') for t in body)):
        return candidate, None
    # A primary-key scalar and its typed node identify the same destination.
    # Fixed sources deliberately restore the MATCH bag: their old DISTINCT
    # relied on the unpersisted single-destination/path constraint.
    physical_source = (source[:stage['projection']] + 'RETURN ' +
                       ('DISTINCT ' if recursive else '') +
                       stage['items'][0]['expression'] + ' AS key_0, ' +
                       ident(value[0]['normalized'][1]) + ' AS key_1')
    transform = {
        'kind': ('recursive_endpoint_pair_set_v1' if recursive else
                 'fixed_endpoint_pair_bag_v1'),
        'logical_source_query': original['source_query'],
        'physical_source_query': physical_source,
        'logical_keys': list(original['keys']),
        'logical_columns': copy.deepcopy(original['columns']),
        'logical_storage': copy.deepcopy(original['storage']),
        'physical_keys': [anchor, destination],
        'retained_identity': {'binding': destination, 'labels': list(labels),
                              'properties': [c['expression']['name'] for c in columns]},
        'source_cardinality': ('same_typed_endpoint_set' if recursive else
                               'requires_physical_source_estimate'),
        'does_not_assume_single_destination': True,
    }
    if recursive:
        transform['logical_nodes'] = copy.deepcopy(original['nodes'])
        transform['source_edges'] = _projection_source_edges(source[:stage['projection']], nodes)
    candidate.update(kind=4 if recursive else 0, keys=[anchor, destination], columns=[],
                     source_query=physical_source)
    candidate['storage'] = {
        'kind': 'derived_edge', 'source_labels': list(nodes[anchor]['labels']),
        'destination_labels': list(labels), 'relationship_type': '',
        'unique_key': recursive, 'covers_all_keys': True, 'preserves_null': True,
        'preserves_group_presence': True, 'resolves_destination_id': False,
        'scalar_types': [], 'structural_key': transform['kind'] + ':' + original['definition_key'],
    }
    return candidate, transform


def _projection_source_edges(text, nodes):
    """Keep canonical recursive bounds while sharing the fixed-pattern parser."""
    import re
    if __package__:
        from .rewrite_index_query import tokens
        from .index_native_distinct_identity import _simple_edges
    else:
        from rewrite_index_query import tokens
        from index_native_distinct_identity import _simple_edges
    ts = tokens(text)
    masked, bounds = list(text), {}
    for i, token in enumerate(ts):
        if token['depth'] != 0 or token['text'] != '[':
            continue
        end = next((j for j in range(i + 1, len(ts))
                    if ts[j]['depth'] == 0 and ts[j]['text'] == ']'), None)
        if end is None:
            raise ValueError('Unclosed pair projection source relationship')
        stars = [j for j in range(i + 1, end) if ts[j]['text'] == '*']
        if not stars:
            continue
        if len(stars) != 1 or ts[i + 1]['normalized'][0] != 'name':
            raise ValueError('Unsupported recursive pair projection source')
        begin, finish = ts[stars[0]]['begin'], ts[end]['begin']
        match = re.fullmatch(r'\*\s*(\d+)\s*\.\s*\.\s*(\d*)\s*', text[begin:finish])
        if match is None:
            raise ValueError('Recursive pair projection requires explicit canonical bounds')
        lower = int(match[1])
        upper = int(match[2]) if match[2] else 2**32 - 1
        if not 0 <= lower <= upper <= 2**32 - 1:
            raise ValueError('Invalid recursive pair projection bounds')
        bounds[ts[i + 1]['normalized'][1]] = (lower, upper, not match[2])
        masked[begin:finish] = ' ' * (finish - begin)
    masked = ''.join(masked)
    edges = _simple_edges(masked, nodes)
    cursor = 0
    for edge in edges:
        begin = masked.index(edge['text'], cursor)
        cursor = begin + len(edge['text'])
        edge['text'] = text[begin:cursor]
        edge['recursive'] = edge['binding'] in bounds
        edge['lower_bound'], edge['upper_bound'], edge['unbounded'] = bounds.get(edge['binding'], (1, 1, False))
    return edges


def _pair_projection_realization(original):
    """Materialize existing pair keys and retain their property branch online.

    This family is a two/three-edge chain. One end edge joins the existing
    keys; the opposite leaf supplies all projected properties. Keeping that
    branch in the original MATCH preserves its multiplicity and NULL values
    without assuming that either key identifies a unique property node.
    """
    if __package__:
        from .rewrite_index_query import ident, query_stages, signature
    else:
        from rewrite_index_query import ident, query_stages, signature
    keys, columns = original.get('keys', []), original.get('columns', [])
    if (original.get('kind') != 0 or len(keys) != 2 or len(set(keys)) != 2 or
            not columns or original.get('predicates') or
            original.get('storage', {}).get('kind') != 'derived_edge'):
        return None
    nodes = {node['binding']: node for node in original.get('nodes', [])}
    target = columns[0].get('expression', {}).get('binding')
    if (target in keys or target not in nodes or any(key not in nodes for key in keys) or
            any(not node.get('labels') for node in nodes.values()) or any(
                column.get('kind') != 0 or column.get('expression', {}).get('kind') != 2 or
                column['expression'].get('children') or column['expression'].get('binding') != target or
                column['expression'].get('type') != column.get('type') for column in columns)):
        return None
    source = original.get('source_query', '').strip().rstrip(';')
    try:
        stages = query_stages(source)
        if (len(stages) != 1 or stages[0]['keyword'] != 'RETURN' or stages[0]['distinct'] or
                source[stages[0]['tail']:].strip() or len(stages[0]['items']) != 2 + len(columns)):
            return None
        stage = stages[0]
        expressions = [ident(key) for key in keys] + [
            ident(target) + '.' + ident(column['expression']['name']) for column in columns]
        if any(signature(item['expression']) != signature(expression)
               for item, expression in zip(stage['items'], expressions)):
            return None
        edges = _projection_source_edges(source[:stage['projection']], nodes)
    except (KeyError, ValueError, TypeError):
        return None
    if len(edges) not in (2, 3) or len(nodes) != len(edges) + 1:
        return None
    neighbors = {name: set() for name in nodes}
    for edge in edges:
        neighbors[edge['source']].add(edge['destination'])
        neighbors[edge['destination']].add(edge['source'])
    joined = {keys[0]}
    for _ in nodes:
        joined |= {neighbor for node in joined for neighbor in neighbors[node]}
    if (joined != set(nodes) or any(len(adjacent) not in (1, 2) for adjacent in neighbors.values()) or
            len(neighbors[target]) != 1 or sorted(len(neighbors[key]) for key in keys) != [1, 2]):
        return None
    connecting = [edge for edge in edges if {edge['source'], edge['destination']} == set(keys)]
    if len(connecting) != 1:
        return None
    materialized = connecting[0]
    online = [edge for edge in edges if edge is not materialized]
    if (any(edge['recursive'] for edge in online) or
            any(set(materialized['types']) & set(edge['types']) for edge in online)):
        return None
    recursive = materialized['recursive']
    physical_source = ('MATCH ' + materialized['text'] + '\nRETURN ' +
                       ('DISTINCT ' if recursive else '') +
                       ', '.join(ident(key) + ' AS key_' + str(i) for i, key in enumerate(keys)))
    transform = dict(kind=('recursive_pair_projection_residual_v1' if recursive else
                           'fixed_pair_projection_residual_v1'), physical_keys=list(keys),
        logical_source_query=original['source_query'], physical_source_query=physical_source,
        logical_keys=list(keys), logical_columns=copy.deepcopy(columns),
        logical_storage=copy.deepcopy(original['storage']), logical_nodes=copy.deepcopy(original['nodes']),
        source_edges=copy.deepcopy(edges), materialized_relationship=materialized['binding'],
        online_relationships=[edge['binding'] for edge in online],
        source_cardinality='requires_physical_source_estimate',
        requires_duplicate_insensitive_use=recursive, does_not_assume_single_destination=True)
    candidate = copy.deepcopy(original)
    candidate.update(kind=4 if recursive else 0, columns=[], source_query=physical_source,
                     nodes=[copy.deepcopy(nodes[key]) for key in keys])
    candidate['storage'].update(unique_key=recursive, source_labels=list(nodes[keys[0]]['labels']),
        destination_labels=list(nodes[keys[1]]['labels']), relationship_type='', scalar_types=[],
        resolves_destination_id=False, structural_key=transform['kind'] + ':' + original['definition_key'])
    return candidate, transform


def _rewrite_pair_projection_read(use, read, transform, query_parts):
    if __package__:
        from .index_native_distinct_identity import _mapped_edges, _relationship_text
        from .rewrite_index_query import signature
    else:
        from index_native_distinct_identity import _mapped_edges, _relationship_text
        from rewrite_index_query import signature
    if (use.get('scope', 'local') != 'local' or read.get('optional') or
            read.get('match_predicates') or read.get('no_match_projections') or
            use.get('edge_identity_predicates')):
        raise ValueError('Pair projection residual needs an ordinary mandatory source read')
    part = use.get('query_part') or use.get('shared_query_part') or (query_parts or {}).get(
        use.get('query_part_ref', use.get('source')))
    if not part or part.get('unsupported_reason'):
        raise ValueError('Pair projection residual needs its original typed QueryPart')
    fixed_part = dict(part, relationships=[dict(rel, recursive=False) for rel in part['relationships']])
    inverse, located = _mapped_edges(read, transform, fixed_part)
    for edge in transform['source_edges']:
        rel = part['relationships'][located[edge['binding']]]
        upper_matches = (rel.get('upper_bound', 1) in (2**32 - 1, 2**64 - 1)
                         if edge['unbounded'] else rel.get('upper_bound', 1) == edge['upper_bound'])
        if (bool(rel.get('recursive')) != edge['recursive'] or
                rel.get('lower_bound', 1) != edge['lower_bound'] or
                not upper_matches or edge['recursive'] and rel.get('path_semantics') != 'WALK'):
            raise ValueError('Pair projection Usage changes recursive bounds or path semantics')
    materialized = located[transform['materialized_relationship']]
    online = {located[binding] for binding in transform['online_relationships']}
    if set(read.get('covered_relationships', [])) != online | {materialized}:
        raise ValueError('Pair projection Usage does not cover exactly its original source')
    clauses = [clause for clause in part.get('clauses', [])
               if set(clause['relationships']) & (online | {materialized})]
    if (len(clauses) != 1 or clauses[0].get('optional') or
            not (online | {materialized}) <= set(clauses[0]['relationships'])):
        raise ValueError('Pair projection residual must stay within one mandatory MATCH')
    types = set(part['relationships'][materialized]['types'])
    if any(types & set(part['relationships'][i]['types'])
           for i in clauses[0]['relationships'] if i != materialized):
        raise ValueError('Pair projection residual cannot erase edge identity overlap')
    removed = inverse[transform['materialized_relationship']]

    def mentions_removed(value):
        if isinstance(value, dict):
            return value.get('binding') == removed or any(mentions_removed(v) for v in value.values())
        return isinstance(value, list) and any(mentions_removed(v) for v in value)

    for owner, fields in ((use, ('outputs', 'group_by', 'post_expressions', 'remaining_filters')),
                         (part, ('outputs', 'group_by', 'aggregates', 'predicates')),
                         (clauses[0], ('predicates',))):
        if any(mentions_removed(owner.get(field, [])) for field in fields):
            raise ValueError('Pair projection materialized relationship identity escapes the source')
    if transform['requires_duplicate_insensitive_use']:
        aggregates = part.get('aggregates', [])
        if aggregates:
            insensitive = all(agg.get('kind') == 5 and agg.get('name') == 'COUNT' and
                len(agg.get('children', [])) == 1 and signature(agg.get('cypher', '')) ==
                signature('COUNT(DISTINCT ' + agg['children'][0].get('cypher', '') + ')')
                for agg in aggregates)
        else:
            insensitive = bool(part.get('distinct') and use.get('distinct'))
        if not insensitive:
            raise ValueError('Recursive pair projection needs DISTINCT or COUNT DISTINCT consumption')
    read['logical_columns'] = copy.deepcopy(read.get('columns', {}))
    read['logical_carriers'] = list(read.get('carriers', []))
    read['logical_covered_relationships'] = list(read['covered_relationships'])
    read.update(columns={}, carriers=[], covered_relationships=[materialized],
                physical_keys=list(transform['physical_keys']), no_match_projections={},
                physical_realization=transform['kind'])
    use['remaining_relationships'] = sorted(set(use.get('remaining_relationships', [])) | online)
    use['remaining_pattern'] = [_relationship_text(part, i) for i in use['remaining_relationships']]
    use['native_pair_projection_residual'] = copy.deepcopy(transform)


def _partial_endpoint_realization(original, primary_keys):
    """Keep a second endpoint association online instead of storing one value."""
    if __package__:
        from .rewrite_index_query import ident, query_stages, signature
        from .index_native_distinct_identity import _simple_edges
    else:
        from rewrite_index_query import ident, query_stages, signature
        from index_native_distinct_identity import _simple_edges
    columns = original['columns']
    nodes = {n['binding']: n for n in original['nodes']}
    if len(columns) != 2 or len(nodes) != 3 or original.get('predicates'):
        return None
    anchor = original['keys'][0]
    destinations = []
    for column in columns:
        expression = column.get('expression', {})
        target = expression.get('binding')
        labels = nodes.get(target, {}).get('labels', [])
        if (column.get('kind') != 5 or expression.get('kind') != 2 or
                expression.get('nullable') is not False or expression.get('children') or
                len(labels) != 1 or target == anchor or target in destinations):
            return None
        if primary_keys is not None and primary_keys.get(labels[0]) != expression.get('name'):
            raise ValueError('Partial endpoint lowering requires typed destination primary keys')
        destinations.append(target)
    source = original['source_query'].strip().rstrip(';')
    try:
        stages = query_stages(source)
        if (len(stages) != 1 or stages[0]['keyword'] != 'RETURN' or
                source[stages[0]['tail']:].strip() or len(stages[0]['items']) != 3):
            return None
        stage = stages[0]
        if signature(stage['items'][0]['expression']) != signature(ident(anchor)):
            return None
        for item, column in zip(stage['items'][1:], columns):
            expression = column['expression']
            if signature(item['expression']) != signature(
                    ident(expression['binding']) + '.' + ident(expression['name'])):
                return None
        edges = _simple_edges(source[:stage['projection']], nodes)
    except (KeyError, ValueError, TypeError):
        return None
    if len(edges) != 2 or set(edges[0]['types']) & set(edges[1]['types']):
        return None
    materialized = next((edge for edge in edges
                         if anchor in (edge['source'], edge['destination'])), None)
    if materialized is None:
        return None
    if materialized['source'] == materialized['destination']:
        return None
    online = next(edge for edge in edges if edge is not materialized)
    retained = next(node for node in (materialized['source'], materialized['destination'])
                    if node != anchor)
    if len({materialized['source'], materialized['destination']} &
           {online['source'], online['destination']}) != 1:
        return None
    keys = [anchor, retained]
    physical_source = ('MATCH ' + materialized['text'] + '\nRETURN ' +
                       ', '.join(ident(key) + ' AS key_' + str(i) for i, key in enumerate(keys)))
    transform = dict(kind='fixed_endpoint_partial_bag_v1', physical_keys=keys,
        logical_source_query=original['source_query'], physical_source_query=physical_source,
        logical_keys=list(original['keys']), logical_columns=copy.deepcopy(columns),
        logical_storage=copy.deepcopy(original['storage']),
        logical_nodes=copy.deepcopy(original['nodes']), source_edges=copy.deepcopy(edges),
        materialized_relationship=materialized['binding'], online_relationship=online['binding'],
        source_cardinality='requires_physical_source_estimate',
        does_not_assume_single_destination=True)
    candidate = copy.deepcopy(original)
    candidate.update(kind=0, keys=keys, columns=[], source_query=physical_source,
                     nodes=[copy.deepcopy(nodes[key]) for key in keys])
    candidate['storage'].update(kind='derived_edge', unique_key=False,
        source_labels=list(nodes[anchor]['labels']), destination_labels=list(nodes[retained]['labels']),
        relationship_type='', resolves_destination_id=False, scalar_types=[],
        structural_key=transform['kind'] + ':' + original['definition_key'])
    return candidate, transform


def _prove_recursive_set_use(use, read, transform, query_parts, query_texts):
    """Prove a local or downstream set barrier before discarding path counts.

    Deterministic joins, OPTIONAL, filters and projections preserve the support
    of a bag. They may precede the first DISTINCT/COUNT DISTINCT boundary, but
    no intervening count, sum, ordering/slice or volatile expression may observe
    the changed multiplicity. The original query text supplies boundaries that
    the compact QueryPart metadata does not serialize, such as LIMIT.
    """
    if __package__:
        from .index_native_distinct_identity import _mapped_edges
        from .rewrite_index_query import ident, query_stages, signature, tokens
    else:
        from index_native_distinct_identity import _mapped_edges
        from rewrite_index_query import ident, query_stages, signature, tokens
    part = use.get('query_part') or use.get('shared_query_part') or (query_parts or {}).get(
        use.get('query_part_ref', use.get('source')))
    if not part or part.get('unsupported_reason'):
        raise ValueError('Recursive endpoint set needs its original typed QueryPart')
    fixed = dict(part, relationships=[dict(edge, recursive=False) for edge in part['relationships']])
    inverse, located = _mapped_edges(read, transform, fixed)
    removed = {inverse[edge['binding']] for edge in transform['source_edges']}
    if set(read.get('covered_relationships', [])) != set(located.values()):
        raise ValueError('Recursive endpoint set must cover its exact source path')
    if read.get('optional'):
        # A whole optional relation has one null-extended row when its
        # endpoint set is empty. Keep its predicates attached to that same
        # OPTIONAL; a residual relationship would need a separate proof.
        clauses = [clause for clause in part.get('clauses', [])
                   if set(clause.get('relationships', [])) == set(located.values())]
        if len(clauses) != 1 or not clauses[0].get('optional'):
            raise ValueError('Recursive endpoint set must replace a complete OPTIONAL MATCH')
    for edge in transform['source_edges']:
        rel = part['relationships'][located[edge['binding']]]
        upper = rel.get('upper_bound', 1)
        if (not rel.get('recursive') or rel.get('lower_bound') != edge['lower_bound'] or
                (upper not in (2**32 - 1, 2**64 - 1) if edge['unbounded'] else upper != edge['upper_bound']) or
                rel.get('path_semantics', 'WALK') != 'WALK'):
            raise ValueError('Recursive endpoint set changes path bounds or semantics')
    stable = {'=', '<>', '!=', '<', '<=', '>', '>=', 'AND', 'OR', 'XOR', 'NOT',
              'IS_NULL', 'IS_NOT_NULL', '+', '-', '*', '/', '%', 'LABEL', 'CAST'}

    def count_distinct(expression):
        children = expression.get('children', [])
        return (expression.get('kind') == 5 and expression.get('name') == 'COUNT' and
                len(children) == 1 and signature(expression.get('cypher', '')) ==
                signature('COUNT(DISTINCT ' + children[0].get('cypher', '') + ')'))

    def safe(expression):
        if not isinstance(expression, dict) or expression.get('binding') in removed:
            return False
        kind = expression.get('kind')
        if kind == 5:
            if not count_distinct(expression):
                return False
        elif kind == 4:
            if expression.get('name', '').upper() not in stable:
                return False
        elif kind not in (0, 1, 2, 3):
            return False
        return all(safe(child) for child in expression.get('children', []))

    def validate(data, extras=()):
        if data.get('unsupported_reason'):
            raise ValueError('Recursive endpoint set crosses an unsupported QueryPart')
        expressions = [e for field in ('outputs', 'group_by', 'aggregates', 'predicates')
                       for e in data.get(field, [])]
        expressions += [e for clause in data.get('clauses', []) for e in clause.get('predicates', [])]
        expressions += list(extras)
        if not all(safe(expression) for expression in expressions):
            raise ValueError('Recursive endpoint set exposes a path, non-distinct aggregate or volatile expression')
        aggregates = data.get('aggregates', [])
        return (all(count_distinct(a) for a in aggregates) if aggregates else bool(data.get('distinct')))

    extras = [e for field in ('outputs', 'group_by', 'post_expressions', 'remaining_filters')
              for e in use.get(field, [])]
    extras.extend(read.get('match_predicates', []))
    if use.get('edge_identity_predicates'):
        raise ValueError('Recursive endpoint set cannot erase an edge identity comparison')
    local = dict(part)
    local.setdefault('distinct', use.get('distinct', False))
    local_barrier = validate(local, extras)
    if read.get('optional') and not local_barrier:
        raise ValueError('Recursive OPTIONAL endpoint set requires a local duplicate-insensitive projection')
    owner, branch, number = use['source'].rsplit('/', 2)
    start = int(number)
    text = (query_texts or {}).get(owner)
    if text is None:
        if local_barrier:
            return dict(kind='local_set_projection', first_part=start, barrier_part=start)
        raise ValueError('Recursive endpoint set needs original query text to prove a downstream set boundary')
    ts = tokens(text)
    if branch != '0' or any(t['normalized'] == ('keyword', 'UNION') for t in ts):
        raise ValueError('Recursive endpoint downstream proof does not cross UNION branches')
    stages = query_stages(text)
    if start >= len(stages):
        raise ValueError('Recursive endpoint QueryPart and original query stages differ')
    for index in range(start, len(stages)):
        data = local if index == start else (query_parts or {}).get(owner + '/0/' + str(index))
        if data is None:
            raise ValueError('Recursive endpoint downstream proof lacks a complete typed QueryPart')
        stage = stages[index]
        if (bool(stage['distinct']) != bool(data.get('distinct', False)) or
                len(stage['items']) != len(data.get('outputs', use.get('outputs', [])))):
            raise ValueError('Recursive endpoint original projection differs from typed metadata')
        barrier = validate(data, extras if index == start else ())
        end = stages[index + 1]['begin'] if index + 1 < len(stages) else len(text)
        span = tokens(text[stage['begin']:end])
        for position, token in enumerate(span):
            word = token['text'].upper()
            if token['depth'] == 0 and word in ('UNWIND', 'CALL', 'UNION', 'CREATE', 'MERGE', 'SET', 'DELETE'):
                raise ValueError('Recursive endpoint set crosses a non-relational query operation')
            if not barrier and token['depth'] == 0 and word in ('ORDER', 'SKIP', 'LIMIT'):
                raise ValueError('Recursive endpoint multiplicity is observed before its set boundary')
            if token['normalized'][0] == 'function':
                function = token['normalized'][1]
                if function == 'COUNT':
                    if (not barrier or position + 2 >= len(span) or
                            span[position + 2]['normalized'] != ('keyword', 'DISTINCT')):
                        raise ValueError('Recursive endpoint set cannot cross a non-distinct count')
                elif function not in ('LABEL', 'CAST'):
                    raise ValueError('Recursive endpoint original text contains an unproved function')
        if barrier:
            return dict(kind='local_set_projection' if index == start else 'deterministic_downstream_set_projection',
                        first_part=start, barrier_part=index)
    raise ValueError('Recursive endpoint set has no duplicate-insensitive consumer')


def rewrite_endpoint_pair_use(original, original_id, transform, query_parts=None, query_texts=None):
    """Retain the destination graph key instead of a nonexistent scalar column."""
    use = copy.deepcopy(original)
    for readno, candidate_id in enumerate(use.get('candidate_ids', [])):
        if candidate_id != original_id:
            continue
        read = use['reads'][readno]
        if any(readno in recipe.get('reads', []) for recipe in use.get('recoveries', [])):
            raise ValueError('Endpoint-pair lowering cannot reinterpret scalar aggregate recovery')
        inverse = {canonical: binding for binding, canonical in read.get('bindings', {}).items()}
        if any(key not in inverse for key in transform['physical_keys']):
            raise ValueError('Endpoint-pair Usage lacks a typed original endpoint binding')
        if any(index not in range(len(transform['logical_columns']))
               for index in read.get('columns', {}).values()):
            raise ValueError('Endpoint-pair Usage refers to an unknown destination column')
        if transform['kind'] in ('fixed_pair_projection_residual_v1', 'recursive_pair_projection_residual_v1'):
            _rewrite_pair_projection_read(use, read, transform, query_parts)
            continue
        if transform['kind'] == 'recursive_endpoint_pair_set_v1':
            read['native_recursive_set_consumer'] = _prove_recursive_set_use(
                use, read, transform, query_parts, query_texts)
        read['logical_columns'] = copy.deepcopy(read.get('columns', {}))
        read['columns'] = {}
        read['logical_carriers'] = list(read.get('carriers', []))
        read['carriers'] = []
        read['physical_keys'] = list(transform['physical_keys'])
        read['no_match_projections'] = {}
        read['physical_realization'] = transform['kind']
        if transform['kind'] == 'fixed_endpoint_partial_bag_v1':
            if read.get('optional') or use.get('edge_identity_predicates'):
                raise ValueError('Partial endpoint Usage needs a mandatory boundary without edge identity predicates')
            if __package__:
                from .index_native_distinct_identity import _mapped_edges
            else:
                from index_native_distinct_identity import _mapped_edges
            part = use.get('query_part') or use.get('shared_query_part') or (query_parts or {}).get(
                use.get('query_part_ref', use.get('source')))
            if not isinstance(part, dict):
                raise ValueError('Partial endpoint Usage needs its bound QueryPart')
            _, located = _mapped_edges(read, transform, part)
            materialized = located[transform['materialized_relationship']]
            online = located[transform['online_relationship']]
            if set(read.get('covered_relationships', [])) != {materialized, online}:
                raise ValueError('Partial endpoint Usage does not cover precisely its source edges')
            read['logical_covered_relationships'] = list(read['covered_relationships'])
            read['covered_relationships'] = [materialized]
            use['remaining_relationships'] = sorted(set(use.get('remaining_relationships', [])) | {online})
            use['native_partial_endpoint_realization'] = copy.deepcopy(transform)
    return use
