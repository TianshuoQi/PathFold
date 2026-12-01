#!/usr/bin/env python3
"""Freeze the manual deployment and explicit complete-query policies.

This is a comparison arm, never an automatic candidate generator or selector.
All catalog units stay deployed. Query parameters specialize requests only;
catalog DDL/FILL definitions and recorded semantic corrections stay fixed.
"""
from __future__ import annotations

import argparse
import copy
from fractions import Fraction
import hashlib
import json
from pathlib import Path
import re

if __package__:
    from .enumerate_bi_history import instantiate_query
    from .estimate_fixed_manual_storage import verify_catalog_sources
    from .index_pipeline_catalog import make_pipeline_catalog
    from .index_runtime_workload import bind_query_parameters, expand_execution_workload, schedule_instances
    from .manual_index_catalog import TEMPLATE_ROOT, dependency_closure, make_catalog, replace_exact, runtime_markers, signature, validated_presence_property
    from .measure_index_runtime import ordered_result
else:
    from enumerate_bi_history import instantiate_query
    from estimate_fixed_manual_storage import verify_catalog_sources
    from index_pipeline_catalog import make_pipeline_catalog
    from index_runtime_workload import bind_query_parameters, expand_execution_workload, schedule_instances
    from manual_index_catalog import TEMPLATE_ROOT, dependency_closure, make_catalog, replace_exact, runtime_markers, signature, validated_presence_property
    from measure_index_runtime import ordered_result


ORIGINAL_QUERY_FILES = {'bi3': 'pathfold.cypher', 'bi5': 'pathfold.cypher',
                        'bi6': 'pathfold_simplified.cypher', 'bi14a': 'full_param.cypher'}


def digest(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(',', ':')).encode()).hexdigest()


