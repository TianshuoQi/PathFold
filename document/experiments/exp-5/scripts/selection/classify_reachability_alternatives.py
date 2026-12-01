"""Add conservative carrier/application evidence to an existing rewrite audit.

This never changes the audit or runs an engine. Equal-source COUNT carriers may
reverse key order, or retain additional keys and be rolled up by the final SUM.
Logical-plan text is not a bound AST: ambiguous repeated aliases and plans with
residual source regions are explicitly retained as unproved.
"""
from __future__ import annotations

import argparse
from collections import Counter, defaultdict
import hashlib
from itertools import permutations
import json
from pathlib import Path
import re

from selection.audit_plan_reachability import digest, load, signature, write_json


def normalized_body(query):
    body = query.rsplit('RETURN', 1)[0]
    if 'FROM (' in body:
        body = body.split('FROM (', 1)[1]
    return ' '.join(body.split())


def source_automorphisms(body, nodes):
    """Exact finite multigraph proof for the enumerator's fixed-hop sources."""
    labels = {node['binding']: tuple(node['labels']) for node in nodes}
    identity = {name: name for name in labels}
    if len(labels) > 6:
        return [identity]
    text = body.replace('`', '')
    pattern = re.compile(r'MATCH\s*\((n\d+):([A-Za-z_][A-Za-z_0-9]*)\)'
                         r'-\[(e\d+):([A-Za-z_][A-Za-z_0-9]*)\](-|->)'
                         r'\((n\d+):([A-Za-z_][A-Za-z_0-9]*)\)')
    matches = list(pattern.finditer(text))
    if not matches or pattern.sub('', text).strip():
        return [identity]
    edges = []
    for match in matches:
        left, left_label, _, edge_label, direction, right, right_label = match.groups()
        if labels.get(left) != (left_label,) or labels.get(right) != (right_label,):
            return [identity]
        endpoints = (left, right) if direction == '->' else tuple(sorted((left, right)))
        edges.append((direction, edge_label, *endpoints))
    original = Counter(edges)
    names = sorted(labels)
    result = []
    for image in permutations(names):
        mapping = dict(zip(names, image))
        if any(labels[name] != labels[mapping[name]] for name in names):
            continue
        transformed = []
        for direction, edge_label, left, right in edges:
            endpoints = (mapping[left], mapping[right])
            if direction == '-':
                endpoints = tuple(sorted(endpoints))
            transformed.append((direction, edge_label, *endpoints))
        if Counter(transformed) == original:
            result.append(mapping)
    return result


def definitions(enumeration, builds):
    result = {}
    for candidate in enumeration['candidates']:
        cid = candidate['id']
        branches = builds[cid]['branches']
        columns = candidate.get('columns', [])
        validation = candidate.get('validation', {})
        if (candidate.get('kind') != 1 or candidate.get('predicates') or len(columns) != 1
                or columns[0].get('kind') != 1 or columns[0].get('distinct')
                or columns[0].get('type') != 'INT64' or len(branches) != 1
                or len(branches[0].get('value_columns', [])) != 1
                or not candidate['storage'].get('unique_key')
                or validation.get('source_binding') != 'passed'
                or validation.get('semantic_proof') != 'rule_checked_under_declared_contracts'):
            continue
        body = normalized_body(candidate['source_query'])
        if body != normalized_body(branches[0]['fill']):
            continue
        keys = candidate['keys']
        source_identity = signature(dict(body=body, columns=columns, nodes=candidate['nodes']))
        result[cid] = dict(candidate_id=cid, source_body=body, source_family=source_identity,
            key_family=signature(dict(source=source_identity, keys=sorted(keys))),
            ordered_keys=keys, storage_kind=candidate['storage']['kind'],
            table=branches[0]['target'], property=branches[0]['value_columns'][0],
            source_query=candidate['source_query'], fill=branches[0]['fill'],
            source_automorphisms=source_automorphisms(body, candidate['nodes']),
            source_contract='enumerator_checked_complete_keyed_COUNT_star')
    return result


def split_arguments(expression):
    depth, start, result = 0, 0, []
    for i, ch in enumerate(expression):
        depth += (ch == '(') - (ch == ')')
        if depth < 0:
            raise ValueError('Unbalanced expression')
        if ch == ',' and depth == 0:
            result.append(expression[start:i].strip())
            start = i + 1
    if depth:
        raise ValueError('Unbalanced expression')
    result.append(expression[start:].strip())
    return result


def count_factors(expression):
    """Parse products and exact zero-if-null guards; never count text hits."""
    expression = expression.strip()
    if expression.startswith('*(') and expression.endswith(')'):
        arguments = split_arguments(expression[2:-1])
        if len(arguments) != 2:
            raise ValueError('Product is not binary')
        return [factor for arg in arguments for factor in count_factors(arg)]
    guarded = re.fullmatch(r'CASE WHEN IS_NULL\(([^()]+)\) THEN 0 ELSE \1(?: END)?', expression)
    if guarded:
        expression = guarded.group(1)
    property_ref = re.fullmatch(r'([A-Za-z_][A-Za-z_0-9-]*)\.([A-Za-z_][A-Za-z_0-9-]*)', expression)
    if not property_ref:
        raise ValueError('Not a complete product of public count properties: ' + expression)
    return [dict(variable=property_ref.group(1), property=property_ref.group(2))]


