"""Preserve counted node identities across a recursive materialization cut.

A scalar COUNT DISTINCT over a hidden node cannot in general be summed across
keys. This alternative stores a set of (one original key, counted node) pairs,
and leaves the other side of the original path online. Every original use must
independently prove DISTINCT consumption and the same MATCH/OPTIONAL boundary.
The physical source has a different cardinality and requires fresh estimates.
"""
import copy
import hashlib
import json

if __package__:
    from .index_native_distinct_identity import _mapped_edges, _relationship_text
    from .index_native_endpoint_pairs import _projection_source_edges
    from .rewrite_index_query import ident, query_stages, signature
else:
    from index_native_distinct_identity import _mapped_edges, _relationship_text
    from index_native_endpoint_pairs import _projection_source_edges
    from rewrite_index_query import ident, query_stages, signature


TRANSFORM = 'distinct_node_recursive_path_cut_v1'


def recursive_path_cut_realization(original):
    """Return an identity-preserving physical source, or the unchanged copy."""
    candidate = copy.deepcopy(original)
    columns, keys = original.get('columns', []), original.get('keys', [])
    if (original.get('kind') != 1 or len(keys) != 2 or len(set(keys)) != 2 or
            len(columns) != 1 or columns[0].get('kind') != 8 or
            original.get('predicates') or original.get('storage', {}).get('kind') != 'derived_edge'):
        return candidate, None
    operand = columns[0].get('expression', {})
    counted = operand.get('binding')
    if (operand.get('kind') != 1 or operand.get('children') or
            not operand.get('type', '').startswith('NODE(')):
        return candidate, None
    try:
        nodes = {node['binding']: node for node in original['nodes']}
        if counted not in nodes or len(nodes) != len(original['nodes']):
            return candidate, None
        source = original['source_query'].strip().rstrip(';')
        stages = query_stages(source)
        if (len(stages) != 1 or stages[0]['keyword'] != 'RETURN' or stages[0]['distinct'] or
                source[stages[0]['tail']:].strip() or len(stages[0]['items']) != 3):
            return candidate, None
        stage = stages[0]
        expected = [ident(key) for key in keys] + ['COUNT(DISTINCT ' + ident(counted) + ')']
        if any(signature(item['expression']) != signature(text)
               for item, text in zip(stage['items'], expected)):
            return candidate, None
        edges = _projection_source_edges(source[:stage['projection']], nodes)
        if len(edges) != len(nodes) - 1 or sum(edge['recursive'] for edge in edges) != 1:
            return candidate, None
        adjacent = {key: [] for key in nodes}
        for index, edge in enumerate(edges):
            if edge['source'] == edge['destination']:
                return candidate, None
            adjacent[edge['source']].append((edge['destination'], index))
            adjacent[edge['destination']].append((edge['source'], index))
        if (set(node for node, neighbors in adjacent.items() if len(neighbors) == 1) != set(keys) or
                any(len(neighbors) not in (1, 2) for neighbors in adjacent.values())):
            return candidate, None

        def path(start):
            result, previous, current = [], None, start
            visited = set()
            while current != counted:
                if current in visited:
                    raise ValueError('Recursive identity source is not a simple path')
                visited.add(current)
                options = [(node, index) for node, index in adjacent[current] if node != previous]
                if len(options) != 1:
                    raise ValueError('Counted identity does not cut the source path')
                next_node, edge_index = options[0]
                result.append(edge_index)
                previous, current = current, next_node
            return result

        paths = [path(key) for key in keys]
        selected = [i for i, indices in enumerate(paths) if any(edges[j]['recursive'] for j in indices)]
        if len(selected) != 1:
            return candidate, None
        root_position = selected[0]
        materialized = set(paths[root_position])
        online = set(paths[1 - root_position])
        if materialized & online or materialized | online != set(range(len(edges))):
            return candidate, None
        # When the counted entity already is one of the original keys, each
        # saved count is one. Keep precisely the full typed endpoint set and
        # evaluate the original COUNT DISTINCT against that retained entity.
        if not materialized or (not online and counted not in keys):
            return candidate, None
        # A small, auditable family: one recursive segment, optionally preceded
        # by one fixed segment; the online side has one or two fixed segments.
        if len(materialized) > 2 or len(online) > 2:
            return candidate, None
        materialized_types = set().union(*(set(edges[i]['types']) for i in materialized))
        if any(materialized_types & set(edges[i]['types']) for i in online):
            return candidate, None
        physical_keys = list(keys)
        physical_keys[1 - root_position] = counted
        materialized_nodes = set().union(*({edges[i]['source'], edges[i]['destination']}
                                          for i in materialized))
        physical_source = ('MATCH ' + ', '.join(edge['text'] for i, edge in enumerate(edges)
                                               if i in materialized) + '\nRETURN DISTINCT ' +
                           ', '.join(ident(key) + ' AS key_' + str(i)
                                     for i, key in enumerate(physical_keys)))
        proof = dict(kind=TRANSFORM, logical_source_query=original['source_query'],
            physical_source_query=physical_source, physical_keys=physical_keys,
            logical_nodes=copy.deepcopy(original['nodes']), source_edges=copy.deepcopy(edges),
            counted_binding=counted,
            counted_identity_was_original_key=counted in keys,
            materialized_relationships=[edges[i]['binding'] for i in sorted(materialized)],
            online_relationships=[edges[i]['binding'] for i in sorted(online)],
            hidden_nodes=sorted(materialized_nodes - set(physical_keys)),
            requires_duplicate_insensitive_use=True,
            source_cardinality='requires_physical_source_estimate',
            identity='typed_original_counted_node',
            optional_contract='same_optional_conjunction_with_online_residual')
        digest = hashlib.sha256(json.dumps(proof, sort_keys=True).encode()).hexdigest()
        candidate.update(kind=4, keys=physical_keys, columns=[], predicates=[],
            nodes=[copy.deepcopy(node) for node in original['nodes']
                   if node['binding'] in materialized_nodes],
            source_query=physical_source, native_recursive_path_cut=proof,
            physical_definition_key=TRANSFORM + ':' + digest)
        candidate['definition_key'] = original['definition_key'] + '|physical:' + candidate['physical_definition_key']
        candidate['storage'].update(kind='derived_edge', unique_key=True,
            source_labels=list(nodes[physical_keys[0]]['labels']),
            destination_labels=list(nodes[physical_keys[1]]['labels']),
            scalar_types=[], relationship_type='IDX_DISTINCT_NODE_PATH_SET',
            resolves_destination_id=False, preserves_group_presence=True, preserves_null=True,
            structural_key=candidate['physical_definition_key'])
        return candidate, proof
    except (KeyError, ValueError, TypeError):
        return copy.deepcopy(original), None


