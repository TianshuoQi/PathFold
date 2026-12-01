"""Store body counts independently of a potentially parallel demand carrier.

The original demand relationship remains in every query. A newly grouped
derived relationship stores one body statistic per ordered pair of node keys;
the demand edge is never multiplied into that statistic during construction.
"""
import copy

if __package__:
    from .rewrite_index_query import ident, query_stages, signature, tokens
else:
    from rewrite_index_query import ident, query_stages, signature, tokens


TRANSFORM = 'complete_demand_body_count_v1'


def _body_edges(text, nodes):
    ts, position, edges, mentioned = tokens(text), 1, [], set()
    if not ts or ts[0]['normalized'] != ('keyword', 'MATCH'):
        raise ValueError('Demand count body needs one canonical mandatory MATCH')

    def symbol(value):
        nonlocal position
        if position >= len(ts) or ts[position]['text'] != value:
            raise ValueError('Unsupported demand count source pattern')
        position += 1

    def name():
        nonlocal position
        if position >= len(ts) or ts[position]['normalized'][0] != 'name':
            raise ValueError('Demand count source needs explicit typed bindings')
        result = ts[position]['normalized'][1]
        position += 1
        return result

    def node():
        symbol('(')
        binding, labels = name(), []
        while position < len(ts) and ts[position]['text'] == ':':
            symbol(':')
            labels.append(name())
        symbol(')')
        if binding not in nodes or sorted(labels) != sorted(nodes[binding].get('labels', [])):
            raise ValueError('Demand body labels differ from typed node metadata')
        mentioned.add(binding)
        return binding

    while position < len(ts):
        source = node()
        symbol('-')
        symbol('[')
        binding = name()
        symbol(':')
        types = [name()]
        while position < len(ts) and ts[position]['text'] == '|':
            symbol('|')
            types.append(name())
        symbol(']')
        symbol('-')
        directed = position < len(ts) and ts[position]['text'] == '>'
        if directed:
            symbol('>')
        destination = node()
        edges.append(dict(binding=binding, source=source, destination=destination,
                          types=types, directed=directed))
        if position < len(ts):
            symbol(',')
    if mentioned != set(nodes) or len({e['binding'] for e in edges}) != len(edges):
        raise ValueError('Demand body contains unused nodes or repeated relationships')
    return edges


def _domain_matches(text, keys, nodes, relationship):
    # The enumerator spells either both typed endpoints, or both untyped
    # endpoints already bound by its preceding body MATCH.
    for typed in (False, True):
        ends = ['(' + ident(key) + (''.join(':' + ident(label) for label in nodes[key]['labels'])
                                    if typed else '') + ')' for key in keys]
        expected = 'MATCH ' + ends[0] + '-[:' + ident(relationship) + ']->' + ends[1]
        if signature(text) == signature(expected):
            return True
    return False


def _statistic(column, nodes):
    if column.get('type') != 'INT64':
        return None
    if column.get('kind') == 1 and not column.get('expression'):
        return 'COUNT(*)'
    expression = column.get('expression', {})
    if column.get('kind') != 3 or expression.get('type') != 'INT64':
        return None
    # Only the existing exhaustive, nonnegative label-count family is added.
    for binding, node in nodes.items():
        for label in node['labels']:
            operand = ('CASE WHEN label(' + ident(binding) + ") = '" +
                       label.replace("'", "''") + "' THEN 1 ELSE 0 END")
            if signature(expression.get('cypher', '')) == signature(operand):
                return 'SUM(' + operand + ')'
    return None


