"""Keep supported complete COUNT DISTINCT values under a partition proof.

The stored aggregate is unchanged, including its graph-object DISTINCT identity.
The declarations below only establish that one counted object cannot belong to
different key tuples. They do not assert one source witness per counted object,
convert COUNT DISTINCT to COUNT(*), or identify objects by scalar primary keys.
Without this proof the existing identity-preserving residual remains available.
"""
import copy
import hashlib
import json

if __package__:
    from .index_native_functional_projection import HINT, _declarations
    from .rewrite_index_query import query_stages, tokens
else:
    from index_native_functional_projection import HINT, _declarations
    from rewrite_index_query import query_stages, tokens


TRANSFORM = 'complete_distinct_count_partition_v1'
FAMILIES = {'distinct_relationship_leaf_residual_v1', 'distinct_node_recursive_path_cut_v1'}
UNBOUNDED = 2**64 - 1


def _recursive_declarations(constraints, edge, nodes):
    result = []
    declarations = constraints.get('recursive_paths', [])
    if not isinstance(declarations, list):
        return result
    expected = dict(source_labels=nodes[edge['source']]['labels'],
        destination_labels=nodes[edge['destination']]['labels'],
        relationship_types=edge['types'], path_semantics='WALK',
        lower_bound=edge['lower_bound'],
        upper_bound=UNBOUNDED if edge['unbounded'] else edge['upper_bound'])
    for declaration in declarations:
        if not isinstance(declaration, dict):
            continue
        if any(not isinstance(declaration.get(key), list) or not declaration[key] or
               any(not isinstance(value, str) or not value for value in declaration[key]) or
               len(set(declaration[key])) != len(declaration[key]) or
               set(declaration[key]) != set(expected[key])
               for key in ('source_labels', 'destination_labels', 'relationship_types')):
            continue
        if (declaration.get('path_semantics', 'WALK') != expected['path_semantics'] or
                any(type(declaration.get(key)) is not int or declaration[key] != expected[key]
                    for key in ('lower_bound', 'upper_bound')) or
                declaration.get('finite_matches') is not True or
                any(key in declaration and type(declaration[key]) is not bool
                    for key in ('unique_source', 'unique_destination'))):
            continue
        result.append(declaration)
    return sorted(result, key=lambda value: json.dumps(value, sort_keys=True))


def _partition_hint(source, keys, steps, edges):
    """Carry the fixed-edge declarations of a partition proof in the FILL source.

    The engine reads these at rewrite time to split COUNT(DISTINCT w) grouped by
    other keys into per-anchor counts. Recursive steps have no source-local
    declaration form, so such proofs keep the unannotated source.
    """
    if len(keys) != 1 or not steps or any(step['recursive'] for step in steps) or HINT in source:
        return None
    types = {edge['binding']: sorted(edge['types']) for edge in edges if not edge.get('recursive')}
    relationships = {}
    for step in steps:
        binding = step['relationship_binding']
        if binding not in types:
            return None
        row = relationships.setdefault(binding, dict(binding=binding, types=types[binding],
            at_most_one_outgoing=False, at_most_one_incoming=False))
        row[step['rule']] = True
    contract = dict(anchor=keys[0], relationships=[relationships[b] for b in sorted(relationships)])
    try:
        stages = query_stages(source)
        if len(stages) != 1 or stages[0]['keyword'] != 'RETURN' or tokens(source[stages[0]['tail']:]):
            return None
        cut = stages[0]['projection']
    except (KeyError, ValueError, TypeError, IndexError):
        return None
    encoded = json.dumps(contract, sort_keys=True, separators=(',', ':'), ensure_ascii=True)
    hint = '/*+ ' + HINT + ' ' + encoded.replace('/', '\\/') + ' */'
    return source[:cut] + hint + '\n' + source[cut:], contract


