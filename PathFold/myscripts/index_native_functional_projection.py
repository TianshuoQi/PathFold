"""Preserve scalar vertex projections under explicit source-row constraints.

An at-most-one declaration applies to the complete union of relationship types,
including parallel edges. It is stronger than a unique destination or property.
The proof is carried in the FILL source so catalog registration can independently
check its bindings, direction, type domains and uniqueness closure after binding.
"""
import copy
import hashlib
import json

if __package__:
    from .rewrite_index_query import ident, query_stages, signature, tokens
else:
    from rewrite_index_query import ident, query_stages, signature, tokens


TRANSFORM = 'declared_functional_projection_v1'
HINT = 'NEUG_ASSUME_FUNCTIONAL_V1'


def _fixed_edges(text, nodes):
    """Accept only fully typed, named, comma-separated directed fixed edges."""
    ts = tokens(text)
    if not ts or ts[0]['normalized'] != ('keyword', 'MATCH'):
        raise ValueError('Functional projection requires one mandatory MATCH')
    pos, edges, mentioned = 1, [], set()

    def symbol(value):
        nonlocal pos
        if pos >= len(ts) or ts[pos]['text'] != value:
            raise ValueError('Unsupported functional projection source pattern')
        pos += 1

    def name():
        nonlocal pos
        if pos >= len(ts) or ts[pos]['normalized'][0] != 'name':
            raise ValueError('Functional projection requires explicit bindings')
        result = ts[pos]['normalized'][1]
        pos += 1
        return result

    def node():
        symbol('(')
        binding = name()
        symbol(':')
        label = name()
        symbol(')')
        if binding not in nodes or nodes[binding]['labels'] != [label]:
            raise ValueError('Functional source node differs from candidate metadata')
        mentioned.add(binding)
        return binding

    while pos < len(ts):
        left = node()
        incoming = pos < len(ts) and ts[pos]['text'] == '<'
        if incoming:
            symbol('<')
        symbol('-')
        symbol('[')
        binding = name()
        symbol(':')
        types = [name()]
        while pos < len(ts) and ts[pos]['text'] == '|':
            symbol('|')
            types.append(name())
        symbol(']')
        symbol('-')
        if not incoming:
            symbol('>')
        right = node()
        if len(set(types)) != len(types):
            raise ValueError('Functional source relationship repeats a type')
        edges.append(dict(binding=binding, source=right if incoming else left,
                          destination=left if incoming else right, types=sorted(types)))
        if pos < len(ts):
            symbol(',')
            if pos == len(ts):
                raise ValueError('Functional source has a trailing pattern separator')
    if (not edges or mentioned != set(nodes) or
            len({edge['binding'] for edge in edges}) != len(edges) or
            any(edge['binding'] in nodes for edge in edges)):
        raise ValueError('Functional source contains unused or repeated bindings')
    return edges


def _declarations(constraints):
    if not isinstance(constraints, dict):
        return []
    relationships = constraints.get('relationships', [])
    if not isinstance(relationships, list):
        return []
    result = []
    for declaration in relationships:
        if not isinstance(declaration, dict):
            continue
        types = declaration.get('types')
        if (not isinstance(types, list) or not types or
                any(not isinstance(value, str) or not value for value in types) or
                len(set(types)) != len(types) or
                any(field in declaration and type(declaration[field]) is not bool for field in
                    ('at_most_one_outgoing', 'at_most_one_incoming'))):
            continue
        result.append(declaration)
    return result


