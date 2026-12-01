"""Use relationship-domain summaries on the already bound demand edge.

No second relationship match is introduced. Direction partitions read the
forward/reverse properties of the exact original edge. With only one direction
selected, the untouched OPTIONAL computation remains online for the other.
"""
import copy
import itertools
import json

if __package__:
    from .rewrite_index_query import (Unsupported, bindings, decode, fresh_name, ident,
                                      replace_tokens, signature, tokens, zero_if_null)
else:
    from rewrite_index_query import (Unsupported, bindings, decode, fresh_name, ident,
                                     replace_tokens, signature, tokens, zero_if_null)

RULE = 'bound_relationship_direction_count_v1'


def _eligible(use, part, evidence):
    if (use.get('scope') != 'local' or len(use.get('reads', [])) != 1
            or len(use.get('candidate_ids', [])) != 1
            or len(use.get('recoveries', [])) != 1 or not part
            or part.get('unsupported_reason') or len(part.get('aggregates', [])) != 1):
        return False
    read, recovery = use['reads'][0], use['recoveries'][0]
    if (not read.get('optional') or recovery.get('rule') != 'R2b'
            or recovery.get('reads') != [0]
            or recovery.get('aggregate', {}).get('name') != 'COUNT'
            or recovery.get('aggregate', {}).get('distinct')
            or recovery.get('no_match_operand', {}).get('kind') != 0
            or not recovery.get('no_match_operand', {}).get('nullable')):
        return False
    clauses = part.get('clauses', [])
    if not clauses or not clauses[-1].get('optional'):
        return False
    covered = set(read.get('covered_relationships', []))
    if not covered or covered != set(clauses[-1].get('relationships', [])):
        return False
    bound = set(clauses[-1].get('bound_before', [])) | set(part.get('input_bindings', []))
    live = set(evidence.get('query_key_bindings', [])) | {evidence.get('carrier_binding')}
    if len(evidence.get('query_key_bindings', [])) != 2 or not live <= bound:
        return False
    operand = recovery['aggregate'].get('children', [])
    if (len(operand) != 1 or operand[0].get('kind') != 1
            or not bindings(operand[0]) <= set(read.get('null_bindings', []))):
        return False
    if any(bindings(e) & set(read.get('null_bindings', [])) for e in use.get('group_by', [])):
        return False
    return not any(bindings(e) - bound for e in read.get('match_predicates', []))


def enrich_domain_reads(enumeration):
    """Turn checked demand obligations into mutually exclusive count reads."""
    if __package__:
        from .index_candidate_domains import _domains, _parts
    else:
        from index_candidate_domains import _domains, _parts
    out = dict(enumeration)
    out['uses'] = list(enumeration.get('uses', []))
    candidates = {c['id']: c for c in enumeration['candidates']}
    seen = set()
    for use in out['uses']:
        if use.get('demand_domain_read'):
            seen.add(json.dumps(use, sort_keys=True, separators=(',', ':')))
    original_uses = {}
    for use in enumeration.get('uses', []):
        if not use.get('demand_domain_read') and len(use.get('candidate_ids', [])) == 1:
            original_uses.setdefault((use['source'], use['candidate_ids'][0]), []).append(use)
    added = 0
    current_parts = _parts(enumeration)
    for evidence in enumeration.get('domain_read_obligations', []):
        base_id = evidence['original_candidate_id']
        base = candidates[base_id]
        ids = evidence.get('candidate_ids', [])
        if len(ids) != 2 or any(cid not in candidates for cid in ids):
            continue
        for original in original_uses.get((evidence['original_use_source'], base_id), []):
            inverse = {canonical: bound for bound, canonical in original['reads'][0].get('bindings', {}).items()}
            if [inverse.get(key) for key in base['keys']] != evidence['query_key_bindings']:
                continue
            # Obligations can be retained in a checkpoint while query metadata
            # changes. Recheck the mandatory origin and every intervening WITH,
            # not only the current OPTIONAL's live input names.
            verified = [actual for _, actual in _domains(
                enumeration, current_parts, original, original['reads'][0], base,
                {node['binding']: node for node in base['nodes']})]
            if not any(all(evidence.get(key) == value for key, value in actual.items())
                       for actual in verified):
                continue
            part = (original.get('query_part') or original.get('shared_query_part')
                    or enumeration.get('query_parts', {}).get(original.get('query_part_ref', original['source'])))
            if not _eligible(original, part, evidence):
                continue
            for count in (1, 2):
                for selected in itertools.combinations(ids, count):
                    use = copy.deepcopy(original)
                    use['candidate_ids'] = list(selected)
                    use['definitions'] = [candidates[cid]['definition_key'] for cid in selected]
                    use['reads'] = [copy.deepcopy(original['reads'][0]) for cid in selected]
                    for i, read in enumerate(use['reads']):
                        if i:
                            read['covered_relationships'] = []
                        read['carriers'] = [j for j, carrier in enumerate(enumeration['input'].get('carriers', []))
                                            if carrier.get('kind') == 'edge' and
                                            carrier.get('relationship_type') == evidence['carrier_type']]
                        read['columns'] = {key: 0 for key in original['recoveries'][0]['required_columns']}
                    use['recoveries'][0]['reads'] = list(range(count))
                    use['query_part'] = part
                    use['demand_domain_read'] = {
                        'rule': RULE, 'base_candidate_id': base_id,
                        'base_key_order': base['keys'],
                        'query_key_bindings': evidence['query_key_bindings'],
                        'carrier_binding': evidence['carrier_binding'],
                        'carrier_type': evidence['carrier_type'],
                        'origin_query_part_ref': evidence['origin_query_part_ref'],
                        'domain_evidence': copy.deepcopy(evidence),
                        'fallback': 'original_optional_count_for_unselected_edge_orientation',
                    }
                    key = json.dumps(use, sort_keys=True, separators=(',', ':'))
                    if key not in seen:
                        out['uses'].append(use)
                        seen.add(key)
                        added += 1
    out['demand_domain_read_enrichment'] = {'rule': RULE, 'added_uses': added,
                                           'same_edge_identity_preserved': True}
    return out