def original_query_policy(query, catalog, manifest, pipelines=None):
    """One fixed read strategy; original names/defaults, no normalized backend."""
    template = query.get('templates', [query['id'].split('-')[0]])[0]
    original = query['cypher']
    units = {c['id']: c for c in catalog['candidates']}
    presence = (validated_presence_property(units['M-person_country'])
                if template in ('bi10', 'bi11', 'bi13') else None)
    country_domain = ('At most one person-city-country path; the explicit presence bit rejects missing paths'
                      if presence else 'Every PERSON has exactly one person-city-country path')
    sql, requires, origin, online = original, [], 'baseline_fallback', []
    notes = []
    if template in ORIGINAL_QUERY_FILES:
        relative = template + '/' + ORIGINAL_QUERY_FILES[template]
        root = Path(catalog.get('template_root', TEMPLATE_ROOT))
        path = root / relative
        text = path.read_text()
        evidence = next((f for q in catalog['queries'] if q['template_id'] == template
                         for f in q['query_files'] if f['file'] == relative), None)
        if evidence is None or hashlib.sha256(text.encode()).hexdigest() != evidence['sha256']:
            raise ValueError('Original indexed query fingerprint changed: ' + relative)
        spec = manifest['templates'][template]
        if spec.get('structural_parameters'):
            raise ValueError('Original indexed file needs a structural-parameter adapter')
        sql, _ = instantiate_query(text, spec, {name: None for name in spec['parameter_types']}, template)
        requires = {
            'bi3': ['M-forum_tagclass_count'],
            'bi5': ['M-comment_like_count', 'M-post_like_count', 'M-comment_reply_count', 'M-post_reply_count'],
            'bi6': ['M-person_like_count'],
            'bi14a': ['M-knows_reply_fwd', 'M-knows_reply_rev', 'M-knows_like_fwd', 'M-knows_like_rev'],
        }[template]
        origin = 'original_indexed_file:' + relative
    elif template == 'bi4':
        prefix = original.split('OPTIONAL MATCH', 1)[0]
        tail = original[original.index('RETURN'):]
        tail = replace_exact(tail, 'count(DISTINCT message)',
            'sum(CASE WHEN manualCount IS NULL THEN 0 ELSE manualCount.messageCount END)')
        sql = prefix + ('WITH DISTINCT topForum,person\n'
            'OPTIONAL MATCH (topForum)-[manualCount:BI4_MESSAGE_COUNT]->(person)\n') + tail
        requires = ['M-forum_person_message_count']
        origin = 'original_baseline_with_online_top_forums_and_zero_preserving_count_lookup'
        notes = ['Each message has one creator and one root forum',
                 'Keep online top-forum selection, zero-count members and sum across selected forums']
    elif template == 'bi9':
        sql = replace_exact(original,
            'MATCH (person:PERSON)<-[:HASCREATOR]-(post:POST)<-[:REPLYOF*0..]-(reply:COMMENT:POST)',
            'MATCH (person:PERSON)<-[:HASCREATOR]-(post:POST)<-[:ROOT_POST]-(reply:COMMENT:POST)')
        requires, origin = ['M-root_post'], 'original_baseline_with_ROOT_POST_read'
    elif template == 'bi10':
        sql = replace_exact(original,
            '(expertCandidatePerson)-[:ISLOCATEDIN]->(:PLACE)-[:ISPARTOF]->(country:PLACE)',
            '(expertCandidatePerson' + (' {' + presence + ':true}' if presence else '') + ')')
        sql = replace_exact(sql, 'country.name', 'expertCandidatePerson.countryName')
        requires, origin = ['M-person_country'], 'original_baseline_with_countryName_read'
        notes = [country_domain + '; retain runtime path bounds']
    elif template == 'bi11':
        sql = original
        for variable, ordinal in (('a', 1), ('b', 2), ('c', 3)):
            pattern = r'\(' + variable + r'(?::PERSON)?\)-\[:ISLOCATEDIN\]->\(:PLACE\)-\[:ISPARTOF\]->\(country' + str(ordinal) + r':PLACE\s*\{name\s*:\s*\$country\}\)'
            sql, count = re.subn(pattern, '(' + variable + ':PERSON {countryName:$country' +
                                (',' + presence + ':true' if presence else '') + '})', sql)
            if count != 1:
                raise ValueError('Original country/time-boundary query drift: ' + query['id'])
        requires, origin = ['M-person_country'], 'original_baseline_with_three_countryName_reads'
        notes = [country_domain + '; preserve all three inclusive date intervals']
    elif template == 'bi13':
        sql = replace_exact(original,
            '(country:PLACE)<-[:ISPARTOF]-(:PLACE)<-[:ISLOCATEDIN]-(zombie:PERSON)',
            '(zombie:PERSON' + (' {' + presence + ':true}' if presence else '') + ')')
        sql = replace_exact(sql, 'country.name', 'zombie.countryName')
        requires, origin = ['M-person_country'], 'original_baseline_with_countryName_read'
        notes = [country_domain + '; preserve OPTIONAL/NULL and month arithmetic']
    elif template == 'bi17':
        sql = original
        for number in (1, 2):
            old = '(message' + str(number) + ')-[:REPLYOF*0..4294967295]->(post' + str(number) + ':POST)<-[:CONTAINEROF]-(forum' + str(number) + (':FORUM' if number == 2 else '') + ')'
            sql = replace_exact(sql, old,
                '(message' + str(number) + ')-[:ROOT_FORUM]->(forum' + str(number) + ':FORUM)')
        requires, origin = ['M-root_forum'], 'original_baseline_with_two_ROOT_FORUM_reads'
        notes = ['Unique message root/forum; preserve DISTINCT, forum inequality, missing memberships and delta interval']
    elif pipelines is not None and template in pipelines['pipelines']:
        pipeline = pipelines['pipelines'][template]
        sql = pipeline['consumers']['manual']
        original = pipeline['consumers']['baseline']
        online = [pipeline['producer']['original_update_query']]
        requires = [pipeline['manual_materialization']['target_candidate']]
        origin = 'original_consumer_with_original_manual_weight_property'
        notes = [pipeline['manual_materialization']['semantic_risk'],
                 'Require full directed weight-domain equality before admitting measured benefit']
    elif query.get('computation_source_query_ids'):
        raise ValueError('Unimplemented complete physical producer request: ' + query['id'])
    if not set(requires) <= units.keys():
        raise ValueError('Frozen original policy references missing manual units')
    # Source contracts are metadata, never runtime parameter specializations.
    notes.extend(next((q['semantic_notes'] for q in catalog.get('queries', [])
                       if q['template_id'] == template), []))
    return {'query_id': query['id'], 'template_id': template,
        'baseline': {'cypher': original, 'online_commands': online, 'ordered': ordered_result(original)},
        'selected': {'cypher': sql, 'online_commands': [], 'ordered': ordered_result(sql), 'requires': requires},
        'origin': origin, 'read_requires': requires,
        'retained_dependency_closure': dependency_closure(catalog, requires),
        'manual_semantic_corrections': {cid: units[cid]['semantic_corrections']
                                        for cid in requires if units[cid].get('semantic_corrections')},
        'semantic_check': 'requires_complete_typed_result_equality', 'required_contracts': notes,
        'pipeline_contract': 'full_request' if online else 'whole_query',
        'prerequisites_verified': False if online else None}