def functional_projection_realization(original, constraints=None):
    """Return a scalar carrier only when declarations prove at most one row/key.

Unsupported sources retain the previous native lowering. No enumerator proof
label, destination uniqueness, or distinct-value assumption supplies this proof.
    """
    candidate = copy.deepcopy(original)
    declarations = _declarations(constraints)
    keys, columns = original.get('keys', []), original.get('columns', [])
    identity = original.get('kind') == 4
    if (not declarations or original.get('kind') not in (0, 4) or len(keys) != 1 or not columns or
            original.get('storage', {}).get('kind') != 'vertex' or original.get('predicates')):
        return candidate, None
    try:
        nodes = {node['binding']: node for node in original['nodes']}
        if (len(nodes) != len(original['nodes']) or keys[0] not in nodes or
                any(len(node.get('labels', [])) != 1 for node in nodes.values())):
            return candidate, None
        for column in columns:
            expression = column.get('expression', {})
            if (column.get('kind') != (5 if identity else 0) or expression.get('kind') != 2 or
                    (identity and (expression.get('nullable') is not False or
                                   expression.get('binding') == keys[0])) or
                    expression.get('children') or expression.get('binding') not in nodes or
                    not isinstance(expression.get('name'), str) or not expression['name'] or
                    expression.get('type') != column.get('type')):
                return candidate, None
        source = original['source_query'].strip().rstrip(';')
        # Do not accept an existing declaration as evidence or emit two hints.
        if HINT in source:
            return candidate, None
        stages = query_stages(source)
        if (len(stages) != 1 or stages[0]['keyword'] != 'RETURN' or (stages[0]['distinct'] and not identity) or
                tokens(source[stages[0]['tail']:]) or
                len(stages[0]['items']) != 1 + len(columns)):
            return candidate, None
        stage = stages[0]
        expected = [ident(keys[0])] + [ident(column['expression']['binding']) + '.' +
                                       ident(column['expression']['name']) for column in columns]
        if any(signature(item['expression']) != signature(expression)
               for item, expression in zip(stage['items'], expected)):
            return candidate, None
        edges = _fixed_edges(source[:stage['projection']], nodes)
    except (KeyError, ValueError, TypeError):
        return candidate, None

    assumptions = []
    for edge in edges:
        # One declaration must cover the whole union. Independently functional
        # A and B can each supply a row and do not prove A|B is functional.
        applicable = [declaration for declaration in declarations
                      if set(edge['types']).issubset(declaration['types'])]
        assumption = dict(binding=edge['binding'], types=edge['types'],
            at_most_one_outgoing=any(d.get('at_most_one_outgoing') is True for d in applicable),
            at_most_one_incoming=any(d.get('at_most_one_incoming') is True for d in applicable))
        if not (assumption['at_most_one_outgoing'] or assumption['at_most_one_incoming']):
            return candidate, None
        assumptions.append(assumption)
    known, covered = {keys[0]}, set()
    while True:
        previous = len(covered)
        for edge, assumption in zip(edges, assumptions):
            if ((edge['source'] in known and assumption['at_most_one_outgoing']) or
                    (edge['destination'] in known and assumption['at_most_one_incoming'])):
                known.update((edge['source'], edge['destination']))
                covered.add(edge['binding'])
        if len(covered) == previous:
            break
    if known != set(nodes) or len(covered) != len(edges):
        return candidate, None

    contract = dict(anchor=keys[0], relationships=assumptions)
    encoded = json.dumps(contract, sort_keys=True, separators=(',', ':'), ensure_ascii=True)
    # JSON permits escaped slashes. Escaping prevents an identifier containing
    # */ from terminating the Cypher comment before the complete declaration.
    hint = '/*+ ' + HINT + ' ' + encoded.replace('/', '\\/') + ' */'
    projection = source[stage['projection']:]
    if stage['distinct']:
        # The closure above establishes at most one complete source row per
        # anchor. DISTINCT on the typed destination IDs is therefore redundant.
        distinct = tokens(projection)[1]
        projection = projection[:distinct['begin']] + projection[distinct['end']:]
    physical_source = source[:stage['projection']] + hint + '\n' + projection
    proof = dict(kind=TRANSFORM, logical_source_query=original['source_query'],
        physical_source_query=physical_source, physical_keys=list(keys),
        declared_functional_contract=contract, source_edges=copy.deepcopy(edges),
        source_cardinality='same_source_rows_under_declared_functionality',
        preserves_source_rows=True, requires_declared_constraints=True,
        preserves_missing_and_null_with_presence=True)
    digest = hashlib.sha256(encoded.encode()).hexdigest()
    candidate['definition_key'] += '|physical:' + TRANSFORM + ':' + digest
    candidate['source_query'] = physical_source
    candidate['storage'].update(unique_key=True, preserves_group_presence=True,
                                preserves_null=True, presence_encoding='boolean')
    return candidate, proof
