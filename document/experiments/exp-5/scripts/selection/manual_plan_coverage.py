"""Replay complete automatic rewrites and audit manual read obligations.

Manual policies are an independent acceptance oracle. They never supply Cypher
to the automatic renderer. A candidate/price match is not a plan equivalence
certificate. This module records generator replay, indexed-read correspondence,
declared semantic conditions and execution evidence separately.
"""
from __future__ import annotations

import argparse
import copy
import hashlib
import json
from pathlib import Path
import re

from myscripts.estimate_joint_index_plans import owner_of, query_source_closure
from myscripts.index_execution_costs import normalize_read
from myscripts.rewrite_index_query import decode, query_stages, render_query, signature, tokens
from myscripts.automatic_index_pipeline import materialized_source_consumer
from myscripts.manual_index_catalog import validated_presence_property
from myscripts.index_runtime_workload import bind_query_parameters


def fingerprint(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(',', ':'),
                                    ensure_ascii=False).encode()).hexdigest()


def text_fingerprint(value):
    return hashlib.sha256(value.encode()).hexdigest()


def file_fingerprint(path):
    digest = hashlib.sha256()
    with Path(path).open('rb') as stream:
        for block in iter(lambda: stream.read(1024 * 1024), b''): digest.update(block)
    return digest.hexdigest()


def _unique(rows, key, what):
    result = {row[key]: row for row in rows}
    if len(result) != len(rows):
        raise ValueError('Duplicate ' + what)
    return result


def _closure(identifiers, candidates):
    seen, active = set(), set()
    def visit(identifier):
        if identifier in active: raise ValueError('Cyclic candidate dependencies')
        if identifier not in candidates: raise ValueError('Unknown automatic candidate: ' + identifier)
        if identifier in seen: return
        active.add(identifier)
        for parent in candidates[identifier].get('requires', []): visit(parent)
        active.remove(identifier)
        seen.add(identifier)
    for identifier in identifiers: visit(identifier)
    return seen


def selected_uses(enumeration, plan):
    indices = plan.get('evidence', {}).get('use_indices')
    if (not isinstance(indices, list) or not indices or len(indices) != len(set(indices)) or
            any(type(i) is not int or i < 0 or i >= len(enumeration.get('uses', [])) for i in indices)):
        raise ValueError('Plan needs unique valid automatic use_indices')
    output = []
    for index in indices:
        use = copy.deepcopy(enumeration['uses'][index])
        reference = use.get('query_part_ref', use['source'])
        if not use.get('query_part') and reference in enumeration.get('query_parts', {}):
            use['query_part'] = enumeration['query_parts'][reference]
        output.append((index, use))
    return output


def baseline_output_columns(prepared, query):
    records = prepared.get('baseline_plans')
    if not records: return None
    record = records.get('baseline:' + query['id'])
    if record is None: raise ValueError('Missing baseline binding record')
    if (record.get('ok') is not True or record.get('query_sha256') != text_fingerprint(query['cypher']) or
            signature(record.get('cypher', '')) != signature(query['cypher']) or
            record.get('parameter_types', {}) != query.get('parameter_types', {})):
        raise ValueError('Baseline output contract is not bound to the original query')
    columns = record.get('columns')
    if not isinstance(columns, list) or not columns or any(
            not isinstance(c, dict) or not isinstance(c.get('name'), str) or not c['name'] or
            not isinstance(c.get('type'), str) or not c['type'] for c in columns):
        raise ValueError('Invalid baseline output column contract')
    evidence = prepared.get('baseline_binding_evidence')
    if not evidence:
        raise ValueError('Baseline output contract lacks binding provenance')
    from selection.generate_rewrites import read_baseline_binding
    try:
        expected, provenance = read_baseline_binding(evidence['manifest'], {'input': {'queries': [query]}})
    except (KeyError, OSError) as error:
        raise ValueError('Invalid baseline metadata provenance: ' + str(error)) from error
    if expected.get('baseline:' + query['id']) != record or provenance != evidence:
        raise ValueError('Baseline output contract differs from bound metadata evidence')
    return columns


def verify_generated_plan(enumeration, prepared, plan, accesses):
    """Replay actual Usage atoms from original queries and compare whole jobs.

    No success flag/string inside a supplied plan substitutes for this replay.
    Producer handoff is replayed with the same public source-consumer rule.
    Costs, query names and manual text do not affect the generated text.
    """
    candidates = _unique(enumeration['candidates'], 'id', 'automatic candidates')
    queries = _unique(enumeration['input']['queries'], 'id', 'original queries')
    jobs = _unique([*prepared.get('jobs', []), *prepared.get('diagnostic_jobs', [])], 'id', 'complete jobs')
    qid = plan['query_id']
    if qid not in queries: raise ValueError('Plan has no original workload query')
    uses = selected_uses(enumeration, plan)
    grouped = {}
    for index, use in uses:
        grouped.setdefault(owner_of(use), []).append(use)
        if len(use.get('candidate_ids', [])) != len(use.get('definitions', [])):
            raise ValueError('Usage definition/candidate arity differs')
        for cid, definition in zip(use['candidate_ids'], use['definitions']):
            if cid not in candidates or candidates[cid]['definition_key'] != definition:
                raise ValueError('Usage does not reference its actual generated definition')
    sources = query_source_closure(queries, qid)
    if not set(grouped) <= {qid, *sources}:
        raise ValueError('Usage belongs to a different request pipeline')
    explicit = {cid for _, use in uses for cid in use['candidate_ids']}
    required = _closure(explicit, candidates)
    if set(plan.get('requires', [])) != required:
        raise ValueError('Complete plan dependency closure differs from its Usage atoms')
    if not explicit <= set(accesses): raise ValueError('Missing native access layout')
    components = plan.get('evidence', {}).get('components', [])
    if not components or len({c.get('owner') for c in components}) != len(components):
        raise ValueError('Missing or duplicate complete request components')
    supplied = {component.get('owner'): component for component in components}
    rendered = {}
    eliminated_sources = []
    if any(source in grouped for source in sources):
        handoff = materialized_source_consumer(enumeration, queries[qid], grouped,
                                               candidates, accesses, sources)
        if set(handoff.get('requires', [])) != explicit:
            raise ValueError('Producer handoff did not consume every requested automatic view')
        rendered[qid] = handoff
        eliminated_sources = sources
    else:
        # Local consumer changes cannot silently discard an online producer.
        if sources:
            raise ValueError('Retained online producer replay needs a full request handoff witness')
        if qid not in grouped: raise ValueError('No changed workload component')
        rendered[qid] = render_query(queries[qid]['cypher'], grouped[qid], accesses,
                                    candidates, stage_count=len(query_stages(queries[qid]['cypher'])) or None,
                                    output_columns=baseline_output_columns(prepared, queries[qid]))
    if set(supplied) != set(rendered):
        raise ValueError('Complete request component coverage differs from replay')
    verified = []
    for owner, result in rendered.items():
        if result.get('status', 'rewritten') != 'rewritten':
            raise ValueError('Automatic renderer rejected Usage: ' + result.get('reason', 'unknown'))
        job_id = supplied[owner].get('job_id')
        if job_id not in jobs: raise ValueError('Missing complete rewritten component job')
        job = jobs[job_id]
        actual = normalize_read(result['cypher'], job.get('execution_boundary_rule'))
        if signature(actual) != signature(job['cypher']):
            raise ValueError('Complete component text is not the automatic renderer output: ' + job_id)
        if job.get('parameter_types', {}) != queries[owner].get('parameter_types', {}):
            raise ValueError('Rewritten component parameter types differ from original query')
        verified.append({'owner': owner, 'job_id': job_id,
                         'original_query_sha256': text_fingerprint(queries[owner]['cypher']),
                         'cypher_sha256': text_fingerprint(job['cypher']),
                         'replayed_evidence': result.get('evidence', {}),
                         'execution_boundary_rule': job.get('execution_boundary_rule'),
                         'parameter_types': job.get('parameter_types', {})})
    return {'status': 'replayed_from_original_query', 'plan_id': plan['id'], 'query_id': qid,
            'use_indices': [index for index, _ in uses], 'requires': sorted(required),
            'components': verified, 'eliminated_online_sources': eliminated_sources,
            'manual_text_used_by_generator': False,
            'scope': 'Automatic rewrite rules under the enumerator declared contracts; not a measurement certificate'}