def demand_count_realization(original):
    candidate = copy.deepcopy(original)
    keys, columns, storage = original.get('keys', []), original.get('columns', []), original.get('storage', {})
    if (original.get('kind') != 1 or len(keys) != 2 or len(set(keys)) != 2 or
            not columns or columns[0].get('kind') != 1 or storage.get('kind') != 'edge' or
            not storage.get('relationship_type') or original.get('predicates')):
        return candidate, None
    nodes = {node['binding']: node for node in original.get('nodes', [])}
    if any(key not in nodes or not nodes[key].get('labels') for key in keys):
        return candidate, None
    source = original.get('source_query', '').strip().rstrip(';')
    try:
        stages = query_stages(source)
        if (len(stages) not in (1, 2) or stages[-1]['keyword'] != 'RETURN' or
                stages[-1]['distinct'] or source[stages[-1]['tail']:].strip()):
            return candidate, None
        final = stages[-1]
        expressions = [ident(key) for key in keys] + [_statistic(column, nodes) for column in columns]
        if (None in expressions or len(final['items']) != len(expressions) or any(
                signature(item['expression']) != signature(expression)
                for item, expression in zip(final['items'], expressions))):
            return candidate, None
        if len(stages) == 2:
            first = stages[0]
            if (first['keyword'] != 'WITH' or first['distinct'] or len(first['items']) != 2 or any(
                    item['alias'] is not None or signature(item['expression']) != signature(ident(key))
                    for item, key in zip(first['items'], keys))):
                return candidate, None
            domain = source[:first['projection']]
            body = source[first['tail']:final['projection']].strip()
        else:
            prefix = source[:final['projection']]
            matches = [t['begin'] for t in tokens(prefix)
                       if t['depth'] == 0 and t['normalized'] == ('keyword', 'MATCH')]
            if len(matches) != 2 or matches[0] != 0:
                return candidate, None
            body, domain = prefix[:matches[1]].strip(), prefix[matches[1]:]
        if not _domain_matches(domain, keys, nodes, storage['relationship_type']):
            return candidate, None
        edges = _body_edges(body, nodes)
        if not edges or any(storage['relationship_type'] in edge['types'] for edge in edges):
            return candidate, None
    except (KeyError, TypeError, ValueError):
        return candidate, None
    physical_source = body + '\n' + source[final['projection']:]
    proof = dict(kind=TRANSFORM, physical_keys=list(keys), logical_keys=list(keys),
        logical_columns=copy.deepcopy(columns), logical_storage=copy.deepcopy(storage),
        logical_nodes=copy.deepcopy(original['nodes']), source_edges=edges,
        logical_source_query=original['source_query'], physical_source_query=physical_source,
        source_cardinality='requires_physical_source_estimate',
        removed_demand_relationship=storage['relationship_type'],
        query_demand_relationship='retained_with_original_identity_and_multiplicity',
        does_not_assume_unique_endpoints=True)
    candidate.update(source_query=physical_source)
    candidate['storage'].update(kind='derived_edge', unique_key=True, covers_all_keys=True,
        source_labels=list(nodes[keys[0]]['labels']), destination_labels=list(nodes[keys[1]]['labels']),
        relationship_type='', resolves_destination_id=False,
        structural_key=TRANSFORM + ':' + original['definition_key'])
    if 'derivation' in candidate:
        candidate['enumerated_derivation'] = candidate.pop('derivation')
    candidate['derivation'] = dict(rule=TRANSFORM, required_constraints=[],
        zero_groups='absent body group is recovered as zero while the original demand row survives')
    return candidate, proof


def _validate_body_read(read, proof, part):
    inverse = {}
    for binding, canonical in read.get('bindings', {}).items():
        if canonical in inverse:
            raise ValueError('Ambiguous complete-demand-body source binding')
        inverse[canonical] = binding
    nodes = part['nodes']
    positions = {node['binding']: i for i, node in enumerate(nodes)}
    source_nodes = {node['binding']: node for node in proof['logical_nodes']}
    covered = set()
    for edge in proof['source_edges']:
        matches = [(i, rel) for i, rel in enumerate(part['relationships'])
                   if rel['binding'] == inverse.get(edge['binding'])]
        if len(matches) != 1:
            raise ValueError('Complete demand-body relationship binding is missing')
        index, rel = matches[0]
        if (rel.get('recursive') or bool(rel.get('directed')) != edge['directed'] or
                rel.get('lower_bound', 1) != 1 or rel.get('upper_bound', 1) != 1 or
                set(rel['types']) != set(edge['types'])):
            raise ValueError('Complete demand-body relationship domain differs')
        expected = []
        for endpoint in ('source', 'destination'):
            canonical = edge[endpoint]
            position = positions.get(inverse.get(canonical))
            if (position is None or
                    set(nodes[position]['labels']) != set(source_nodes[canonical]['labels'])):
                raise ValueError('Complete demand-body endpoint domain differs')
            expected.append(position)
        actual = [rel['source'], rel['destination']]
        if actual != expected and (edge['directed'] or actual != list(reversed(expected))):
            raise ValueError('Complete demand-body relationship endpoint mapping differs')
        covered.add(index)
    if covered != set(read.get('covered_relationships', [])):
        raise ValueError('Complete demand-body Usage must cover exactly its summarized body')
    clauses = [clause for clause in part.get('clauses', []) if covered & set(clause['relationships'])]
    if (len(clauses) != 1 or not clauses[0].get('optional') or
            set(clauses[0]['relationships']) != covered or clauses[0].get('predicates')):
        raise ValueError('Complete demand-body summary must replace its entire original OPTIONAL')
    bound = set(part.get('input_bindings', [])) | set(clauses[0].get('bound_before', []))
    if any(inverse.get(key) not in bound for key in proof['physical_keys']):
        raise ValueError('Complete demand-body endpoints must be bound before OPTIONAL')
    return inverse, covered