def render_domain_stage(use, stage, accesses, candidates, row_prefix, *, reserved_names=None):
    if __package__:
        from .rewrite_index_query import render_stage
        from .index_rewrite_group_uniqueness import single_outer_row
        from .index_candidate_domains import RULE as DOMAIN_RULE
    else:
        from rewrite_index_query import render_stage
        from index_rewrite_group_uniqueness import single_outer_row
        from index_candidate_domains import RULE as DOMAIN_RULE
    proof = use['demand_domain_read']
    ids, reads = use['candidate_ids'], use['reads']
    part = use.get('query_part') or use.get('shared_query_part')
    normalized = copy.deepcopy(use)
    normalized['candidate_ids'] = normalized['candidate_ids'][:1]
    normalized['reads'] = normalized['reads'][:1]
    normalized['recoveries'][0]['reads'] = [0]
    if (proof.get('rule') != RULE or not ids or len(ids) != len(reads)
            or not _eligible(normalized, part, proof['domain_evidence'])):
        raise Unsupported('Relationship-domain COUNT boundary proof is incomplete')
    for field in ('carrier_binding', 'carrier_type', 'query_key_bindings', 'origin_query_part_ref'):
        if proof.get(field) != proof['domain_evidence'].get(field):
            raise Unsupported('Relationship-domain read source embedding differs from its carrier proof')
    if [reads[0].get('bindings', {}).get(key) for key in proof['query_key_bindings']] != proof['base_key_order']:
        raise Unsupported('Relationship-domain proof uses a different source embedding')
    for other in reads[1:]:
        if (other.get('covered_relationships') or
                dict(other, covered_relationships=reads[0]['covered_relationships']) != reads[0]):
            raise Unsupported('Direction partitions must replace one region exactly once')
    aliases = dict(use.get('aliases', {}))
    for item, output in zip(stage['items'], use['outputs']):
        ts = tokens(item['expression'])
        if output.get('kind') == 1 and len(ts) == 1 and (ts[0]['kind'] == 'word' or ts[0]['text'].startswith('`')):
            aliases[output['binding']] = decode(ts[0]['text'])
    edge = ident(aliases.get(proof['carrier_binding'], proof['carrier_binding']))
    qkeys = [ident(aliases.get(k, k)) for k in proof['query_key_bindings']]
    tests, contributions, orientations = [], [], []
    total_count_values = {}
    for cid in ids:
        candidate, access = candidates[cid], accesses[cid]
        derivation, validation = candidate.get('derivation', {}), candidate.get('validation', {})
        if (derivation.get('rule') != DOMAIN_RULE
                or proof['base_candidate_id'] not in derivation.get('base_candidate_ids', [])
                or candidate.get('storage', {}).get('kind') != 'edge'
                or candidate['storage'].get('relationship_type') != proof['carrier_type']
                or not candidate['storage'].get('unique_key')
                or access.get('native_kind') != 'edge'
                or validation.get('source_binding') != 'passed'
                or validation.get('semantic_proof') != 'rule_checked_under_declared_contracts'
                or derivation.get('statistics', [{}])[0].get('kind') != 'row_count'):
            raise Unsupported('Unvalidated or inconsistent relationship-domain carrier')
        orientation = (0 if candidate['keys'] == proof['base_key_order'] else
                       1 if candidate['keys'] == list(reversed(proof['base_key_order'])) else None)
        if orientation is None or orientation in orientations:
            raise Unsupported('Direction partitions overlap or lose the base key order')
        orientations.append(orientation)
        # Give self-loop bindings to orientation zero only. Otherwise both
        # equality tests hold and adding the two contributions doubles counts.
        forward = f'START_NODE({edge}) = {qkeys[0]} AND END_NODE({edge}) = {qkeys[1]}'
        backward = f'START_NODE({edge}) = {qkeys[1]} AND END_NODE({edge}) = {qkeys[0]}'
        test = '(' + (forward if orientation == 0 else backward + ' AND NOT (' + forward + ')') + ')'
        tests.append(test)
        if __package__:
            from .index_native_presence import presence_condition
        else:
            from index_native_presence import presence_condition
        accepted = [presence_condition(access, edge)]
        accepted.extend('(' + replace_tokens(p['cypher'], {}, aliases) + ')'
                        for p in reads[0].get('match_predicates', []))
        value = edge + '.' + ident(access['value_properties'][0])
        contributions.append('CASE WHEN ' + test + ' AND ' + ' AND '.join(accepted)
                             + ' THEN ' + value + ' ELSE 0 END')
        # A proved positive COUNT uses a nonnegative, default-zero value on
        # every retained demand edge. With both orientations present, the
        # mandatory carrier proof establishes that exactly one orientation
        # applies (self loops belong to the forward branch). A single source
        # endpoint test is sufficient; neither another endpoint test nor the
        # redundant "positive value, otherwise zero" expression is needed.
        if __package__:
            from .index_native_presence import count_presence
        else:
            from index_native_presence import count_presence
        presence = count_presence(candidate)
        if (presence is not None and presence == access.get('presence_proof')
                and access.get('presence_count_property') == access['value_properties'][0]
                and not access.get('presence_property')
                and not reads[0].get('match_predicates')):
            total_count_values[orientation] = value
    transformed = copy.deepcopy(use)
    transformed.pop('demand_domain_read')
    transformed.update(candidate_ids=[], definitions=[], reads=[], recoveries=[], aliases=aliases)
    transformed['query_part'] = copy.deepcopy(part)
    transformed.pop('shared_query_part', None)
    target = transformed['query_part']['clauses'][-1]
    clause_projections = {}
    if len(ids) == 1:
        # Both endpoint tests depend only on the mandatory carrier row.
        # Project the guard before the optional expansion so the RHS does
        # not need to rebuild the outer relationship record.
        names = set(aliases.values()) if reserved_names is None else reserved_names
        guard = ident(fresh_name(row_prefix + '_fallback', names))
        clause_projections[len(part['clauses']) - 1] = 'WITH *, NOT (' + tests[0] + ') AS ' + guard
        target.setdefault('predicates', []).append({'kind': 4, 'name': 'NOT', 'binding': '',
            'children': [], 'type': 'BOOL', 'cypher': guard})
    else:
        removed = set(target['relationships'])
        mapping = {old: new for new, old in enumerate(i for i in range(len(part['relationships'])) if i not in removed)}
        transformed['query_part']['relationships'] = [r for i, r in enumerate(part['relationships']) if i not in removed]
        transformed['query_part']['clauses'].pop()
        for clause in transformed['query_part']['clauses']:
            clause['relationships'] = [mapping[i] for i in clause['relationships']]
    transformed['remaining_relationships'] = list(range(len(transformed['query_part']['relationships'])))
    body, _ = render_stage(transformed, stage, accesses, candidates, row_prefix,
                           reserved_names=reserved_names, clause_projections=clause_projections)
    aggregate = use['recoveries'][0]['aggregate']
    original = replace_tokens(aggregate['cypher'], {}, aliases)
    value = ' + '.join('(' + value + ')' for value in contributions)
    if len(ids) == 2 and set(total_count_values) == {0, 1}:
        value = ('CASE WHEN START_NODE(' + edge + ') = ' + qkeys[0]
                 + ' THEN ' + total_count_values[0]
                 + ' ELSE ' + total_count_values[1] + ' END')
    recovered = value if len(ids) == 2 and single_outer_row(use) else zero_if_null('SUM(' + value + ')')
    if len(ids) == 1:
        recovered = '(' + recovered + ') + ' + original
    replacements = {signature(original): recovered, signature(aggregate['cypher']): recovered}
    return replace_tokens(body, replacements), replacements