NAME = r'(?:`(?:[^`]|``)+`|[A-Za-z_][A-Za-z_0-9]*)'
EDGE = re.compile(r'(?=\(\s*(' + NAME + r')?([^)]*)\)\s*(<-|-)\s*\[([^\]]*)\]\s*(->|-)\s*\(\s*(' + NAME + r')?([^)]*)\))')


def manual_read_obligations(policy, catalog):
    """List distinct typed binding/property reads and each derived-edge match.

    This is a conservative surface audit, not a Cypher equivalence parser. An
    unresolved binding is retained as a missing obligation rather than guessed.
    """
    units = _unique(catalog['candidates'], 'id', 'manual units')
    required = policy.get('read_requires', [])
    if len(set(required)) != len(required) or not set(required) <= set(units):
        raise ValueError('Invalid manual read requirements')
    query = policy['selected']['cypher']
    presence = {uid: validated_presence_property(units[uid]) for uid in required}
    properties = {}
    for uid in required:
        names = set(units[uid].get('properties', []))
        # Derived FILL R() data fields are declared by CREATE REL TABLE, not
        # by the property-update target list. Reading R.value must still prove
        # that the automatic usage consumes the corresponding output column.
        for statement in units[uid].get('schema_statements', []):
            ts = tokens(statement)
            if len(ts) < 3 or [t['text'].upper() for t in ts[:3]] != ['CREATE', 'REL', 'TABLE']: continue
            for index, token in enumerate(ts[:-1]):
                if token['depth'] == 1 and ts[index + 1]['text'].upper() in {
                        'INT64', 'INT32', 'INT16', 'INT8', 'UINT64', 'UINT32', 'DOUBLE', 'FLOAT',
                        'STRING', 'BOOL', 'BOOLEAN', 'DATE', 'TIMESTAMP', 'INTERVAL'}:
                    names.add(decode(token['text']))
        properties[uid] = names
    edges, graph_bindings = [], {}
    for match in EDGE.finditer(query):
        left, left_body, arrow1, body, arrow2, right, right_body = match.groups()
        names = re.findall(r'[:|]\s*(' + NAME + ')', body)
        labels = [decode(name) for name in names]
        binding = re.match(r'\s*(' + NAME + ')\s*(?=:|$)', body)
        start, end = decode(left) if left else None, decode(right) if right else None
        if arrow1 == '<-': start, end = end, start
        domains = [[decode(name) for name in re.findall(r':\s*(' + NAME + ')', value.split('{', 1)[0])]
                   for value in (left_body, right_body)]
        if arrow1 == '<-': domains.reverse()
        edge = {'keys': [start, end], 'key_domains': domains, 'types': labels,
                'directed': arrow1 == '<-' or arrow2 == '->', 'position': match.start()}
        edges.append(edge)
        if binding: graph_bindings[decode(binding[1])] = edge
    labels = {}
    for binding, body in re.findall(r'\(\s*(' + NAME + r')\s*((?::\s*' + NAME + r'\s*)+)', query):
        labels.setdefault(decode(binding), set()).update(decode(x) for x in re.findall(r':\s*(' + NAME + ')', body))
    ts = tokens(query)
    output, seen = [], set()
    for index in range(len(ts) - 2):
        if ts[index + 1]['text'] != '.': continue
        binding, prop = decode(ts[index]['text']), decode(ts[index + 2]['text'])
        for uid in required:
            unit = units[uid]
            if prop not in properties[uid] or prop == presence[uid]: continue
            edge = graph_bindings.get(binding)
            domain = edge['types'] if edge else labels.get(binding, set())
            if domain and unit['table'] not in domain: continue
            key = uid, binding, prop
            if key in seen: continue
            seen.add(key)
            output.append({'manual_id': uid, 'kind': 'edge_property' if edge else 'vertex_property',
                           'binding': binding, 'property': prop,
                           'keys': edge['keys'] if edge else [binding],
                           **({'key_domains': edge['key_domains']} if edge else {}),
                           'direction_known': edge['directed'] if edge else True,
                           'binding_resolved': bool(domain), 'position': ts[index]['begin']})
    # A property constraint inside a node map is a read just like n.property.
    for match in re.finditer(r'\(\s*(' + NAME + r')\s*[^)]*\{([^}]*)\}[^)]*\)', query):
        binding = decode(match[1])
        for raw_prop in re.findall(r'(?:^|,)\s*(' + NAME + r')\s*:', match[2]):
            prop = decode(raw_prop)
            for uid in required:
                unit = units[uid]
                if (prop not in properties[uid] or prop == presence[uid] or
                        unit['table'] not in labels.get(binding, set())): continue
                key = uid, binding, prop
                if key in seen: continue
                seen.add(key)
                output.append({'manual_id': uid, 'kind': 'vertex_property', 'binding': binding,
                    'property': prop, 'keys': [binding], 'direction_known': True,
                    'binding_resolved': True, 'position': match.start()})
    for uid in required:
        unit = units[uid]
        if properties[uid]: continue
        for edge in edges:
            if unit['table'] in edge['types']:
                output.append({'manual_id': uid, 'kind': 'derived_edge', 'keys': edge['keys'],
                               'key_domains': edge['key_domains'],
                               'direction_known': edge['directed'], 'binding_resolved': True,
                               'position': edge['position']})
    represented = {row['manual_id'] for row in output}
    # Weighted path expressions implicitly read an edge property over every
    # traversed edge. A complete producer handoff must cover this whole domain.
    for uid in required:
        unit = units[uid]
        weighted = [decode(prop) for prop in re.findall(r'\bWSHORTEST\s*\(\s*(' + NAME + r')\s*\)', query, re.I)]
        used = set(weighted) & properties[uid]
        if not used or not any(unit['table'] in edge['types'] for edge in edges): continue
        output = [row for row in output if row['manual_id'] != uid]
        for prop in sorted(used):
            output.append({'manual_id': uid, 'kind': 'producer_property', 'property': prop,
                           'keys': [], 'direction_known': True, 'binding_resolved': True})
        represented.add(uid)
    for uid in required:
        if uid not in represented:
            output.append({'manual_id': uid, 'kind': 'unresolved', 'keys': [],
                           'binding_resolved': False, 'reason': 'declared_manual_read_not_located'})
    for index, row in enumerate(output):
        row['id'] = 'manual-read-' + str(index)
        marker = presence[row['manual_id']]
        if marker:
            guards = []
            for match in re.finditer(r'\(\s*(' + NAME + r')\s*[^)]*\{([^}]*)\}[^)]*\)', query):
                if decode(match[1]) != row.get('binding'): continue
                fields = re.findall(r'(?:^|,)\s*(' + NAME + r')\s*:\s*(true|false)\s*(?=,|$)', match[2], re.I)
                guards.extend(decode(prop) == marker and value.lower() == 'true' for prop, value in fields)
            row['presence_protocol'] = {'property': marker, 'build_validated': True,
                'read_guard_verified': any(guards),
                'rule': 'validated_Fill_literal_true_and_default_false_with_same_binding_true_guard'}
    return output