def prefer_full_distinct_count(original, residual, residual_proof, constraints=None):
    """Prefer full values only for supported residual families with typed FD.

The residual parsers already prove a closed mandatory MATCH, one graph-object
COUNT DISTINCT, a supported source shape, and exact typed binding metadata.
Singleton output carriers keep the native full-value interface bounded; the
counted object itself may range over several labels with overlapping PK values.
    """
    if (not isinstance(constraints, dict) or not constraints or not residual_proof or
            residual_proof.get('kind') not in FAMILIES):
        return residual, residual_proof
    nodes = {node['binding']: node for node in original['nodes']}
    keys = original['keys']
    if any(len(nodes[key]['labels']) != 1 for key in keys):
        return residual, residual_proof
    edges = residual_proof['source_edges']
    operand = original['columns'][0]['expression']
    counted = operand['binding']
    if operand['type'].startswith('NODE('):
        if counted not in nodes:
            return residual, residual_proof
        known = {counted}
        identity = dict(kind='typed_node_identity', binding=counted,
                        labels=copy.deepcopy(nodes[counted]['labels']))
    else:
        matches = [edge for edge in edges if edge['binding'] == counted and not edge.get('recursive')]
        if len(matches) != 1 or not operand['type'].startswith('REL('):
            return residual, residual_proof
        edge = matches[0]
        known = {edge['source'], edge['destination']}
        identity = dict(kind='typed_relationship_identity', binding=counted,
            types=copy.deepcopy(edge['types']), source=edge['source'], destination=edge['destination'])
    initial = sorted(known)
    fixed = _declarations(constraints)
    steps = []
    while True:
        before = set(known)
        for edge in edges:
            recursive = bool(edge.get('recursive'))
            if recursive:
                declarations = _recursive_declarations(constraints, edge, nodes)
            else:
                # A single declaration must cover the entire type union.
                # Separate functional declarations do not prove their union.
                declarations = sorted((declaration for declaration in fixed
                    if set(edge['types']).issubset(declaration['types'])),
                    key=lambda value: json.dumps(value, sort_keys=True))
            for start, end, field in (
                    ('source', 'destination', 'unique_destination' if recursive else 'at_most_one_outgoing'),
                    ('destination', 'source', 'unique_source' if recursive else 'at_most_one_incoming')):
                if edge[start] not in known or edge[end] in known:
                    continue
                declaration = next((row for row in declarations if row.get(field) is True), None)
                if declaration is not None:
                    known.add(edge[end])
                    steps.append(dict(relationship_binding=edge['binding'],
                        from_binding=edge[start], to_binding=edge[end], rule=field,
                        declaration=copy.deepcopy(declaration), recursive=recursive))
        if known == before:
            break
    if not set(keys) <= known:
        return residual, residual_proof
    proof = dict(kind=TRANSFORM, logical_source_query=original['source_query'],
        physical_source_query=original['source_query'], physical_keys=list(keys),
        counted_identity=identity, initially_known_node_bindings=initial,
        determined_node_bindings=sorted(known), functional_dependency_steps=steps,
        partition_proof='counted_typed_identity_determines_complete_key_tuple',
        source_edges=copy.deepcopy(edges), fallback_kind=residual_proof['kind'],
        source_cardinality='requires_physical_source_estimate',
        preserves_count_distinct_verbatim=True, preserves_parallel_source_witnesses=True,
        uses_scalar_primary_key_for_counted_identity=False,
        preserves_logical_recoveries=True, requires_declared_constraints=True,
        maintenance_strategy='source_query_recompute',
        maintenance_cost_scope='Reevaluate the persisted full COUNT DISTINCT source for affected keys.')
    source = original['source_query'].strip().rstrip(';')
    annotated = _partition_hint(source, keys, steps, edges)
    if annotated is not None:
        proof['physical_source_query'], proof['declared_relationship_contract'] = annotated
    candidate = copy.deepcopy(original)
    digest = hashlib.sha256(json.dumps(proof, sort_keys=True).encode()).hexdigest()
    candidate['definition_key'] += '|physical:' + TRANSFORM + ':' + digest
    candidate['source_query'] = proof['physical_source_query']
    return candidate, proof