def rewrite_demand_count_uses(original, transforms, query_parts, original_index):
    """Expand direction-paired reads into independently usable full summaries."""
    ids, reads, recipes = original.get('candidate_ids', []), original.get('reads', []), original.get('recoveries', [])
    if (original.get('scope', 'local') != 'local' or len(ids) not in (1, 2) or len(reads) != len(ids) or
            any(transforms.get(cid, {}).get('kind') != TRANSFORM for cid in ids) or
            len(recipes) != 1 or recipes[0].get('rule') != 'R2b' or
            recipes[0].get('reads') != list(range(len(ids)))):
        raise ValueError('Complete demand-body lowering needs a single checked OPTIONAL count region')
    part = original.get('query_part') or original.get('shared_query_part') or query_parts.get(
        original.get('query_part_ref', original.get('source')))
    if not part or part.get('unsupported_reason') or len(part.get('aggregates', [])) != 1:
        raise ValueError('Complete demand-body lowering needs its original typed aggregate boundary')
    first = reads[0]
    if (not first.get('optional') or first.get('match_predicates') or first.get('no_match_projections') or
            set(first.get('columns', {}).values()) != {0} or original.get('edge_identity_predicates')):
        raise ValueError('Complete demand-body read has unsupported scalar or relationship conditions')
    for read in reads[1:]:
        if read.get('covered_relationships') or dict(read, covered_relationships=first['covered_relationships']) != first:
            raise ValueError('Direction-paired demand reads must cover the same source exactly once')
    aggregate = recipes[0].get('aggregate', {})
    children = aggregate.get('children', [])
    if (aggregate.get('kind') != 5 or aggregate.get('name') != 'COUNT' or aggregate.get('distinct') or len(children) != 1 or
            children[0].get('kind') != 1 or children[0].get('binding') not in first.get('null_bindings', []) or
            signature(aggregate.get('cypher', '')) != signature('COUNT(' + children[0].get('cypher', '') + ')') or
            signature(part['aggregates'][0].get('cypher', '')) != signature(aggregate.get('cypher', '')) or
            not set(recipes[0].get('required_columns', [])) <= set(first['columns']) or
            recipes[0].get('no_match_operand', {}).get('kind') != 0 or
            not recipes[0].get('no_match_operand', {}).get('nullable')):
        raise ValueError('Complete demand-body recovery requires a nullable body-node COUNT')
    results = []
    for index, cid in enumerate(ids):
        proof = transforms[cid]
        inverse, covered = _validate_body_read(first, proof, part)
        if first['bindings'].get(children[0]['binding']) not in {n['binding'] for n in proof['logical_nodes']}:
            raise ValueError('Counted body node does not belong to the complete summary')
        hidden = {nodeside for rel in proof['source_edges'] for nodeside in (rel['source'], rel['destination'])}
        hidden = {inverse[binding] for binding in hidden - set(proof['physical_keys'])}
        hidden |= {inverse[edge['binding']] for edge in proof['source_edges']}

        def dependencies(expression):
            if isinstance(expression, dict):
                result = {expression['binding']} if expression.get('binding') else set()
                for value in expression.values():
                    result |= dependencies(value)
                return result
            if isinstance(expression, list):
                return set().union(*(dependencies(value) for value in expression)) if expression else set()
            return set()

        if any(dependencies(expression) & hidden for field in ('group_by', 'remaining_filters')
               for expression in original.get(field, [])):
            raise ValueError('Complete demand-body internal node escapes into the grouping key')
        result = copy.deepcopy(original)
        result.pop('demand_domain_read', None)
        result['candidate_ids'] = [cid]
        result['definitions'] = [original['definitions'][index]]
        result['reads'] = [copy.deepcopy(first)]
        result['reads'][0]['enumerated_carriers'] = result['reads'][0].pop('carriers', [])
        result['reads'][0]['physical_key_bindings'] = [inverse[key] for key in proof['physical_keys']]
        result['recoveries'][0]['reads'] = [0]
        result['native_demand_count_summary'] = dict(kind=TRANSFORM, original_usage_index=original_index,
            enumerated_candidate_ids=list(ids), selected_candidate_id=cid,
            enumerated_definitions=list(original['definitions']), enumerated_reads=copy.deepcopy(reads),
            enumerated_direction_proof=copy.deepcopy(original.get('demand_domain_read')),
            physical_source_query=proof['physical_source_query'], original_region=sorted(covered),
            demand_relationship='original_query_unmodified', zero_group='recover_zero',
            grouping_constraints='catalog-independent; retain SUM for outer duplicates')
        results.append(result)
    return results