def prepare_frozen_manual_policy(enumeration, catalog=None, manifest=None, *,
                                 max_parameters_per_template=None, query_prefixes=(),
                                 baseline_output_columns=None,
                                 baseline_output_columns_provenance=None):
    """Freeze shared policies and the legacy inline request schedule.

    Output contracts must come from the exact execution mode/text being used.
    Binding values as literals can change legacy binder-generated wire names;
    a parameterized Connection contract cannot certify these inline requests.
    A caller supplying that contract must use the shared policies with runtime
    parameters and omit or separately requalify the inline request schedule.
    """
    catalog = catalog or make_catalog()
    integrity = verify_catalog_sources(catalog)
    root = Path(catalog.get('template_root', TEMPLATE_ROOT))
    manifest = manifest or json.loads((root / 'enumeration/manifest-with-provenance.json').read_text())
    pipelines = make_pipeline_catalog(root, manual_catalog=catalog)
    selected = sorted(c['id'] for c in catalog['candidates'])
    # Preserve the original deployment's physical build order, so its completed
    # exact-catalog snapshot can be reused without changing allocation history.
    order = dependency_closure(catalog, [c['id'] for c in catalog['candidates']])
    units = {c['id']: c for c in catalog['candidates']}
    builds, declared = {}, set()
    for cid in order:
        commands = []
        for statement in units[cid]['schema_statements']:
            if statement not in declared:
                commands.append(statement)
                declared.add(statement)
        commands.append(units[cid]['build_statement'])
        if any(runtime_markers(command) for command in commands):
            raise ValueError('Runtime parameter entered original fixed construction: ' + cid)
        builds[cid] = {'commands': commands, 'requires': list(units[cid]['build_dependencies']),
                       'definition_sha256': units[cid]['definition_sha256'],
                       'semantic_corrections': copy.deepcopy(units[cid].get('semantic_corrections', []))}
    policies = {q['id']: original_query_policy(q, catalog, manifest, pipelines)
                for q in enumeration['input']['queries'] if q.get('role') != 'computation_source'}
    output_corrections = {}
    if baseline_output_columns is not None:
        if not isinstance(baseline_output_columns, dict) or set(baseline_output_columns) - policies.keys():
            raise ValueError('Baseline output columns must map known business query IDs to columns')
        if __package__:
            from .rewrite_index_query import render_query
        else:
            from rewrite_index_query import render_query
        for qid, columns in baseline_output_columns.items():
            if not isinstance(columns, list) or not columns:
                raise ValueError('Expected a nonempty baseline output column list: ' + qid)
            original_manual = policies[qid]['selected']['cypher']
            restored = render_query(original_manual, [], {}, {}, output_columns=columns)
            if restored['status'] != 'rewritten':
                raise ValueError('Cannot restore manual baseline output contract: ' + qid + ': ' + restored['reason'])
            correction = {
                'rule': 'restore_actual_baseline_result_columns',
                'original_manual_cypher': original_manual,
                'original_manual_sha256': hashlib.sha256(original_manual.encode()).hexdigest(),
                'baseline_cypher_sha256': hashlib.sha256(policies[qid]['baseline']['cypher'].encode()).hexdigest(),
                'baseline_output_columns': copy.deepcopy(columns),
                'provenance': copy.deepcopy(baseline_output_columns_provenance),
                'semantic_scope': 'Final result names only; original baseline and runtime parameter expressions remain unchanged',
                'execution_validation': 'requires_complete_typed_result_equality',
            }
            policies[qid]['selected']['cypher'] = restored['cypher']
            policies[qid]['output_contract_correction'] = correction
            output_corrections[qid] = correction
    # No candidate expansion is needed for a frozen comparison. Expand only the
    # immutable business request history; all original17 build objects stay once.
    request_input = {'input': enumeration['input'], 'candidates': [], 'uses': []}
    expanded, _ = expand_execution_workload(request_input, manifest)
    instances = schedule_instances(expanded, prefixes=query_prefixes,
                                    max_parameters_per_template=max_parameters_per_template)
    scheduling = {'query_prefixes': list(query_prefixes),
                  'max_parameters_per_template': max_parameters_per_template,
                  'policy': 'Deterministic parameter hashes; all original17 build units stay fixed; no missing cost extrapolation'}
    arrival = enumeration['input'].get('history_metadata', {}).get('arrival_summary', {})
    if not {'window_count', 'window_seconds'} <= arrival.keys():
        raise ValueError('Frozen comparison requires the original full history window')
    window = Fraction(str(arrival['window_count'])) * Fraction(str(arrival['window_seconds']))
    if window <= 0:
        raise ValueError('History observation window must be positive')
    requests = []
    for instance in instances:
        qid = instance['shared_query_id']
        shared = policies[qid]
        record = {'id': instance['id'], 'shared_query_id': qid, 'template_id': instance['template_id'],
            'parameters': copy.deepcopy(instance['parameters']), 'parameter_sha256': instance['parameter_sha256'],
            'weight': str(Fraction(instance['executions'][0]['count']) / window),
            'semantic_check': shared['semantic_check'], 'required_contracts': shared['required_contracts'],
            'pipeline_contract': shared['pipeline_contract'], 'prerequisites_verified': shared['prerequisites_verified']}
        for arm in ('baseline', 'selected'):
            record[arm] = copy.deepcopy(shared[arm])
            record[arm]['cypher'] = bind_query_parameters(shared[arm]['cypher'], instance['parameter_spec'], instance['parameters'])
            if runtime_markers(record[arm]['cypher']):
                raise ValueError('Unbound request parameter: ' + record['id'])
        requests.append(record)
    source_templates = {p['template_id'] for p in policies.values() if p['pipeline_contract'] == 'full_request'}
    schema_commands = [pipelines['pipelines'][t]['producer']['baseline_build']['ddl'] for t in sorted(source_templates)]
    return {'format': 'frozen_original_manual_policy_v1', 'physical_backend': 'native_original',
        'selected': selected, 'builds': builds, 'build_order': order,
        'baseline_schema_commands': schema_commands, 'selected_schema_commands': [],
        'policies': list(policies.values()), 'requests': requests,
        'weight_unit': 'queries/second', 'history_window_seconds': str(window),
        'objective_policy': 'query_only', 'subset_selection_performed': False,
        'automatic_candidate_inputs_used': False, 'source_integrity': integrity,
        'manual_output_contract_corrections': output_corrections,
        'catalog_sha256': digest(catalog), 'manifest_sha256': digest(manifest),
        'enumeration_sha256': digest(enumeration),
        'model_source_sha256': hashlib.sha256(Path(__file__).read_bytes()).hexdigest(),
        'coverage': {'fixed_build_units': len(selected), 'business_variants': len(policies),
            'requested_parameter_instances': len(requests), 'scheduling': scheduling,
            'original_training_parameter_instances': expanded['execution_expansion']['parameter_instances'],
            'original_arrivals': expanded['execution_expansion']['arrivals'],
            'requested_arrivals_per_second': str(sum((Fraction(r['weight']) for r in requests), Fraction())),
            'unmeasured_costs_imputed': False},
        'validation': {'executed': False, 'requires_complete_typed_result_equality': True,
            'requires_full_pipeline_weight_validation': sorted(source_templates),
            'assumes_original_static_defaults': not any(u.get('semantic_corrections') for u in units.values()),
            'note': 'Static source files remain unchanged. New catalogs record any semantic corrections to their fixed builds and explicit reads; qualification remains pending, and no normalized14 deployment is substituted.'}}