def automatic_reads(enumeration, plan):
    candidates = {c['id']: c for c in enumeration['candidates']}
    rows = []
    indices = plan.get('evidence', {}).get('use_indices', [])
    if (not indices or len(set(indices)) != len(indices) or
            any(type(i) is not int or not 0 <= i < len(enumeration.get('uses', [])) for i in indices)):
        raise ValueError('Invalid automatic read indices')
    for index in indices:
        use = enumeration['uses'][index]
        aliases = use.get('aliases', {})
        if use.get('scope') == 'prefix' and not use.get('reads'):
            for cid in use['candidate_ids']:
                rows.append({'use_index': index, 'read_index': 0, 'source': use['source'],
                    'candidate_id': cid, 'definition_key': candidates[cid]['definition_key'],
                    'keys': [], 'columns': list(range(len(candidates[cid]['columns']))),
                    'kind': 'producer_output' if owner_of(use) != plan['query_id'] else 'consumer_prefix',
                    'optional': False, 'recovery_rules': []})
        for read_index, (cid, read) in enumerate(zip(use['candidate_ids'], use.get('reads', []))):
            inverse = {value: aliases.get(key, key) for key, value in read.get('bindings', {}).items()}
            rows.append({'use_index': index, 'read_index': read_index, 'source': use['source'],
                         'kind': ('producer_output' if use.get('scope') == 'prefix' and
                                  owner_of(use) != plan['query_id'] else 'local_read'),
                         'candidate_id': cid, 'definition_key': candidates[cid]['definition_key'],
                         'keys': [inverse.get(key) for key in candidates[cid]['keys']],
                         'key_domains': [next(node['labels'] for node in candidates[cid]['nodes'] if node['binding'] == key)
                                         for key in candidates[cid]['keys']],
                         'columns': sorted(set(read.get('columns', {}).values())),
                         'optional': read.get('optional', False),
                         'recovery_rules': [r['rule'] for r in use.get('recoveries', [])
                                            if read_index in r.get('reads', [])]})
    return rows


def extend_distinct_counterparts(definitions, candidates):
    """Expose bag/set counterparts with an explicit uniqueness obligation.

    A DISTINCT difference alone is never erased as a proof. The complete
    candidate sources, keys, columns and carriers must otherwise be identical,
    and the added condition must be discharged independently before equality
    can be claimed. This permits a usage-specific bag representation of a
    manually stored set without calling it a missing generated computation.
    """
    output = copy.deepcopy(definitions)
    by_original = {c.get('enumerated_candidate_id', c['id']): c for c in candidates}
    def source_without_distinct(candidate):
        source = candidate.get('source_query', '')
        ts = tokens(source)
        drop = {i for i in range(1, len(ts)) if ts[i]['text'].upper() == 'DISTINCT'
                and ts[i - 1]['text'].upper() == 'RETURN'}
        return tuple(token['text'] for i, token in enumerate(ts) if i not in drop)
    for row in output['rows']:
        existing = {m['automatic_id'] for m in row.get('matches', [])}
        for counterpart in list(row.get('matches', [])):
            base = by_original.get(counterpart['automatic_id'])
            if base is None or base.get('storage', {}).get('kind') != 'derived_edge': continue
            expected = source_without_distinct(base)
            for oid, candidate in by_original.items():
                if oid in existing or candidate.get('keys') != base.get('keys'): continue
                if candidate.get('nodes') != base.get('nodes') or candidate.get('columns') != base.get('columns'): continue
                if candidate.get('storage') != base.get('storage'): continue
                if source_without_distinct(candidate) != expected: continue
                item = copy.deepcopy(counterpart)
                item.update(automatic_id=oid, definition_status='conditional')
                item['conditions'] = sorted(set(item.get('conditions', []) +
                    ['source_has_at_most_one_row_per_storage_key']))
                item['evidence'] = {'rule': 'identical_source_modulo_return_distinct_under_key_uniqueness',
                    'base_definition_evidence': counterpart.get('evidence', {}),
                    'base_automatic_id': counterpart['automatic_id'],
                    'automatic_source_sha256': text_fingerprint(candidate['source_query'])}
                item['comparison_recipe']['automatic_source_sha256'] = text_fingerprint(candidate['source_query'])
                row['matches'].append(item)
                existing.add(oid)
    return output