def aggregate_factors(plan):
    lines = plan.splitlines()
    positions = [i for i, line in enumerate(lines) if line.startswith('AGGREGATE[')]
    if len(positions) != 1 or 'Group By []' not in lines[positions[0]]:
        raise ValueError('Expected one global aggregate')
    line = lines[positions[0] + 1]
    if not line.startswith('PROJECTION[') or not line.endswith(']'):
        raise ValueError('Missing immediate aggregate input projection')
    return count_factors(line[len('PROJECTION['):-1])


def carrier_scans(plan, catalog):
    scans = []
    for line in plan.splitlines():
        if not line.startswith('EXTEND['):
            continue
        match = re.match(r'EXTEND\[([A-Za-z_][A-Za-z_0-9]*)(<-|-)(.*?),(->|-)([A-Za-z_][A-Za-z_0-9]*) Cardinality:', line)
        if not match:
            continue
        left, incoming, relation, outgoing, right = match.groups()
        if (incoming, outgoing) not in (('-', '->'), ('<-', '-')):
            continue
        for cid, definition in catalog.items():
            table = definition['table']
            if definition['storage_kind'] != 'derived_edge' or not relation.endswith(table):
                continue
            endpoints = (left, right) if incoming == '-' else (right, left)
            scans.append(dict(candidate_id=cid, alias=relation[:-len(table)],
                key_bindings=dict(zip(definition['ordered_keys'], endpoints)), plan_line=line))
    return scans


def raw_variable(name):
    match = re.fullmatch(r'_\d+_(.+)', name)
    if not match:
        raise ValueError('Unknown bound variable spelling: ' + name)
    return match.group(1)


def match_applications(expected, factors):
    """Find a distinct expected application for every observed count factor."""
    edges, witnesses = [], {}
    for factor in factors:
        choices = []
        for i, application in enumerate(expected):
            if factor['source_family'] != application['source_family']:
                continue
            for automorphism in factor.get('source_automorphisms', [{key: key for key in factor['ordered_keys']}]):
                if not set(application['ordered_keys']).issubset(automorphism[key] for key in factor['ordered_keys']):
                    continue
                for bindings in factor['possible_key_bindings']:
                    if all(application['all_source_bindings'].get(automorphism[key]) == value for key, value in bindings.items()):
                        choices.append(i)
                        witnesses[len(edges), i] = dict(source_automorphism=automorphism, carrier_bindings=bindings)
                        break
                if i in choices:
                    break
        edges.append(choices)
    selected = {}
    def augment(factor, visited):
        for application in edges[factor]:
            if application in visited:
                continue
            visited.add(application)
            if application not in selected or augment(selected[application], visited):
                selected[application] = factor
                return True
        return False
    if len(expected) != len(factors) or not all(augment(i, set()) for i in range(len(factors))):
        return None
    return [dict(application=i, factor=selected[i], **witnesses[selected[i], i]) for i in range(len(expected))]