def bind_declared_holdout(policy, instances, tasks, *, pool='fixed_original_manual'):
    """Preserve an external disjoint holdout schedule and its exact weights."""
    if policy['coverage']['original_training_parameter_instances'] != len(policy['requests']):
        raise ValueError('Full training parameter inventory is required to certify holdout disjointness')
    shared = {p['query_id']: p for p in policy['policies']}
    training = {digest([r['template_id'], r['parameters']]) for r in policy['requests']}
    output, seen = [], set()
    for task in tasks:
        if task['pool'] != pool:
            continue
        iid = task['instance_id']
        if iid in seen:
            raise ValueError('Duplicate fixed-manual holdout task: ' + iid)
        seen.add(iid)
        instance = instances[task['parameter_record']]
        if (instance['id'] != iid or instance['shared_query_id'] != task['shared_query_id'] or
                instance['template_id'] != task['template_id'] or instance['parameter_sha256'] != task['parameter_sha256']):
            raise ValueError('Holdout task and parameter-record identities differ')
        params, spec = instance['parameters'], instance['parameter_spec']
        if digest([spec['parameter_types'], params]) != instance['parameter_sha256']:
            raise ValueError('Holdout parameter fingerprint differs from supplied values')
        if digest([instance['template_id'], params]) in training:
            raise ValueError('Holdout parameters overlap training')
        plan = shared[instance['shared_query_id']]
        weight = Fraction(task['weight_per_second'])
        if weight <= 0:
            raise ValueError('Holdout arrival weight must be positive')
        row = {'id': iid, 'shared_query_id': instance['shared_query_id'], 'template_id': instance['template_id'],
            'parameters': copy.deepcopy(params), 'parameter_sha256': instance['parameter_sha256'],
            'weight': str(weight), 'parameter_split': 'holdout',
            'pipeline_contract': plan['pipeline_contract'], 'prerequisites_verified': plan['prerequisites_verified'],
            'semantic_check': plan['semantic_check'], 'required_contracts': plan['required_contracts']}
        for arm in ('baseline', 'selected'):
            row[arm] = copy.deepcopy(plan[arm])
            row[arm]['cypher'] = bind_query_parameters(plan[arm]['cypher'], spec, params)
            if runtime_markers(row[arm]['cypher']):
                raise ValueError('Unbound holdout request parameter')
        if signature(row['baseline']['cypher']) != signature(instance['cypher']):
            raise ValueError('Declared holdout baseline differs from frozen authoritative query: ' + iid)
        output.append(row)
    if not output:
        raise ValueError('No declared fixed-manual holdout tasks')
    result = copy.deepcopy(policy)
    result['requests'] = output
    result['coverage'].update(requested_parameter_instances=len(output),
        requested_arrivals_per_second=str(sum((Fraction(r['weight']) for r in output), Fraction())),
        parameter_split='holdout', training_overlap=0,
        scheduling={'policy': 'Exact external holdout task IDs and arrival weights; no training-prefix sample',
                    'pool': pool, 'instances_sha256': digest(instances), 'tasks_sha256': digest(tasks)})
    result['model_source_sha256'] = hashlib.sha256(Path(__file__).read_bytes()).hexdigest()
    return result


