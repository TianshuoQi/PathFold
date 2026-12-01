"""Replace one unsafe scalar prefix by a proved first-MATCH identity bag.

The complete original QueryPart remains online. Only one fixed relationship
is materialized, with one physical edge per source edge, so no uniqueness of
deferred filter properties or serialized relationship identity is assumed.
"""
import copy
import hashlib
import json

if __package__:
    from .rewrite_index_query import ident, query_stages, signature, tokens
    from .index_native_distinct_identity import _relationship_text
else:
    from rewrite_index_query import ident, query_stages, signature, tokens
    from index_native_distinct_identity import _relationship_text


TRANSFORM = 'prefix_first_match_identity_bag_v1'


def _first_chain(text):
    """Parse exactly two anonymous fixed directed edges, retaining node types."""
    ts, position, nodes, edges = tokens(text), 0, [], []

    def take(value):
        nonlocal position
        if position >= len(ts) or ts[position]['text'].upper() != value:
            raise ValueError('Prefix identity source has an unsupported first MATCH')
        position += 1

    def name():
        nonlocal position
        if position >= len(ts) or ts[position]['normalized'][0] != 'name':
            raise ValueError('Prefix identity source needs explicit typed node names')
        value = ts[position]['normalized'][1]
        position += 1
        return value

    def node():
        take('(')
        binding, labels = name(), []
        while position < len(ts) and ts[position]['text'] == ':':
            take(':')
            labels.append(name())
        take(')')
        if not labels or binding in {n['binding'] for n in nodes}:
            raise ValueError('Prefix identity chain needs three distinct typed nodes')
        nodes.append(dict(binding=binding, labels=labels))
        return binding

    take('MATCH')
    left = node()
    for number in range(2):
        incoming = position < len(ts) and ts[position]['text'] == '<'
        if incoming:
            take('<')
        take('-')
        take('[')
        take(':')
        types = [name()]
        while position < len(ts) and ts[position]['text'] == '|':
            take('|')
            types.append(name())
        take(']')
        take('-')
        if not incoming:
            take('>')
        right = node()
        edges.append(dict(binding='__prefix_edge_' + str(number), types=types,
                          source=right if incoming else left,
                          destination=left if incoming else right))
        left = right
    if position != len(ts):
        raise ValueError('Prefix identity first MATCH cannot contain extra clauses or predicates')
    return nodes, edges