def match_read_obligations(obligations, reads, definitions, candidates):
    """Record explicit binding/column counterparts; never infer whole-plan equality."""
    mapping = {row['manual_id']: row for row in definitions['rows']}
    by_original = {}
    for candidate in candidates:
        by_original.setdefault(candidate.get('enumerated_candidate_id', candidate['id']), []).append(candidate['id'])
    rows = []
    for need in obligations:
        matches = []
        for definition in mapping.get(need['manual_id'], {}).get('matches', []):
            aids = by_original.get(definition['automatic_id'], [definition['automatic_id']])
            recipe = definition.get('comparison_recipe', {})
            columns = [row['automatic_column_index'] for row in recipe.get('columns', [])
                       if row.get('manual_column') == need.get('property')]
            for read in reads:
                if read['candidate_id'] not in aids or not need.get('binding_resolved'): continue
                anonymous_match = (len(need['keys']) == len(read['keys']) and
                    all(a == b or (a is None and bool(need.get('key_domains', [])[i]) and
                                   need['key_domains'][i] == read.get('key_domains', [])[i])
                        for i, (a, b) in enumerate(zip(need['keys'], read['keys']))))
                key_match = (anonymous_match or need['keys'] == read['keys'] or
                             (not need.get('direction_known') and need['keys'][::-1] == read['keys']) or
                             read.get('kind') == 'producer_output')
                if not key_match: continue
                if need['kind'].endswith('_property') and (not columns or not set(columns) <= set(read['columns'])):
                    continue
                matches.append({'use_index': read['use_index'], 'read_index': read['read_index'],
                                'candidate_id': read['candidate_id'], 'source': read['source'],
                                'definition_status': definition['definition_status'],
                                'conditions': definition.get('conditions', []),
                                'automatic_columns': columns,
                                'direction_verified': need.get('direction_known', False),
                                'comparison_recipe': recipe})
        rows.append({**need, 'matches': matches,
                     'status': 'matched_conditional_read' if matches else 'missing_corresponding_read'})
    # Separate occurrences of the same value cannot all be discharged by one
    # automatic occurrence. Distinct output columns of a multi-value read may
    # satisfy distinct manual properties; that is a supported interface.
    assigned = {}
    def assign(index, seen):
        for match in rows[index]['matches']:
            key = (match['use_index'], match['read_index'], rows[index].get('property'))
            if key in seen: continue
            seen.add(key)
            if key not in assigned or assign(assigned[key], seen):
                assigned[key] = index
                return True
        return False
    covered = {index for index in range(len(rows)) if assign(index, set())}
    for index, row in enumerate(rows):
        row['distinct_occurrence_matched'] = index in covered
        selected = next((key for key, value in assigned.items() if value == index), None)
        if selected:
            row['selected_match'] = next(match for match in row['matches'] if
                (match['use_index'], match['read_index'], row.get('property')) == selected)
        if index not in covered and row['matches']:
            row['status'] = 'missing_distinct_automatic_read_occurrence'
    return rows


def source_key_uniqueness(candidate, enumeration):
    """Prove a conjunctive source has at most one row for a bound key tuple.

    Follow only declared functional edges and unique recursive paths. A
    storage uniqueness flag alone does not prove the input has no duplicates.
    """
    from myscripts.audit_manual_candidate_coverage import Schema, parse_source, Unsupported
    try:
        schema_data = enumeration['input']['schema']
        if isinstance(schema_data, str):
            import yaml
            schema_data = yaml.safe_load(Path(schema_data).read_text())
        contracts = enumeration['input'].get('constraints', {})
        schema = Schema(schema_data, contracts)
        model = parse_source(candidate['source_query'], len(candidate['keys']), schema)
        if model['groups'] or any(edge['optional'] or not edge['directed'] for edge in model['edges']):
            return None
        bound, remaining, used = set(model['keys']), list(model['edges']), []
        while remaining:
            progress = False
            for edge in remaining[:]:
                source, target = edge['source'], edge['target']
                recursive = edge['bounds'] != (1, 1)
                types = set(schema.types(edge['types'], model['nodes'][source], model['nodes'][target], recursive))
                contracts_for_edge = contracts.get('recursive_paths' if recursive else 'relationships', [])
                for index, rule in enumerate(contracts_for_edge):
                    names = rule.get('relationship_types' if recursive else 'types', [])
                    if not types <= set(schema.types(names, recursive=recursive)): continue
                    if recursive:
                        if not (set(model['nodes'][source]) <= set(rule.get('source_labels', [])) and
                                set(model['nodes'][target]) <= set(rule.get('destination_labels', [])) and
                                rule.get('finite_matches') and rule.get('unique_path')): continue
                        upper = edge['bounds'][1] if edge['bounds'][1] is not None else 18446744073709551615
                        if rule.get('lower_bound', 0) > edge['bounds'][0] or rule.get('upper_bound', 0) < upper: continue
                        eligible = source in bound and (target in bound or rule.get('unique_destination'))
                    else:
                        eligible = (source in bound and target in bound and rule.get('unique_endpoints') or
                                    source in bound and rule.get('at_most_one_outgoing') or
                                    target in bound and rule.get('at_most_one_incoming'))
                    if eligible:
                        bound.update((source, target))
                        remaining.remove(edge)
                        used.append({'kind': 'recursive_paths' if recursive else 'relationships', 'index': index})
                        progress = True
                        break
            if not progress: return None
        if set(model['nodes']) != bound: return None
        return {'rule': 'bound_keys_determine_all_source_matches', 'declared_constraints': used}
    except (KeyError, ValueError, Unsupported, OSError):
        return None


def semantic_condition_evidence(obligations, reads, enumeration, accesses, *, catalog=None, replay=None):
    """Discharge supported premises without treating them as a whole-query proof."""
    candidates = {c['id']: c for c in enumeration['candidates']}
    lookup = {(r['use_index'], r['read_index']): r for r in reads}
    relations = enumeration['input'].get('constraints', {}).get('relationships', [])
    result = []
    for need in obligations:
        match = need.get('selected_match')
        if not match: continue
        read = lookup[(match['use_index'], match['read_index'])]
        for condition in match.get('conditions', []):
            evidence = None
            if condition.startswith(('at_most_one_outgoing:', 'counted_relationship_identity_has_unique_endpoints:')):
                prefix, names = condition.split(':', 1)
                key = 'at_most_one_outgoing' if prefix == 'at_most_one_outgoing' else 'unique_endpoints'
                for index, rule in enumerate(relations):
                    if rule.get(key) and set(names.split(',')) <= set(rule.get('types', [])):
                        evidence = {'rule': 'declared_relationship_constraint', 'constraint_index': index, 'property': key}
                        break
            elif condition == 'source_has_at_most_one_row_per_storage_key':
                evidence = source_key_uniqueness(candidates[match['candidate_id']], enumeration)
            elif condition.startswith('dependency_set_edges_equal_inlined_path_bags:') and catalog:
                from myscripts.audit_manual_candidate_coverage import unwrap_fill
                dependency = condition.split(':', 1)[1]
                unit = next((unit for unit in catalog['candidates'] if unit['id'] == dependency), None)
                if unit and not unit.get('properties'):
                    evidence = source_key_uniqueness({'keys': [0, 1], 'source_query': unwrap_fill(unit)}, enumeration)
                    if evidence:
                        evidence = {**evidence, 'dependency': dependency,
                                    'manual_build_sha256': text_fingerprint(unit['build_statement'])}
            elif condition == 'automatic_read_preserves_manual_missing_key_defaults_and_group_presence':
                defaults = match.get('comparison_recipe', {}).get('manual_default_values', {})
                if (defaults.get(need.get('property')) == 0 and read.get('optional') and
                        set(read.get('recovery_rules', [])) & {'R2b', 'R2partition'}):
                    evidence = {'rule': 'zero_count_default_with_replayed_optional_count_recovery',
                                'recovery_rules': read['recovery_rules']}
                protocol = need.get('presence_protocol', {})
                if (protocol.get('build_validated') and protocol.get('read_guard_verified') and
                        accesses.get(match['candidate_id'], {}).get('presence_property') and not read.get('optional')):
                    evidence = {'rule': 'both_reads_require_materialized_row_presence', 'manual_presence': protocol}
                if read.get('kind') == 'producer_output' and replay:
                    for component in replay['components']:
                        for substitution in component['replayed_evidence'].get('producer_substitutions', []):
                            if (substitution['candidate_id'] == match['candidate_id'] and
                                    substitution['domain'].get('total_carrier_domain') is True):
                                evidence = {'rule': 'same_parsed_source_and_replayed_total_carrier_domain',
                                            'domain': substitution['domain']}
            result.append({'manual_read_id': need['id'], 'condition': condition,
                           'status': 'discharged_under_declared_contracts' if evidence else 'outstanding',
                           **({'evidence': evidence} if evidence else {})})
        if not need.get('direction_known', True):
            result.append({'manual_read_id': need['id'], 'condition': 'manual_directional_case_selects_corresponding_key_orientation',
                           'status': 'outstanding'})
    return result