def attach_weight_audit(policy, audit, *, report_path=None):
    """Admit weight prerequisites only; each consumer still needs exact results."""
    if (audit.get('status') != 'passed' or audit.get('catalog_sha256') != policy['catalog_sha256'] or
            not all(audit.get(key) is True for key in (
                'topology_qualified', 'source_unchanged', 'manual_performance_database_unchanged', 'engine_unchanged'))):
        raise ValueError('Weight audit lacks matching complete, unchanged original deployment evidence')
    expected = audit.get('expected_edges')
    if isinstance(expected, bool) or not isinstance(expected, int) or expected <= 0:
        raise ValueError('Weight audit lacks positive complete-domain cardinality')
    pipelines = make_pipeline_catalog()['pipelines']
    templates = {p['template_id'] for p in policy['policies'] if p['pipeline_contract'] == 'full_request'}
    for template in templates:
        row = audit.get('pipelines', {}).get(template, {})
        producer = pipelines[template]['producer']
        if (row.get('status') != 'passed' or row.get('original_update_sha256') != producer['original_update_sha256'] or
                row.get('normalized_source_sha256') != producer['source_sha256'] or
                any(row.get(key) != expected for key in ('manual_export_rows', 'reference_export_rows', 'actual_set_export_rows'))):
            raise ValueError('Weight audit source/domain evidence differs: ' + template)
        for comparison in ('manual_vs_normalized_source', 'original_set_vs_normalized_source', 'manual_vs_actual_original_set'):
            result = row.get('comparisons', {}).get(comparison, {})
            if (result.get('status') != 'passed' or result.get('mismatch_count') != 0 or
                    result.get('original_edge_count') != expected or result.get('manual_edge_count') != expected):
                raise ValueError('Weight audit does not prove all three complete domains: ' + template)
    result = copy.deepcopy(policy)
    result['weight_qualification'] = {'scope': 'complete_directed_weight_domains_only',
        'report_path': str(Path(report_path).resolve()) if report_path else None,
        'report_sha256': hashlib.sha256(Path(report_path).read_bytes()).hexdigest() if report_path else digest(audit),
        'engine_digest': audit['engine_digest'], 'source': audit['source'],
        'source_snapshot_sha256': audit['source_snapshot_sha256'],
        'manual_performance_database': audit['manual_performance_database'],
        'manual_snapshot_sha256': audit['manual_snapshot_sha256'],
        'build_status_sha256': audit['build_status_sha256'],
        'expected_edges': expected, 'templates': sorted(templates),
        'consumer_result_status': 'pending_exact_typed_result_equality_per_request'}
    result['validation']['weight_domains_qualified'] = True
    for row in result['policies'] + result['requests']:
        if row['pipeline_contract'] == 'full_request':
            row['weight_prerequisites_verified'] = True
            # The complete request is qualified only after runtime equality;
            # preserve this distinction for consumers of the earlier field.
            row['prerequisites_verified'] = False
    result['model_source_sha256'] = hashlib.sha256(Path(__file__).read_bytes()).hexdigest()
    return result