def prefix_identity_realization(original):
    candidate = copy.deepcopy(original)
    if (original.get('kind') != 5 or len(original.get('keys', [])) != 2 or
            len(original.get('columns', [])) != 1 or original.get('predicates') or
            original.get('storage', {}).get('kind') != 'derived_edge'):
        return candidate, None
    try:
        source = original['source_query'].strip().rstrip(';')
        stages = query_stages(source)
        if (len(stages) != 2 or [s['keyword'] for s in stages] != ['WITH', 'RETURN'] or
                any(s['distinct'] for s in stages) or source[stages[-1]['tail']:].strip() or
                len(stages[0]['items']) != 4 or len(stages[1]['items']) != 3):
            return candidate, None
        head = tokens(source[:stages[0]['projection']])
        optional = [t for t in head if t['normalized'] == ('keyword', 'OPTIONAL')]
        if len(optional) != 2 or sum(t['normalized'] == ('keyword', 'MATCH') for t in head) != 3:
            return candidate, None
        nodes, edges = _first_chain(source[:optional[0]['begin']])
        first, middle, last = [node['binding'] for node in nodes]
        items = stages[0]['items']
        aggregate = tokens(items[1]['expression'])
        if (len(aggregate) != 5 or aggregate[0]['normalized'] != ('function', 'COUNT') or
                aggregate[1]['text'] != '(' or aggregate[2]['normalized'] != ('keyword', 'DISTINCT') or
                aggregate[3]['normalized'][0] != 'name' or aggregate[4]['text'] != ')' or
                signature(items[0]['expression']) != signature(ident(last) + '.id') or
                signature(items[2]['expression']) != signature(ident(first)) or
                signature(items[3]['expression']) != signature(ident(last)) or
                any(not item.get('alias') for item in items)):
            return candidate, None
        returns = stages[1]['items']
        if (any(signature(item['expression']) != signature(ident(items[index]['alias']))
                for item, index in zip(returns, (2, 3, 1))) or
                [item['alias'] for item in returns] != [*original['keys'], 'value_0']):
            return candidate, None
        keys = [first, middle]
        source_nodes = {node['binding']: node for node in nodes}
        edge = edges[0]
        pattern = lambda binding: '(' + ident(binding) + ''.join(':' + ident(label)
                                      for label in source_nodes[binding]['labels']) + ')'
        physical_source = ('MATCH ' + pattern(edge['source']) + '-[' + ident(edge['binding']) + ':' +
            '|'.join(ident(label) for label in edge['types']) + ']->' + pattern(edge['destination']) +
            '\nRETURN ' + ', '.join(ident(key) + ' AS key_' + str(i) for i, key in enumerate(keys)))
        proof = dict(kind=TRANSFORM, logical_source_query=source,
            physical_source_query=physical_source, physical_keys=keys, logical_nodes=nodes,
            source_edges=edges, original_key_bindings=[first, last],
            counted_relationship_alias=aggregate[3]['normalized'][1],
            source_cardinality='requires_physical_source_estimate',
            preserves_source_bag=True, original_query_part_retained=True,
            does_not_assume_unique_deferred_filter=True)
        digest = hashlib.sha256(json.dumps(proof, sort_keys=True).encode()).hexdigest()
        candidate.update(kind=4, keys=keys, columns=[], predicates=[],
            nodes=[copy.deepcopy(node) for node in nodes if node['binding'] in keys],
            source_query=physical_source, native_prefix_identity=proof,
            physical_definition_key=TRANSFORM + ':' + digest)
        candidate['definition_key'] += '|physical:' + candidate['physical_definition_key']
        candidate['storage'].update(kind='derived_edge', unique_key=False, covers_all_keys=True,
            source_labels=list(source_nodes[keys[0]]['labels']),
            destination_labels=list(source_nodes[keys[1]]['labels']), scalar_types=[],
            relationship_type='IDX_PREFIX_IDENTITY_BAG', resolves_destination_id=False,
            preserves_group_presence=True, preserves_null=True,
            structural_key=candidate['physical_definition_key'])
        return candidate, proof
    except (KeyError, ValueError, TypeError):
        return copy.deepcopy(original), None


def _same_type_domain(types, edge, source_nodes):
    expected = set(edge['types'])
    actual = set(types)
    if actual == expected:
        return True
    # Bound metadata expands a catalog relation group into physical table
    # names. Tables for other endpoint labels cannot match these typed nodes.
    expanded = {label + '_' + src + '_' + dst for label in expected
                for src in source_nodes[edge['source']]['labels']
                for dst in source_nodes[edge['destination']]['labels']}
    if any('_' in label for node in source_nodes.values() for label in node['labels']):
        return False
    domains = []
    for value in actual:
        matches = [(label, value[len(label) + 1:].split('_')) for label in expected
                   if value.startswith(label + '_')]
        if len(matches) != 1 or len(matches[0][1]) != 2:
            return False
        label, (src, dst) = matches[0]
        if (src in source_nodes[edge['source']]['labels'] and
                dst in source_nodes[edge['destination']]['labels']):
            domains.append(value)
    return set(domains) == expanded


