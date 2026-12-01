"""Keep counted relationship identities online when scalar partitions are unsafe.

This deliberately small physical alternative handles one COUNT DISTINCT of a
leaf relationship in a two-edge, three-node source. It materializes the other
edge as a bag of typed endpoint pairs. The counted relationship remains in the
original MATCH and COUNT DISTINCT therefore still sees its real identity,
including parallel edges. No catalog multiplicity or serialized id(rel) is
assumed. This is a different physical source and needs new cardinality/costs.
"""
import copy
import hashlib
import json

if __package__:
    from .rewrite_index_query import ident, query_stages, signature, tokens
else:
    from rewrite_index_query import ident, query_stages, signature, tokens


TRANSFORM = 'distinct_relationship_leaf_residual_v1'


def _simple_edges(text, nodes):
    """Parse only canonical comma-separated fixed, directed edge patterns."""
    ts = tokens(text)
    if not ts or ts[0]['normalized'] != ('keyword', 'MATCH'):
        raise ValueError('Distinct identity source needs one mandatory MATCH')
    pos, edges, mentioned = 1, [], set()

    def symbol(value):
        nonlocal pos
        if pos >= len(ts) or ts[pos]['text'] != value:
            raise ValueError('Unsupported distinct identity source pattern')
        pos += 1

    def name():
        nonlocal pos
        if pos >= len(ts) or ts[pos]['normalized'][0] != 'name':
            raise ValueError('Distinct identity pattern needs explicit bindings')
        result = ts[pos]['normalized'][1]
        pos += 1
        return result

    def node():
        nonlocal pos
        symbol('(')
        binding, labels = name(), []
        while pos < len(ts) and ts[pos]['text'] == ':':
            symbol(':')
            labels.append(name())
        symbol(')')
        if binding not in nodes or sorted(labels) != sorted(nodes[binding]['labels']):
            raise ValueError('Source node labels differ from typed candidate metadata')
        mentioned.add(binding)
        return binding

    while pos < len(ts):
        begin = ts[pos]['begin']
        source = node()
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
        symbol('>')
        destination = node()
        edges.append(dict(binding=binding, source=source, destination=destination,
                          types=types, text=text[begin:ts[pos - 1]['end']]))
        if pos < len(ts):
            symbol(',')
    if mentioned != set(nodes) or len({e['binding'] for e in edges}) != len(edges):
        raise ValueError('Source contains unused nodes or repeated edge bindings')
    return edges