def align_common_baseline(policy, reference, *, reference_path=None):
    """Share the exact no-index request sequence without changing manual reads."""
    if reference.get('selected'):
        raise ValueError('Common baseline reference must have an empty selected index set')
    by_id = {r['id']: r for r in policy['requests']}
    refs = reference['requests']
    if len(by_id) != len(policy['requests']) or {r['id'] for r in refs} != set(by_id) or len(refs) != len(by_id):
        raise ValueError('Common baseline request inventory differs')
    ordered = []
    for original in refs:
        row = copy.deepcopy(by_id[original['id']])
        if (row['shared_query_id'] != original['shared_query_id'] or
                row['template_id'] != original['template_id'] or row['parameters'] != original['parameters'] or
                Fraction(row['weight']) != Fraction(original['weight'])):
            raise ValueError('Common baseline parameter identity or weight differs')
        left, right = row['baseline'], original['baseline']
        if (signature(left['cypher']) != signature(right['cypher']) or
                [signature(c) for c in left.get('online_commands', [])] !=
                [signature(c) for c in right.get('online_commands', [])]):
            raise ValueError('Common baseline query or complete producer request differs')
        row['baseline'] = copy.deepcopy(right)
        ordered.append(row)
    result = copy.deepcopy(policy)
    result['requests'] = ordered
    result['baseline_schema_commands'] = copy.deepcopy(reference.get('baseline_schema_commands', []))
    result.setdefault('provenance', {})['common_baseline_reference'] = {
        'path': str(Path(reference_path).resolve()) if reference_path else None,
        'sha256': hashlib.sha256(Path(reference_path).read_bytes()).hexdigest() if reference_path else digest(reference),
        'scope': 'Exact common original no-index baseline jobs, ordering, weights and schema preparation only; manual selected reads and fixed17 builds unchanged',
        'request_count': len(ordered)}
    if 'weight_qualification' in result:
        result['provenance']['weight_qualification'] = copy.deepcopy(result['weight_qualification'])
    result['model_source_sha256'] = hashlib.sha256(Path(__file__).read_bytes()).hexdigest()
    return result


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--enumeration', required=True)
    parser.add_argument('--catalog')
    parser.add_argument('--manifest')
    parser.add_argument('--output', required=True)
    parser.add_argument('--max-parameters-per-template', type=int)
    parser.add_argument('--query-prefix', action='append', default=[])
    parser.add_argument('--holdout-instances')
    parser.add_argument('--holdout-tasks')
    parser.add_argument('--weight-audit')
    parser.add_argument('--baseline-policy')
    args = parser.parse_args(argv)
    read = lambda path: json.loads(Path(path).read_text())
    policy = prepare_frozen_manual_policy(read(args.enumeration), read(args.catalog) if args.catalog else None,
        read(args.manifest) if args.manifest else None, max_parameters_per_template=args.max_parameters_per_template,
        query_prefixes=args.query_prefix)
    if bool(args.holdout_instances) != bool(args.holdout_tasks):
        parser.error('Both --holdout-instances and --holdout-tasks are required')
    if args.holdout_instances:
        policy = bind_declared_holdout(policy, read(args.holdout_instances), read(args.holdout_tasks))
    if args.weight_audit:
        policy = attach_weight_audit(policy, read(args.weight_audit), report_path=args.weight_audit)
    if args.baseline_policy:
        policy = align_common_baseline(policy, read(args.baseline_policy), reference_path=args.baseline_policy)
    path = Path(args.output)
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(path.name + '.tmp')
    temporary.write_text(json.dumps(policy, indent=2, ensure_ascii=False) + '\n')
    temporary.replace(path)
    print(json.dumps({'fixed_units': len(policy['selected']), 'shared_policies': len(policy['policies']),
                      'requests': len(policy['requests']), 'output': str(path)}))
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