def _counted_aggregate(expression, counted):
    children = expression.get('children', [])
    return (expression.get('kind') == 5 and expression.get('name') == 'COUNT' and
            len(children) == 1 and children[0].get('kind') == 1 and
            children[0].get('binding') == counted and not children[0].get('children') and
            signature(expression.get('cypher', '')) ==
            signature('COUNT(DISTINCT ' + ident(counted) + ')'))


def _validate_read(read, proof, part):
    if not part or part.get('unsupported_reason'):
        raise ValueError('Recursive path cut needs the original typed QueryPart')
    fixed = dict(part, relationships=[dict(edge, recursive=False) for edge in part['relationships']])
    inverse, located = _mapped_edges(read, proof, fixed)
    for edge in proof['source_edges']:
        rel = part['relationships'][located[edge['binding']]]
        upper_matches = (rel.get('upper_bound') in (2**32 - 1, 2**64 - 1)
                         if edge['unbounded'] else rel.get('upper_bound', 1) == edge['upper_bound'])
        if (bool(rel.get('recursive')) != edge['recursive'] or
                rel.get('lower_bound', 1) != edge['lower_bound'] or not upper_matches or
                edge['recursive'] and rel.get('path_semantics') != 'WALK'):
            raise ValueError('Recursive path cut changes bounds or path semantics')
    materialized = {located[name] for name in proof['materialized_relationships']}
    online = {located[name] for name in proof['online_relationships']}
    original_coverage = materialized | online
    clauses = [clause for clause in part.get('clauses', [])
               if set(clause['relationships']) & materialized]
    if (len(clauses) != 1 or not original_coverage <= set(clauses[0]['relationships']) or
            bool(read.get('optional')) != bool(clauses[0].get('optional')) or
            read.get('clause') != clauses[0].get('position')):
        raise ValueError('Recursive path cut must remain in its original MATCH boundary')
    clause = clauses[0]
    hidden = {inverse[name] for name in proof['hidden_nodes'] + proof['materialized_relationships']}
    counted = inverse[proof['counted_binding']]
    if hidden & (set(part.get('input_bindings', [])) | set(clause.get('bound_before', []))):
        raise ValueError('Recursive path cut cannot hide an already bound identity')
    if read.get('optional') and (
            set(clause['relationships']) != original_coverage or clause.get('predicates') or
            counted in clause.get('bound_before', []) or counted not in clause.get('introduced', [])):
        raise ValueError('Optional recursive path cut needs one complete conjunction and a fresh counted node')
    aggregates = part.get('aggregates', [])
    if not aggregates or any(not _counted_aggregate(aggregate, counted) for aggregate in aggregates):
        raise ValueError('Recursive path cut needs COUNT DISTINCT of the retained node in every aggregate')
    materialized_types = set().union(*(set(part['relationships'][i]['types']) for i in materialized))
    nodes = part['nodes']
    for i, edge in enumerate(part['relationships']):
        if i in materialized:
            continue
        if any(nodes[edge[end]]['binding'] in hidden for end in ('source', 'destination')):
            raise ValueError('A surviving edge touches a hidden path node')
        if i in clause['relationships'] and materialized_types & set(edge['types']):
            raise ValueError('Path cut cannot erase an overlapping relationship identity domain')
    for other in part.get('clauses', []):
        if other is clause:
            continue
        if any(nodes[i]['binding'] in hidden for i in other.get('nodes', [])):
            raise ValueError('Another clause binds a hidden path node')
    stable_calls = {'=', '<>', '!=', '<', '<=', '>', '>=', 'AND', 'OR', 'XOR', 'NOT',
                    'IS_NULL', 'IS_NOT_NULL', '+', '-', '*', '/', '%', 'LABEL', 'CAST'}

    def safe(expression):
        if not isinstance(expression, dict):
            return False
        if expression.get('binding') in hidden:
            return False
        kind = expression.get('kind')
        if kind == 5:
            return _counted_aggregate(expression, counted)
        if kind == 4 and expression.get('name', '').upper() not in stable_calls:
            return False
        if kind not in (0, 1, 2, 3, 4):
            return False
        return all(safe(child) for child in expression.get('children', []))

    for field in ('outputs', 'group_by', 'aggregates', 'predicates'):
        if any(not safe(expression) for expression in part.get(field, [])):
            raise ValueError('Hidden or volatile expression crosses the recursive path cut')
    for other in part.get('clauses', []):
        if any(not safe(expression) for expression in other.get('predicates', [])):
            raise ValueError('A clause predicate depends on the hidden recursive path')
    return inverse, materialized, online, safe