def distinct_identity_realization(original):
    """Return a physical candidate and its proof, or an unchanged deep copy.

    Unsupported shapes retain their original candidate; they are never removed
    from the raw denominator. All applicability checks precede modification.
    """
    candidate = copy.deepcopy(original)
    columns = original.get('columns', [])
    keys = original.get('keys', [])
    if (original.get('kind') != 1 or len(keys) != 1 or len(columns) != 1 or
            columns[0].get('kind') != 8 or original.get('predicates') or
            original.get('storage', {}).get('kind') != 'vertex'):
        return candidate, None
    operand = columns[0].get('expression', {})
    if (operand.get('kind') != 1 or operand.get('children') or
            not operand.get('type', '').startswith('REL(')):
        return candidate, None
    nodes = {node['binding']: node for node in original.get('nodes', [])}
    source = original.get('source_query', '').strip().rstrip(';')
    try:
        stages = query_stages(source)
        if (len(nodes) != 3 or len(stages) != 1 or stages[0]['keyword'] != 'RETURN' or
                stages[0]['distinct'] or source[stages[0]['tail']:].strip() or
                len(stages[0]['items']) != 2):
            return candidate, None
        stage = stages[0]
        if (signature(stage['items'][0]['expression']) != signature(ident(keys[0])) or
                signature(stage['items'][1]['expression']) !=
                signature('COUNT(DISTINCT ' + ident(operand['binding']) + ')')):
            return candidate, None
        edges = _simple_edges(source[:stage['projection']], nodes)
    except (KeyError, ValueError, TypeError):
        return candidate, None
    if len(edges) != 2:
        return candidate, None
    online = next((edge for edge in edges if edge['binding'] == operand['binding']), None)
    if online is None:
        return candidate, None
    materialized = next(edge for edge in edges if edge is not online)
    # Removing the original materialized edge identity must not lose an
    # implicit edge-inequality requirement with the retained edge. Distinct
    # physical type domains make such an overlap impossible, including loops.
    if set(online['types']) & set(materialized['types']):
        return candidate, None
    online_ends = {online['source'], online['destination']}
    materialized_ends = {materialized['source'], materialized['destination']}
    junctions = online_ends & materialized_ends
    if (len(online_ends) != 2 or len(materialized_ends) != 2 or len(junctions) != 1 or
            keys[0] not in materialized_ends - junctions):
        return candidate, None
    junction = next(iter(junctions))
    physical_keys = [keys[0], junction]
    physical_source = ('MATCH ' + materialized['text'] + '\nRETURN ' +
                       ', '.join(ident(key) + ' AS key_' + str(i)
                                 for i, key in enumerate(physical_keys)))
    proof = dict(kind=TRANSFORM, logical_source_query=original['source_query'],
                 physical_source_query=physical_source,
                 logical_definition_key=original.get('logical_definition_key', original['definition_key']),
                 physical_keys=physical_keys, online_relationship=online['binding'],
                 materialized_relationship=materialized['binding'],
                 source_edges=copy.deepcopy(edges), logical_nodes=copy.deepcopy(original['nodes']),
                 cardinality_changed=True, preserves_source_rows=True,
                 identity='original_runtime_relationship_including_parallel_edges')
    digest = hashlib.sha256(json.dumps(proof, sort_keys=True).encode()).hexdigest()
    candidate.update(kind=4, keys=physical_keys, columns=[], predicates=[],
                     nodes=[copy.deepcopy(nodes[key]) for key in physical_keys],
                     source_query=physical_source, native_identity_transform=proof,
                     physical_definition_key=TRANSFORM + ':' + digest)
    candidate['definition_key'] = original['definition_key'] + '|physical:' + candidate['physical_definition_key']
    candidate['storage'].update(kind='derived_edge', unique_key=False,
        source_labels=list(nodes[physical_keys[0]]['labels']),
        destination_labels=list(nodes[physical_keys[1]]['labels']),
        relationship_type='IDX_DISTINCT_IDENTITY_RESIDUAL', scalar_types=[],
        resolves_destination_id=False, preserves_group_presence=True, preserves_null=True)
    candidate['storage']['structural_key'] = candidate['physical_definition_key']
    return candidate, proof


def _mapped_edges(read, proof, part):
    inverse = {}
    for original, canonical in read.get('bindings', {}).items():
        if canonical in inverse:
            raise ValueError('Ambiguous distinct identity source binding')
        inverse[canonical] = original
    source_nodes = {node['binding']: node for node in proof['logical_nodes']}
    nodes = part.get('nodes', [])
    node_positions = {node['binding']: i for i, node in enumerate(nodes)}
    relationships = part.get('relationships', [])
    located = {}
    for edge in proof['source_edges']:
        original = inverse.get(edge['binding'])
        positions = [i for i, rel in enumerate(relationships) if rel['binding'] == original]
        if len(positions) != 1:
            raise ValueError('Distinct identity relationship binding is missing')
        index = positions[0]
        rel = relationships[index]
        if (rel.get('recursive') or not rel.get('directed') or
                set(rel.get('types', [])) != set(edge['types'])):
            raise ValueError('Distinct identity source relationship domain differs')
        for endpoint in ('source', 'destination'):
            canonical = edge[endpoint]
            position = node_positions.get(inverse.get(canonical))
            if (position is None or rel[endpoint] != position or
                    set(nodes[position].get('labels', [])) !=
                    set(source_nodes[canonical]['labels'])):
                raise ValueError('Distinct identity source endpoint differs')
        located[edge['binding']] = index
    return inverse, located


