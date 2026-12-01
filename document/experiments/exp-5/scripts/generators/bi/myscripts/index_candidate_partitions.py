"""Derive independent label carriers from proved multi-label COUNT candidates.

The candidate definition remains parameter independent. Each new usage keeps
the original OPTIONAL boundary and falls back to online COUNT for labels whose
carriers were not selected. Graph labels denote disjoint vertex tables here;
numeric primary keys are never used to decide the partition.
"""
from __future__ import annotations

import copy
import hashlib
import itertools
import json

if __package__:
    from .enumerate_bi_history import cypher_tokens
    from .rewrite_index_query import bindings, decode, ident, query_stages, tokens
else:
    from enumerate_bi_history import cypher_tokens
    from rewrite_index_query import bindings, decode, ident, query_stages, tokens


RULE = 'key_label_partition_count_v1'


def _restrict_key(source, key, label):
    """Restrict existing node-label declarations, without touching literals."""
    ts, edits = tokens(source), []
    for i in range(len(ts) - 3):
        if (ts[i]['text'] != '(' or decode(ts[i + 1]['text']) != key or
                ts[i + 2]['text'] != ':'):
            continue
        j = i + 2
        while j + 1 < len(ts) and ts[j]['text'] == ':':
            j += 2
        if ts[j]['text'] not in (')', '{'):
            raise ValueError('Unsupported key node label declaration')
        edits.append((ts[i + 2]['begin'], ts[j]['begin'], ':' + ident(label)))
    if not edits:
        raise ValueError('No declared canonical key labels in the source')
    for begin, end, value in reversed(edits):
        source = source[:begin] + value + source[end:]
    return source


def _eligible_use(use, candidate, part):
    if (use.get('scope') != 'local' or len(use.get('reads', [])) != 1 or
            len(use.get('recoveries', [])) != 1 or not part or
            part.get('unsupported_reason')):
        return False
    read, recipe = use['reads'][0], use['recoveries'][0]
    if (recipe.get('rule') != 'R2b' or recipe.get('reads') != [0] or
            len(part.get('aggregates', [])) != 1 or not read.get('optional') or
            recipe.get('aggregate', {}).get('distinct') or
            recipe.get('no_match_operand', {}).get('kind') != 0 or
            not recipe['no_match_operand'].get('nullable')):
        return False
    key_names = [name for name, canonical in read.get('bindings', {}).items()
                 if canonical == candidate['keys'][0]]
    if len(key_names) != 1:
        return False
    key = key_names[0]
    positions = [i for i, clause in enumerate(part.get('clauses', []))
                 if set(read.get('covered_relationships', [])) & set(clause['relationships'])]
    if positions != [len(part.get('clauses', [])) - 1]:
        return False
    clause = part['clauses'][positions[0]]
    if (not clause['optional'] or not read.get('covered_relationships') or
            set(read['covered_relationships']) != set(clause['relationships'])):
        return False
    bound = set(clause.get('bound_before', [])) | set(part.get('input_bindings', []))
    if key not in bound:
        return False  # An optional newly introduced key requires a lookup.
    aggregate = recipe['aggregate']
    operands = aggregate.get('children', [])
    if (aggregate.get('name', '').upper() != 'COUNT' or len(operands) != 1 or
            operands[0].get('kind') != 1 or
            not bindings(operands[0]) <= set(read.get('null_bindings', []))):
        return False
    hidden = set(read.get('null_bindings', []))
    if any(bindings(expr) & hidden for expr in use.get('group_by', [])):
        return False
    # A residual predicate used by the property read must not need a hidden
    # optional binding; only bound-boundary predicates can guard a count.
    if any(bindings(expr) - bound for expr in read.get('match_predicates', [])):
        return False
    return True