def audit_manual_plan_coverage(manual_policy, catalog, enumeration, prepared, definitions,
                               accesses, *, witnesses=None, query_ids=None):
    """Check supplied witnesses or find complete read-covering generated plans.

    The summary deliberately distinguishes replay and read-footprint success
    from a universal manual equivalence proof. In particular a missing reverse
    direction proof or outstanding definition condition stays visible.
    """
    policies = _unique(manual_policy['policies'], 'query_id', 'manual policies')
    definitions = extend_distinct_counterparts(definitions, enumeration['candidates'])
    original = _unique(enumeration['input']['queries'], 'id', 'original queries')
    plans = [*prepared.get('pending_plans', []), *prepared.get('unpriced_pipeline_proposals', [])]
    identifiers = set(query_ids) if query_ids is not None else set(policies)
    if not identifiers <= set(policies): raise ValueError('Requested query has no manual policy')
    by_query = {}
    for plan in plans: by_query.setdefault(plan['query_id'], []).append(plan)
    rows = []
    for qid in sorted(identifiers):
        policy = policies[qid]
        row = {'query_id': qid, 'manual_read_requires': policy.get('read_requires', []),
               'manual_query_sha256': text_fingerprint(policy['selected']['cypher']),
               'manual_required_contracts': policy.get('required_contracts', []),
               'manual_prerequisites_verified': policy.get('prerequisites_verified'),
               'generator_replay_verified': False, 'manual_read_coverage': False,
               'manual_equivalence_proved': False, 'execution_validation': 'not_supplied',
               'rewritten_full_plan_metadata_status': 'pending'}
        rows.append(row)
        if qid not in original:
            row.update(status='missing_original_query')
            continue
        row['original_query_sha256'] = text_fingerprint(original[qid]['cypher'])
        if not policy.get('read_requires'):
            # This is a genuine manual fallback, never used to satisfy an
            # indexed manual target merely because baseline has equal results.
            selected = normalize_read(policy['selected']['cypher'], manual_policy.get('execution_boundary_rule'))
            baseline = normalize_read(original[qid]['cypher'], manual_policy.get('execution_boundary_rule'))
            same = signature(selected) == signature(baseline)
            row.update(status='baseline_fallback_verified' if same else 'baseline_fallback_text_mismatch',
                       generator_replay_verified=same, manual_read_coverage=same,
                       manual_equivalence_proved=same,
                       rewritten_full_plan_metadata_status='not_applicable_baseline_fallback')
            continue
        obligations = manual_read_obligations(policy, catalog)
        allowed = set(witnesses.get(qid, [])) if witnesses and qid in witnesses else None
        choices = [plan for plan in by_query.get(qid, []) if allowed is None or plan['id'] in allowed]
        ranked = []
        for plan in choices:
            try:
                reads = automatic_reads(enumeration, plan)
                matched = match_read_obligations(obligations, reads, definitions, enumeration['candidates'])
            except (ValueError, KeyError, TypeError) as error:
                continue
            coverage = sum(item['distinct_occurrence_matched'] for item in matched)
            ranked.append((-coverage, len(plan.get('requires', [])), -len(reads), plan['id'], plan, matched))
        ranked.sort(key=lambda item: item[:4])
        failures = []
        for _, _, _, _, plan, matched in ranked:
            try:
                replay = verify_generated_plan(enumeration, prepared, plan, accesses)
            except (ValueError, KeyError, TypeError) as error:
                if len(failures) < 10: failures.append({'plan_id': plan['id'], 'reason': str(error)})
                continue
            covered = bool(matched) and all(item['distinct_occurrence_matched'] for item in matched)
            row.update(status='generated_with_conditional_read_coverage' if covered else 'generated_with_read_gaps',
                       generator_replay_verified=True, manual_read_coverage=covered,
                       selected_plan_id=plan['id'], replay=replay, read_obligations=matched,
                       automatic_read_count=len(automatic_reads(enumeration, plan)),
                       checked_plan_count=len(choices))
            conditions = semantic_condition_evidence(matched, automatic_reads(enumeration, plan), enumeration, accesses,
                                                      catalog=catalog, replay=replay)
            row['semantic_conditions'] = conditions
            row['definition_premises_discharged'] = all(c['status'] != 'outstanding' for c in conditions)
            row['manual_equivalence_obligations'] = sorted({c['condition'] for c in conditions if c['status'] == 'outstanding'} |
                {'complete_manual_query_preserves_original_bag_null_order_limit_and_parameter_semantics'})
            break
        else:
            row.update(status='missing_replayable_generated_plan', read_obligations=obligations,
                       checked_plan_count=len(choices))
        row['replay_failures'] = failures
    return {'format': 'manual_complete_plan_coverage_v1', 'queries': rows,
            'query_count': len(rows), 'indexed_manual_query_count': sum(bool(row['manual_read_requires']) for row in rows),
            'all_generator_replays_verified': bool(rows) and all(row['generator_replay_verified'] for row in rows),
            'all_manual_reads_have_counterparts': bool(rows) and all(row['manual_read_coverage'] for row in rows),
            'all_manual_equivalences_proved': bool(rows) and all(row['manual_equivalence_proved'] for row in rows),
            'manual_input_used_only_as_acceptance_oracle': True,
            'cost_comparison_used_as_semantic_proof': False,
            'scope': 'Complete automatic renderer replay plus explicit read obligations; conditional definition correspondence and finite executions are not universal equivalence proofs'}