def classify(record, plan, enumeration, catalog, probe_row):
    result = dict(plan_id=record['plan_id'], query_id=record['query_id'],
        query_names=record['query_names'], original_classification=record['classification'],
        requires=record['requires'], consumed_views=record['consumed_views'],
        missing_views=record['missing_views'], artifacts=record['artifacts'],
        semantic_equivalence='unproved', execution_equivalence='not_checked',
        bound_expression_identity_proven=False)
    if record['combination_semantics']['status'] != 'proved_under_candidate_contracts' or not record['output_contract_preserved']:
        return dict(result, classification='original_audit_not_proved')
    try:
        use = enumeration['uses'][plan['evidence']['use_indices'][0]]
        part = enumeration['query_parts'][use.get('query_part_ref', use['source'])]
        expected = []
        for cid, read in zip(use['candidate_ids'], use['reads']):
            definition = catalog[cid]
            expected.append(dict(candidate_id=cid, source_family=definition['source_family'],
                ordered_keys=definition['ordered_keys'], covered_relationships=read['covered_relationships'],
                all_source_bindings={canonical: raw_variable(original)
                    for original, canonical in read['bindings'].items() if canonical.startswith('n')}))
        actual_tables = {read['table'] for read in probe_row['semantic_reads'] if read['kind'] == 'relationship'}
        original_labels = {label for relationship in part['relationships'] for label in relationship['types']}
        result.update(expected_applications=expected, expected_application_count=len(expected),
            original_residual_relationships=use['remaining_relationships'],
            original_base_labels=sorted(original_labels), observed_relationship_tables=sorted(actual_tables),
            observed_base_labels=sorted(actual_tables & original_labels),
            carrier_scans=carrier_scans(record['logical_plan'], catalog))
        alternatives = {}
        for missing in record['missing_views']:
            definition = catalog[missing]
            alternatives[missing] = [dict(candidate_id=cid,
                kind=('same_complete_key_group' if set(catalog[cid]['ordered_keys']) == set(definition['ordered_keys'])
                      else 'finer_key_count_rollup'),
                requested_keys=definition['ordered_keys'], observed_keys=catalog[cid]['ordered_keys'])
                for cid in record['consumed_views'] if catalog[cid]['source_family'] == definition['source_family']
                and set(definition['ordered_keys']).issubset(catalog[cid]['ordered_keys'])]
        result['carrier_alternatives'] = alternatives
        by_property = {definition['property']: cid for cid, definition in catalog.items()}
        factors = []
        for factor in aggregate_factors(record['logical_plan']):
            cid = by_property[factor['property']]
            definition = catalog[cid]
            if cid not in record['consumed_views']:
                raise ValueError('Factor has no consumed physical carrier')
            possible = ([{definition['ordered_keys'][0]: factor['variable']}]
                if definition['storage_kind'] == 'vertex' else [scan['key_bindings']
                    for scan in result['carrier_scans'] if scan['candidate_id'] == cid and scan['alias'] == factor['variable']])
            unique = {json.dumps(item, sort_keys=True): item for item in possible}
            factors.append(dict(factor, candidate_id=cid, source_family=definition['source_family'],
                ordered_keys=definition['ordered_keys'], source_automorphisms=definition['source_automorphisms'],
                possible_key_bindings=list(unique.values())))
        result.update(observed_factors=factors, observed_application_count=len(factors),
            observed_factor_counts=dict(Counter(factor['candidate_id'] for factor in factors)))
        assignment = match_applications(expected, factors)
        result['application_matching'] = assignment
        if use['remaining_relationships']:
            result['classification'] = 'residual_regions_require_bound_identity_proof'
        elif result['observed_base_labels']:
            result['classification'] = 'closed_plan_retains_original_source_labels'
        elif assignment is None:
            result['classification'] = 'application_binding_or_multiplicity_unproved'
        elif any(len(factor['possible_key_bindings']) != 1 for factor in factors):
            result['classification'] = 'closed_count_application_witness_with_ambiguous_aliases'
        else:
            result['classification'] = 'closed_count_binding_and_multiplicity_witness'
        # A text witness is stronger than a physical read set, but does not
        # expose unique bound aggregate-child identities or prove execution.
        return result
    except (KeyError, IndexError, TypeError, ValueError) as error:
        return dict(result, classification='application_evidence_unproved', reason=str(error))


def run(campaign, audit, output):
    inputs = dict(enumeration=campaign / 'plans/native-enumeration.json',
                  prepared=campaign / 'plans/prepared.json', builds=campaign / 'plans/native-builds.json',
                  audit=audit / 'report.json')
    enumeration, prepared, builds, report = (load(inputs[key]) for key in ('enumeration', 'prepared', 'builds', 'audit'))
    catalog = definitions(enumeration, builds)
    plans = {plan['id']: plan for plan in prepared['pending_plans']}
    probes, records = {}, []
    for record in report['plans']:
        folder = record['artifacts']
        if folder not in probes:
            probes[folder] = {row['id']: row for row in load(Path(folder) / 'result.json')['queries']}
        records.append(classify(record, plans[record['plan_id']], enumeration, catalog, probes[folder][record['query_id']]))
    families = defaultdict(list)
    for cid, definition in catalog.items():
        families[definition['key_family']].append(cid)
    equivalent = {key: sorted(ids) for key, ids in families.items() if len(ids) > 1}
    final = dict(format_version=1, input_sha256={str(path): digest(path) for path in inputs.values()},
        script_sha256=digest(Path(__file__)), engine_provenance=report['provenance'],
        definitions=catalog, equal_key_families=equivalent, equal_key_family_count=len(equivalent),
        plan_count=len(records), classification_counts=dict(Counter(row['classification'] for row in records)),
        missing_target_classification_counts=dict(Counter(row['classification'] for row in records if row['missing_views'])),
        executed_queries=False, semantic_equivalence_proven_count=0,
        limitation='Logical text witnesses and enumerator-checked COUNT contracts are not a universal execution proof. '
                   'Residual regions need bound relationship identities; repeated printed aliases may hide distinct aggregate children.',
        plans=records)
    write_json(output, final)
    print(json.dumps({key: final[key] for key in ('plan_count', 'equal_key_family_count', 'classification_counts',
                                                'missing_target_classification_counts')}, indent=2))
    return final


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--campaign', type=Path, required=True)
    parser.add_argument('--audit', type=Path, required=True)
    parser.add_argument('--output', type=Path, required=True)
    args = parser.parse_args()
    run(args.campaign, args.audit, args.output)


if __name__ == '__main__':
    main()