def rewrite_prefix_identity_use(use, original_id, proof, query_parts):
    result = copy.deepcopy(use)
    if original_id not in result.get('candidate_ids', []):
        return result
    if (proof.get('kind') != TRANSFORM or result.get('scope') != 'prefix' or
            result.get('candidate_ids') != [original_id] or len(result.get('reads', [])) != 1 or
            result.get('replaced_through_part') != 0 or result.get('requires_computation_sources') or
            result.get('recoveries') or result.get('edge_identity_predicates') or
            result.get('singleton_empty_input') is not True):
        raise ValueError('Prefix identity alternative requires one self-contained first-part prefix')
    part = result.get('query_part') or query_parts.get(result.get('query_part_ref', result.get('source')))
    if (not part or part.get('unsupported_reason') or part.get('input_bindings') or
            len(part.get('clauses', [])) != 3 or len(part.get('relationships', [])) != 5 or
            [clause.get('optional') for clause in part['clauses']] != [False, True, True] or
            [len(clause['relationships']) for clause in part['clauses']] != [2, 1, 2]):
        raise ValueError('Prefix identity needs the entire mandatory/OPTIONAL/OPTIONAL QueryPart')
    if any(result.get(field, []) != part.get(field, []) for field in ('outputs', 'group_by')):
        raise ValueError('Prefix identity cannot discard original outputs or grouping')
    aliases = result.get('aliases', {})
    original_names = {}
    source_nodes = {node['binding']: node for node in proof['logical_nodes']}
    for position, node in enumerate(part['nodes']):
        spelling = aliases.get(node['binding'], node['binding'])
        if spelling in source_nodes:
            if spelling in original_names or set(node['labels']) != set(source_nodes[spelling]['labels']):
                raise ValueError('Prefix identity source node is ambiguous or has another label domain')
            original_names[spelling] = (node['binding'], position)
    if set(original_names) != set(source_nodes):
        raise ValueError('Prefix identity source node is absent from the original QueryPart')
    first_clause = part['clauses'][0]
    if first_clause.get('bound_before') or set(first_clause['nodes']) != {p for _, p in original_names.values()}:
        raise ValueError('Prefix identity first MATCH has external inputs or other nodes')
    located = []
    for edge in proof['source_edges']:
        matches = [i for i in first_clause['relationships']
            if part['relationships'][i]['source'] == original_names[edge['source']][1] and
               part['relationships'][i]['destination'] == original_names[edge['destination']][1] and
               part['relationships'][i].get('directed') is True and
               not part['relationships'][i].get('recursive') and
               part['relationships'][i].get('lower_bound', 1) == 1 and
               part['relationships'][i].get('upper_bound', 1) == 1 and
               _same_type_domain(part['relationships'][i]['types'], edge, source_nodes)]
        if len(matches) != 1:
            raise ValueError('Prefix identity first MATCH differs in edges, direction or type domain')
        located.extend(matches)
    if len(set(located)) != 2:
        raise ValueError('Prefix identity chain does not contain two different edges')
    removed = part['relationships'][located[0]]['binding']
    if set(part['relationships'][located[0]]['types']) & set(part['relationships'][located[1]]['types']):
        raise ValueError('Prefix identity cannot erase an overlapping edge identity domain')
    counted = [rel['binding'] for rel in part['relationships']
               if aliases.get(rel['binding'], rel['binding']) == proof['counted_relationship_alias']]
    if (len(counted) != 1 or not part.get('aggregates') or any(
            signature(agg['cypher']) != signature('COUNT(DISTINCT ' + ident(counted[0]) + ')')
            for agg in part['aggregates'])):
        raise ValueError('Prefix identity must keep the original counted relationship online')

    def references_removed(expression):
        return isinstance(expression, dict) and (expression.get('binding') == removed or any(
            references_removed(child) for child in expression.get('children', [])))

    for owner in (result, part, *part['clauses']):
        for field in ('outputs', 'group_by', 'aggregates', 'post_expressions', 'remaining_filters', 'predicates'):
            if any(references_removed(expression) for expression in owner.get(field, [])):
                raise ValueError('Materialized prefix edge identity escapes its first MATCH')
    read = result['reads'][0]
    old_keys = dict(zip(proof['original_key_bindings'], ('key_0', 'key_1')))
    if (read.get('optional') or read.get('covered_relationships') or read.get('match_predicates') or
            read.get('no_match_projections') or set(read.get('columns', {}).values()) != {0} or
            any(read.get('bindings', {}).get(original_names[name][0]) != key for name, key in old_keys.items())):
        raise ValueError('Prefix identity lacks the original prefix read contract')
    provenance = dict(kind=TRANSFORM, original_scope='prefix',
        original_read=copy.deepcopy(read), original_residual_query=result.get('residual_query'),
        original_replaced_through_part=result['replaced_through_part'],
        materialized_relationship=located[0], original_query_part_retained=True)
    result.update(scope='local', query_part=copy.deepcopy(part), recoveries=[],
        remaining_relationships=[i for i in range(len(part['relationships'])) if i != located[0]],
        remaining_filters=copy.deepcopy(part.get('predicates', [])),
        native_prefix_identity=provenance)
    result['remaining_pattern'] = [_relationship_text(part, i) for i in result['remaining_relationships']]
    for field in ('residual_query', 'replaced_through_part', 'requires_computation_sources'):
        result.pop(field, None)
    read['enumerated_carriers'] = read.pop('carriers', [])
    read.update(bindings={original_names[key][0]: key for key in proof['physical_keys']},
        covered_relationships=[located[0]], columns={}, null_bindings=[],
        physical_key_bindings=[original_names[key][0] for key in proof['physical_keys']],
        clause=first_clause.get('position', 0), optional=False)
    return result