def complete_witness_bundle(report, manual_policy, enumeration, prepared, accesses):
    """Keep independently replayable complete witnesses instead of a 90k pool."""
    plans = {p['id']: p for p in [*prepared.get('pending_plans', []),
                                 *prepared.get('unpriced_pipeline_proposals', [])]}
    selected = [copy.deepcopy(plans[row['selected_plan_id']]) for row in report['queries'] if row.get('selected_plan_id')]
    indices = sorted({index for plan in selected for index in plan['evidence']['use_indices']})
    index_map = {original: compact for compact, original in enumerate(indices)}
    candidate_ids = {cid for plan in selected for cid in plan['requires']}
    job_ids = {component['job_id'] for plan in selected for component in plan['evidence']['components']}
    uses = [copy.deepcopy(enumeration['uses'][index]) for index in indices]
    # A complete producer prefix also needs its initial mandatory carrier
    # QueryPart to replay the total-domain proof, not only its final stage.
    owners = {owner_of(use) for use in uses}
    compact_input = {key: value for key, value in enumeration['input'].items() if key != 'history_metadata'}
    compact_input['queries'] = [{key: value for key, value in query.items()
                                if key not in {'executions', 'arrival_windows'}}
                               for query in enumeration['input']['queries']]
    compact_enum = {'input': compact_input, 'candidates': [c for c in enumeration['candidates'] if c['id'] in candidate_ids],
                    'uses': uses, 'query_parts': {key: value for key, value in enumeration.get('query_parts', {}).items()
                                                if key.rsplit('/', 2)[0] in owners}}
    for plan in selected:
        plan['original_use_indices'] = plan['evidence']['use_indices']
        plan['evidence']['use_indices'] = [index_map[index] for index in plan['original_use_indices']]
    compact_prepared = {'pending_plans': selected, 'jobs': [j for j in [*prepared.get('jobs', []),
        *prepared.get('diagnostic_jobs', [])] if j['id'] in job_ids],
        'baseline_plans': prepared.get('baseline_plans', {}),
        'baseline_binding_evidence': prepared.get('baseline_binding_evidence')}
    compact_accesses = {cid: access for cid, access in accesses.items() if cid in candidate_ids}
    for plan in selected:
        verify_generated_plan(compact_enum, compact_prepared, plan, compact_accesses)
    return {'format': 'complete_manual_coverage_witnesses_v1',
            'source_enumeration_sha256': fingerprint(enumeration),
            'source_prepared_sha256': fingerprint(prepared),
            'original_use_indices': indices,
            'manual_targets': manual_policy['policies'],
            'enumeration': compact_enum, 'prepared': compact_prepared, 'accesses': compact_accesses,
            'audit': report, 'all_selected_components_replayed': True,
            'manual_text_used_by_generator': False,
            'omitted_input_fields': ['history_metadata', 'queries[].executions', 'queries[].arrival_windows'],
            'scope': 'Selected complete Usage witnesses; compact indices are explicitly mapped to original enumeration indices'}


def bind_witness_sources(bundle, **paths):
    bundle['source_files'] = {name: {'path': str(Path(path).resolve()), 'sha256': file_fingerprint(path)}
                              for name, path in paths.items()}
    return bundle


def replay_witness_bundle(bundle):
    """Fail when the frozen sources changed or any complete renderer regressed."""
    sources = bundle.get('source_files', {})
    if not {'enumeration', 'prepared', 'manual_policy', 'accesses'} <= set(sources):
        raise ValueError('Witness bundle lacks hash-bound original source files; regenerate it')
    for source in sources.values():
        if file_fingerprint(source['path']) != source['sha256']:
            raise ValueError('Witness source changed; explicitly regenerate acceptance evidence: ' + source['path'])
    original_enum = json.loads(Path(sources['enumeration']['path']).read_text())
    compact = bundle['enumeration']
    source_queries = [{key: value for key, value in query.items() if key not in {'executions', 'arrival_windows'}}
                      for query in original_enum['input']['queries']]
    if compact['input']['queries'] != source_queries:
        raise ValueError('Witness original queries differ from source enumeration')
    indices = bundle['original_use_indices']
    if compact['uses'] != [original_enum['uses'][index] for index in indices]:
        raise ValueError('Witness usages differ from the source enumeration indices')
    source_candidates = {c['id']: c for c in original_enum['candidates']}
    if any(source_candidates.get(c['id']) != c for c in compact['candidates']):
        raise ValueError('Witness candidate differs from its automatic source')
    if any(original_enum['query_parts'].get(key) != value for key, value in compact['query_parts'].items()):
        raise ValueError('Witness QueryPart proof differs from its automatic source')
    # Non-history input contracts must also remain exactly the generator's.
    source_input = {key: value for key, value in original_enum['input'].items() if key not in {'queries', 'history_metadata'}}
    if {key: value for key, value in compact['input'].items() if key != 'queries'} != source_input:
        raise ValueError('Witness schema, constraints or generator limits changed')
    actual_manual = json.loads(Path(sources['manual_policy']['path']).read_text())
    if actual_manual['policies'] != bundle['manual_targets']:
        raise ValueError('Witness manual targets differ from the acceptance oracle')
    actual_accesses = json.loads(Path(sources['accesses']['path']).read_text())
    if any(actual_accesses.get(key) != value for key, value in bundle['accesses'].items()):
        raise ValueError('Witness native access differs from source realization')
    verified = [verify_generated_plan(compact, bundle['prepared'], plan, bundle['accesses'])
                for plan in bundle['prepared']['pending_plans']]
    targets = {p['query_id']: p for p in bundle['manual_targets']}
    indexed = {qid for qid, policy in targets.items() if policy.get('read_requires')}
    if {row['query_id'] for row in verified} != indexed:
        raise ValueError('Witness bundle lacks a complete plan for an indexed manual target')
    originals = {q['id']: q for q in source_queries}
    for qid in set(targets) - indexed:
        rule = actual_manual.get('execution_boundary_rule')
        if signature(normalize_read(targets[qid]['selected']['cypher'], rule)) != signature(normalize_read(originals[qid]['cypher'], rule)):
            raise ValueError('Manual baseline fallback is not its original query')
    return {'status': 'passed', 'original_query_count': len(source_queries),
            'manual_query_count': len(targets), 'indexed_complete_plan_count': len(verified),
            'baseline_fallback_count': len(targets) - len(indexed), 'plans': verified,
            'scope': 'Hash-bound current original queries, real Usage atoms and complete renderer output replay'}