def enrich_label_partitions(enumeration):
    """Return a copy with independent carriers and proved partial uses.

    This first rule supports a single COUNT(*) column, one vertex key with two
    to four labels, and one complete final OPTIONAL R2b region. All nonempty
    subsets are emitted as atomic alternatives; independent uses are not merged.
    New source bindings remain pending until the caller actually validates them.
    """
    # Existing definitions and uses are never modified here: only the two
    # lists grow and derivations gains a rule. Copy those containers and
    # share the (large) unchanged entries instead of deep-copying them all.
    out = dict(enumeration)
    for key in ('candidates', 'uses'):
        if key in out:
            out[key] = list(out[key])
    if 'derivations' in out:
        out['derivations'] = dict(out['derivations'])
    existing = {c['definition_key']: c for c in out.get('candidates', [])}
    originals = {c['id']: c for c in enumeration.get('candidates', [])}
    existing_uses = {json.dumps(u, sort_keys=True, separators=(',', ':'))
                     for u in out.get('uses', []) if u.get('label_partition')}
    derived = {}
    for use in enumeration.get('uses', []):
        if len(use.get('candidate_ids', [])) != 1 or use.get('label_partition'):
            continue
        original = originals.get(use['candidate_ids'][0])
        if not original or original.get('label_partition'):
            continue
        if (original.get('kind') != 1 or original.get('storage', {}).get('kind') != 'vertex' or
                len(original.get('keys', [])) != 1 or len(original.get('columns', [])) != 1 or
                original['columns'][0].get('kind') != 1 or
                original.get('validation', {}).get('semantic_proof') != 'rule_checked_under_declared_contracts' or
                original.get('validation', {}).get('source_binding') != 'passed'):
            continue
        nodes = {n['binding']: n for n in original['nodes']}
        key = original['keys'][0]
        domain = sorted(set(nodes[key]['labels']))
        if not 2 <= len(domain) <= 4 or any(kind == 'parameter' for kind, _ in cypher_tokens(original['source_query'])):
            continue
        stages = query_stages(original['source_query'])
        if (len(stages) != 1 or stages[0]['keyword'] != 'RETURN' or
                len(stages[0]['items']) != 2):
            continue
        part = (use.get('query_part') or use.get('shared_query_part') or
                enumeration.get('query_parts', {}).get(use.get('query_part_ref', use.get('source'))))
        if not _eligible_use(use, original, part):
            continue
        partitions = []
        for label in domain:
            descriptor = {'rule': RULE, 'parent_definition_key': original['definition_key'],
                          'key_binding': key, 'label': label, 'label_domain': domain}
            suffix = '|label_partition:' + json.dumps(descriptor, sort_keys=True, separators=(',', ':'))
            definition = original['definition_key'] + suffix
            if definition not in existing:
                candidate = copy.deepcopy(original)
                candidate['source_query'] = _restrict_key(candidate['source_query'], key, label)
                candidate.update(id='I-' + hashlib.sha256(definition.encode()).hexdigest()[:16],
                                 definition_key=definition,
                                 logical_definition_key=original.get('logical_definition_key', original['definition_key']) + suffix,
                                 label_partition=descriptor)
                next(n for n in candidate['nodes'] if n['binding'] == key)['labels'] = [label]
                candidate['storage']['source_labels'] = [label]
                candidate['storage']['structural_key'] = candidate['storage'].get('structural_key', '') + suffix
                candidate['validation']['source_binding'] = 'pending'
                candidate['validation']['execution_equivalence'] = 'not_checked_per_candidate'
                candidate['derivation'] = {
                    'rule': RULE, 'source_candidate_id': original['id'],
                    'key_labels_are_disjoint_vertex_tables': True,
                    'aggregate_unchanged': True, 'source_key_label_restricted': label,
                    'runtime_parameters_in_definition': False,
                    'read_contract': 'stored per-key count for selected labels; original OPTIONAL COUNT for uncovered labels',
                    'proof': 'Each input key has exactly one table label. Restricting the key label preserves its entire count group. A guarded fallback emits one null row for each covered input row, so summation preserves upstream bag multiplicity.'}
                out['candidates'].append(candidate)
                existing[definition] = candidate
            partitions.append(existing[definition])
            derived[definition] = existing[definition]['id']
        for count in range(1, len(partitions) + 1):
            for selected in itertools.combinations(partitions, count):
                variant = copy.deepcopy(use)
                variant['candidate_ids'] = [c['id'] for c in selected]
                variant['definitions'] = [c['definition_key'] for c in selected]
                variant['reads'] = [copy.deepcopy(use['reads'][0]) for c in selected]
                for read in variant['reads'][1:]:
                    # The atomic label-partition proof covers this region
                    # once. Additional carriers contribute disjoint key
                    # domains, not another overlapping graph region.
                    read['covered_relationships'] = []
                variant['recoveries'][0]['reads'] = list(range(len(selected)))
                variant['query_part'] = copy.deepcopy(part)
                variant['label_partition'] = {
                    'rule': RULE, 'parent_definition_key': original['definition_key'],
                    'key_binding': next(b for b, c in use['reads'][0]['bindings'].items() if c == key),
                    'label_domain': domain, 'covered_labels': [c['label_partition']['label'] for c in selected],
                    'fallback': 'original_optional_count_on_uncovered_labels',
                    'upstream_multiplicity': 'preserved_per_input_row'}
                usage_key = json.dumps(variant, sort_keys=True, separators=(',', ':'))
                if usage_key in existing_uses:
                    continue
                out['uses'].append(variant)
                existing_uses.add(usage_key)
    out.setdefault('derivations', {})[RULE] = {'candidate_ids': sorted(derived.values()),
                                            'new_source_binding': 'pending'}
    return out