def rewrite_recursive_path_cut_use(use, original_id, proof, query_parts):
    """Adapt one read while preserving all unrelated reads and output identities."""
    result = copy.deepcopy(use)
    ids = result.get('candidate_ids', [])
    if original_id not in ids:
        return result
    if (proof.get('kind') != TRANSFORM or result.get('scope', 'local') != 'local' or
            ids.count(original_id) != 1 or len(ids) != len(result.get('reads', [])) or
            result.get('edge_identity_predicates')):
        raise ValueError('Recursive path cut requires one local read with no edge-identity comparison')
    position = ids.index(original_id)
    read = result['reads'][position]
    part = result.get('query_part') or result.get('shared_query_part') or query_parts.get(
        result.get('query_part_ref', result.get('source')))
    inverse, materialized, online, safe = _validate_read(read, proof, part)
    if (set(read.get('covered_relationships', [])) != materialized | online or
            read.get('match_predicates') or read.get('no_match_projections') or
            set(read.get('columns', {}).values()) != {0}):
        raise ValueError('Recursive path cut requires the complete original scalar read')
    for i, other in enumerate(result['reads']):
        if i != position and (materialized | online) & set(other.get('covered_relationships', [])):
            raise ValueError('Another physical read overlaps the restored online path')
    for field in ('outputs', 'group_by', 'post_expressions', 'remaining_filters'):
        if any(not safe(expression) for expression in result.get(field, [])):
            raise ValueError('Use expressions expose a hidden or volatile path value')
    retained_recoveries, found = [], False
    for recovery in result.get('recoveries', []):
        if position not in recovery.get('reads', []):
            retained_recoveries.append(recovery)
            continue
        if (recovery.get('reads') != [position] or
                recovery.get('rule') not in ('R2partition', 'R2distinct') or
                not _counted_aggregate(recovery.get('aggregate', {}), inverse[proof['counted_binding']])):
            raise ValueError('A joint scalar recovery cannot be retained after the identity cut')
        found = True
    if not found:
        raise ValueError('Recursive path cut has no matching original scalar recovery')
    result['recoveries'] = retained_recoveries
    read['logical_columns'] = copy.deepcopy(read['columns'])
    read['logical_carriers'] = list(read.get('carriers', []))
    read['logical_covered_relationships'] = list(read['covered_relationships'])
    read.update(columns={}, carriers=[], covered_relationships=sorted(materialized),
                physical_keys=list(proof['physical_keys']),
                physical_key_bindings=[inverse[key] for key in proof['physical_keys']],
                no_match_projections={}, physical_realization=TRANSFORM)
    read['native_recursive_path_cut'] = dict(kind=TRANSFORM,
        materialized_relationships=sorted(materialized), online_relationships=sorted(online),
        counted_binding=inverse[proof['counted_binding']], optional=bool(read.get('optional')))
    result['remaining_relationships'] = sorted(set(result.get('remaining_relationships', [])) | online)
    result['remaining_pattern'] = [_relationship_text(part, i) for i in result['remaining_relationships']]
    result['native_recursive_path_cut'] = copy.deepcopy(proof)
    return result


def permits_partial_optional_recursive_path_cut_read(candidate, read, part):
    """Recheck the physical source and OPTIONAL contract at rendering time."""
    proof = candidate.get('native_recursive_path_cut', candidate.get('native_physical_realization', {}))
    try:
        if (proof.get('kind') != TRANSFORM or not read.get('optional') or
                candidate.get('source_query') != proof['physical_source_query'] or
                candidate.get('keys') != proof['physical_keys'] or candidate.get('columns') or
                candidate.get('storage', {}).get('kind') != 'derived_edge' or
                candidate.get('storage', {}).get('unique_key') is not True):
            return False
        inverse, materialized, online, _ = _validate_read(read, proof, part)
        return (not read.get('columns') and not read.get('match_predicates') and
                read.get('covered_relationships') == sorted(materialized) and
                read.get('native_recursive_path_cut') == dict(kind=TRANSFORM,
                    materialized_relationships=sorted(materialized), online_relationships=sorted(online),
                    counted_binding=inverse[proof['counted_binding']], optional=True))
    except (KeyError, ValueError, TypeError):
        return False