def _wire_type_descriptor(value):
    if isinstance(value, str): return bool(value)
    if not isinstance(value, dict) or len(value) != 1: return False
    if 'list_array' in value: return _wire_type_descriptor(value['list_array'])
    if 'struct_array' in value:
        return isinstance(value['struct_array'], list) and all(_wire_type_descriptor(v) for v in value['struct_array'])
    return False


def verify_fixture_batch(enumeration, accesses, manual_policy, execution_input,
                         execution_output, cases, witnesses, *, boundary_rule=None,
                         baseline_oracle=None):
    """Verify raw three-way results and re-render their automatic complete text.

    Cases explicitly map query IDs to three execution IDs. Claimed success,
    equal-row flags, and template names are ignored. This proves only the
    supplied graph/parameter instances, never all datasets or parameter values.
    """
    originals = _unique(enumeration['input']['queries'], 'id', 'original queries')
    policies = _unique(manual_policy['policies'], 'query_id', 'manual policies')
    candidates = _unique(enumeration['candidates'], 'id', 'automatic candidates')
    inputs = _unique(execution_input['queries'], 'id', 'execution input queries')
    outputs = _unique(execution_output['queries'], 'id', 'execution results')
    witnesses = _unique(witnesses, 'query_id', 'execution witnesses')
    clean_inputs, clean_outputs = {}, {}
    if baseline_oracle is not None:
        if any(token['text'].upper() == 'FILL' and token['kind'] == 'word'
               for command in baseline_oracle['input']['commands'] for token in tokens(command)):
            raise ValueError('Unindexed baseline oracle contains FILL materializations')
        clean_inputs = _unique(baseline_oracle['input']['queries'], 'id', 'unindexed input queries')
        clean_outputs = _unique(baseline_oracle['output']['queries'], 'id', 'unindexed result queries')
    rows = []
    for case in cases:
        qid = case['query_id']
        identifiers = case['queries']
        if len(identifiers) != 3 or len(set(identifiers)) != 3:
            raise ValueError('Execution case requires distinct baseline/manual/automatic IDs')
        query, policy, witness = originals[qid], policies[qid], witnesses[qid]
        results = [outputs[identifier] for identifier in identifiers]
        for result in results:
            if (result.get('ok') is not True or not isinstance(result.get('columns'), list) or
                    not isinstance(result.get('types'), list) or not isinstance(result.get('rows'), list) or
                    not result['columns'] or any(not isinstance(name, str) or not name for name in result['columns']) or
                    any(not _wire_type_descriptor(typ) for typ in result['types']) or
                    len(result['columns']) != len(result['types']) or result.get('truncated') or
                    result.get('row_count', len(result['rows'])) != len(result['rows']) or
                    any(not isinstance(row, list) or len(row) != len(result['columns']) for row in result['rows'])):
                raise ValueError('Missing, truncated or untyped execution result: ' + result['id'])
        selected = selected_uses(enumeration, {'evidence': {'use_indices': witness['use_indices']}})
        grouped = {}
        for _, use in selected: grouped.setdefault(owner_of(use), []).append(use)
        sources = query_source_closure(originals, qid)
        if sources:
            generated = materialized_source_consumer(enumeration, query, grouped, candidates, accesses, sources)
        else:
            if set(grouped) != {qid}: raise ValueError('Fixture witness belongs to a different query')
            generated = render_query(query['cypher'], grouped[qid], accesses, candidates,
                stage_count=len(query_stages(query['cypher'])) or None, output_columns=results[0]['columns'])
        if generated.get('status') != 'rewritten': raise ValueError('Fixture automatic replay failed')
        texts = [query['cypher'], policy['selected']['cypher'], generated['cypher']]
        modes = set()
        for identifier, text in zip(identifiers, texts):
            if 'parameters' in inputs[identifier]:
                if fingerprint(inputs[identifier]['parameters']) != fingerprint(case['parameters']):
                    raise ValueError('Execution runtime parameters differ from the claimed instance: ' + identifier)
                if inputs[identifier].get('parameter_types', {}) != query.get('parameter_types', {}):
                    raise ValueError('Execution runtime parameter types differ from the original contract: ' + identifier)
                expected = normalize_read(text, boundary_rule)
                modes.add('runtime_parameters')
            else:
                expected = normalize_read(bind_query_parameters(text, query, case['parameters']), boundary_rule)
                modes.add('inline_literals')
            if signature(expected) != signature(inputs[identifier]['cypher']):
                raise ValueError('Execution text does not match original/manual/replayed automatic query: ' + identifier)
        if len(modes) != 1: raise ValueError('Three execution arms use different parameter-binding modes')
        typed = [{key: result[key] for key in ('columns', 'types', 'rows')} for result in results]
        equal = len({fingerprint(value) for value in typed}) == 1
        clean_equal, clean_id = False, None
        if baseline_oracle is not None:
            clean_id = baseline_oracle.get('query_ids', {}).get(identifiers[0], identifiers[0])
            clean_input, clean_output = clean_inputs[clean_id], clean_outputs[clean_id]
            baseline_input = inputs[identifiers[0]]
            if (signature(clean_input['cypher']) != signature(baseline_input['cypher']) or
                    any(fingerprint(clean_input.get(key)) != fingerprint(baseline_input.get(key))
                        for key in ('parameters', 'parameter_types'))):
                raise ValueError('Unindexed oracle is not the same complete baseline request')
            if clean_output.get('ok') is not True or clean_output.get('truncated'):
                raise ValueError('Unindexed baseline oracle execution failed or was truncated')
            clean_equal = fingerprint({key: clean_output[key] for key in ('columns', 'types', 'rows')}) == fingerprint(typed[0])
        rows.append({'query_id': qid, 'parameters': case['parameters'], 'queries': identifiers,
            'use_indices': witness['use_indices'], 'complete_texts_replayed': True,
            'parameter_mode': next(iter(modes)),
            'parameter_types': query.get('parameter_types', {}),
            'ordered_typed_results_equal': equal, 'row_count': len(results[0]['rows']),
            'unindexed_baseline_verified': clean_equal, 'unindexed_baseline_query_id': clean_id,
            'typed_result_sha256': [fingerprint(value) for value in typed],
            'automatic_query_sha256': text_fingerprint(generated['cypher'])})
    return {'status': 'passed' if rows and all(row['ordered_typed_results_equal'] and
                (baseline_oracle is None or row['unindexed_baseline_verified']) for row in rows) else 'failed',
            'query_structures': len({row['query_id'] for row in rows}), 'parameter_cases': len(rows),
            'query_executions': 3 * len(rows), 'cases': rows,
            'execution_input_sha256': fingerprint(execution_input),
            'execution_output_sha256': fingerprint(execution_output),
            'common_match_boundary_rule': boundary_rule,
            **({'unindexed_baseline_input_sha256': fingerprint(baseline_oracle['input']),
                'unindexed_baseline_output_sha256': fingerprint(baseline_oracle['output'])} if baseline_oracle else {}),
            'scope': 'Replayed complete query texts and exact ordered typed results on these finite fixture instances only'}