def rewrite_distinct_identity_use(use, original_id, proof, query_parts):
    """Replace a scalar recovery by an exact residual-edge read in every use."""
    result = copy.deepcopy(use)
    if original_id not in result.get('candidate_ids', []):
        return result
    if (proof.get('kind') != TRANSFORM or result.get('scope', 'local') != 'local' or
            result.get('candidate_ids') != [original_id] or len(result.get('reads', [])) != 1 or
            len(result.get('recoveries', [])) != 1 or
            result['recoveries'][0].get('rule') != 'R2partition'):
        raise ValueError('Distinct identity physical alternative requires one local partition read')
    part = result.get('query_part') or result.get('shared_query_part') or query_parts.get(result.get('source'))
    if not part or part.get('unsupported_reason'):
        raise ValueError('Distinct identity physical alternative needs original typed QueryPart')
    read = result['reads'][0]
    inverse, located = _mapped_edges(read, proof, part)
    online = located[proof['online_relationship']]
    materialized = located[proof['materialized_relationship']]
    if (set(read.get('covered_relationships', [])) != {online, materialized} or
            read.get('match_predicates') or read.get('no_match_projections') or
            set(read.get('columns', {}).values()) != {0}):
        raise ValueError('Distinct identity physical alternative lacks an exact source read')
    clauses = [c for c in part.get('clauses', []) if materialized in c['relationships']]
    if (len(clauses) != 1 or set(clauses[0]['relationships']) != {online, materialized} or
            bool(read.get('optional')) != bool(clauses[0].get('optional')) or clauses[0].get('predicates')):
        raise ValueError('Distinct identity physical alternative must stay inside its original MATCH')
    counted = inverse[proof['online_relationship']]
    aggregates = part.get('aggregates', [])
    if not aggregates or any(signature(agg.get('cypher', '')) !=
            signature('COUNT(DISTINCT ' + ident(counted) + ')') for agg in aggregates):
        raise ValueError('Distinct identity alternative requires counts of the retained relationship')
    removed = inverse[proof['materialized_relationship']]

    def contains_removed(expression):
        return (expression.get('binding') == removed or
                any(contains_removed(child) for child in expression.get('children', [])))

    for field in ('outputs', 'group_by', 'post_expressions', 'remaining_filters'):
        if any(contains_removed(e) for e in result.get(field, [])):
            raise ValueError('Materialized relationship identity escapes the source region')
    if any(contains_removed(row.get('expression', {}))
           for row in result.get('edge_identity_predicates', [])):
        raise ValueError('Materialized relationship identity participates in an edge comparison')
    result['remaining_relationships'] = sorted(set(result.get('remaining_relationships', [])) | {online})
    result['remaining_pattern'] = [_relationship_text(part, i) for i in result['remaining_relationships']]
    result['recoveries'] = []
    read['enumerated_carriers'] = read.pop('carriers', [])
    read['physical_key_bindings'] = [inverse[key] for key in proof['physical_keys']]
    read.update(covered_relationships=[materialized], columns={}, no_match_projections={})
    read['native_identity_residual'] = dict(kind=TRANSFORM, online_relationship=online,
                                           materialized_relationship=materialized)
    result['native_identity_transform'] = copy.deepcopy(proof)
    return result


def _relationship_text(part, position):
    rel, nodes = part['relationships'][position], part['nodes']
    ends = ['(' + ident(nodes[rel[end]]['binding']) + ')' for end in ('source', 'destination')]
    labels = ':' + '|'.join(ident(label) for label in rel['types']) if rel['types'] else ''
    bounds = ''
    if rel.get('recursive'):
        upper = '' if rel['upper_bound'] >= 2**32 - 1 else str(rel['upper_bound'])
        bounds = '*' + str(rel['lower_bound']) + '..' + upper
    return ends[0] + '-[' + ident(rel['binding']) + labels + bounds + ']' + ('->' if rel['directed'] else '-') + ends[1]


def permits_partial_optional_identity_read(candidate, read, part):
    """Recheck the physical source and boundary before relaxing OPTIONAL coverage."""
    proof = candidate.get('native_identity_transform', {})
    marker = read.get('native_identity_residual', {})
    if proof.get('kind') != TRANSFORM or marker.get('kind') != TRANSFORM:
        return False
    try:
        if (candidate.get('source_query') != proof['physical_source_query'] or
                candidate.get('keys') != proof['physical_keys'] or candidate.get('columns') or
                candidate.get('storage', {}).get('kind') != 'derived_edge' or
                candidate.get('storage', {}).get('unique_key') is not False):
            return False
        _, located = _mapped_edges(read, proof, part)
        online = located[proof['online_relationship']]
        materialized = located[proof['materialized_relationship']]
        clauses = [c for c in part['clauses'] if materialized in c['relationships']]
        return (marker == dict(kind=TRANSFORM, online_relationship=online,
                               materialized_relationship=materialized) and
                read.get('covered_relationships') == [materialized] and
                not read.get('columns') and not read.get('match_predicates') and
                len(clauses) == 1 and clauses[0].get('optional') is True and
                set(clauses[0]['relationships']) == {online, materialized} and
                not clauses[0].get('predicates'))
    except (KeyError, ValueError, TypeError):
        return False