def acceptance_summary(coverage, batches, *, original_query_count, declared_contracts):
    """State the finite acceptance boundary separately from universal equality.

    `batches` are results of verify_fixture_batch; their raw input/output hashes
    remain attached. A typed fixture for a different generated Usage bundle
    does not certify the selected complete-plan witness.
    """
    by_query = {}
    batch_rows = []
    needs_execution = any(target['manual_read_requires'] for target in coverage['queries'])
    all_cases_passed = (bool(batches) or not needs_execution) and all(batch.get('status') == 'passed' and bool(batch.get('cases')) and
        all(case.get('complete_texts_replayed') is True and case.get('ordered_typed_results_equal') is True
            and case.get('unindexed_baseline_verified') is True
            for case in batch['cases']) for batch in batches.values())
    for identifier, batch in batches.items():
        batch_rows.append({'id': identifier, 'status': batch['status'],
            'common_match_boundary_rule': batch.get('common_match_boundary_rule'),
            'parameter_modes': sorted({case.get('parameter_mode', 'unrecorded') for case in batch['cases']}),
            'parameter_cases': len(batch['cases']),
            'execution_input_sha256': batch['execution_input_sha256'],
            'execution_output_sha256': batch['execution_output_sha256'],
            'unindexed_baseline_input_sha256': batch.get('unindexed_baseline_input_sha256'),
            'unindexed_baseline_output_sha256': batch.get('unindexed_baseline_output_sha256')})
        for case in batch['cases']:
            by_query.setdefault(case['query_id'], []).append((identifier, case))
    rows = []
    for target in coverage['queries']:
        qid = target['query_id']
        indexed = bool(target['manual_read_requires'])
        matching = [(identifier, case) for identifier, case in by_query.get(qid, [])
                    if case.get('complete_texts_replayed') is True and case.get('ordered_typed_results_equal') is True
                    and case.get('unindexed_baseline_verified') is True
                    and case.get('use_indices') == target.get('replay', {}).get('use_indices')]
        runtime = [case for _, case in matching if case.get('parameter_mode') == 'runtime_parameters']
        row = {'query_id': qid, 'kind': 'indexed_complete_read' if indexed else 'manual_baseline_fallback',
               'complete_generation_and_read_coverage': target['generator_replay_verified'] and target['manual_read_coverage'],
               'verified_typed_fixture_instances': len(matching), 'verified_runtime_parameter_instances': len(runtime),
               'verified_unindexed_baseline_instances': len(matching),
               'has_nonempty_runtime_result_witness': any(case.get('row_count', 0) > 0 for case in runtime),
               'fixture_batches': sorted({identifier for identifier, _ in matching}),
               'rewritten_full_plan_metadata_status': target.get('rewritten_full_plan_metadata_status', 'pending')}
        row['accepted'] = row['complete_generation_and_read_coverage'] and (
            bool(runtime) and row['has_nonempty_runtime_result_witness'] if indexed else target['manual_equivalence_proved'])
        rows.append(row)
    return {'format': 'manual_complete_plan_acceptance_v1',
            'accepted': bool(rows) and all_cases_passed and all(row['accepted'] for row in rows),
            'all_supplied_execution_cases_passed': all_cases_passed,
            'manual_query_structures': len(rows), 'original_generator_queries': original_query_count,
            'indexed_complete_reads': sum(row['kind'] == 'indexed_complete_read' for row in rows),
            'baseline_fallbacks': sum(row['kind'] == 'manual_baseline_fallback' for row in rows),
            'all_generation_and_read_coverage': all(row['complete_generation_and_read_coverage'] for row in rows),
            'all_indexed_have_runtime_typed_full_query_witnesses': all(row['verified_runtime_parameter_instances'] > 0
                for row in rows if row['kind'] == 'indexed_complete_read'),
            'all_indexed_have_nonempty_runtime_results': all(row['has_nonempty_runtime_result_witness']
                for row in rows if row['kind'] == 'indexed_complete_read'),
            'all_indexed_have_unindexed_baseline_oracles': all(row['verified_unindexed_baseline_instances'] > 0
                for row in rows if row['kind'] == 'indexed_complete_read'),
            'universal_equivalence_proved': coverage['all_manual_equivalences_proved'],
            'declared_contracts': declared_contracts, 'queries': rows, 'execution_batches': batch_rows,
            'cost_status': 'unpriced_semantic_plans; missing cost does not mean missing generated plan',
            'scope': 'These frozen manual query structures under the declared contracts; indexed plans require complete renderer replay and exact typed execution on the listed runtime-parameter fixture instances; baseline fallbacks require whole-query identity. No claim covers all legal graphs or all parameter values.'}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ('manual-policy', 'manual-catalog', 'enumeration', 'prepared', 'definitions', 'accesses', 'output'):
        parser.add_argument('--' + name, type=Path)
    parser.add_argument('--replay-witnesses', type=Path)
    parser.add_argument('--query-id', action='append')
    parser.add_argument('--witness-output', type=Path)
    args = parser.parse_args()
    read = lambda path: json.load(path.open())
    if args.replay_witnesses:
        result = replay_witness_bundle(read(args.replay_witnesses))
        print(json.dumps({key: value for key, value in result.items() if key != 'plans'}, indent=2))
        return 0
    for name in ('manual_policy', 'manual_catalog', 'enumeration', 'prepared', 'definitions', 'accesses', 'output'):
        if getattr(args, name) is None: parser.error('--' + name.replace('_', '-') + ' is required for audit generation')
    manual, catalog, enumeration, prepared, definitions, accesses = map(read,
        (args.manual_policy, args.manual_catalog, args.enumeration, args.prepared, args.definitions, args.accesses))
    report = audit_manual_plan_coverage(manual, catalog, enumeration, prepared, definitions, accesses,
        query_ids=args.query_id)
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(json.dumps(report, ensure_ascii=False, indent=2) + '\n')
    if args.witness_output:
        bundle = complete_witness_bundle(report, manual, enumeration, prepared, accesses)
        bind_witness_sources(bundle, enumeration=args.enumeration, prepared=args.prepared,
                             manual_policy=args.manual_policy, accesses=args.accesses)
        args.witness_output.parent.mkdir(parents=True, exist_ok=True)
        args.witness_output.write_text(json.dumps(bundle, ensure_ascii=False, indent=2) + '\n')
    print(json.dumps({key: value for key, value in report.items() if key != 'queries'}, indent=2))
    return 0 if report['all_generator_replays_verified'] and report['all_manual_reads_have_counterparts'] else 2


if __name__ == '__main__':
    raise SystemExit(main())
