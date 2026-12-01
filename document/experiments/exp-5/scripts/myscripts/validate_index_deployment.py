#!/usr/bin/env python3
"""Freeze a training policy, build only selected views, and measure deployment.

Plan choice uses training costs exclusively. Parameter holdout is the default;
fixed-workload repetition is explicit and reported separately. Validation
failures remain unknown; new timings never choose a different plan.
"""
import argparse
from fractions import Fraction
import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys

if __package__:
    from .index_runtime_batches import INDEX_REWRITE_POLICY, register_timeout_retry_policy
    from .index_source_baseline_reference import SourceBaselineReference, file_hash
    from .index_runtime_workload import expand_execution_workload, bind_query_parameters, schedule_instances
    from .index_runtime_costs import summarize_samples, query_sha256
    from .measure_index_runtime import STORAGE_BASELINE, normalize_owned_clone, NATIVE_BACKEND, materialize_native, clone_owned_database, collect_read_jobs, BACKEND, EngineGuard, dump, fingerprint, snapshot, run_batch, materialization_commands, ordered_result
else:
    from index_runtime_batches import INDEX_REWRITE_POLICY, register_timeout_retry_policy
    from index_source_baseline_reference import SourceBaselineReference, file_hash
    from index_runtime_workload import expand_execution_workload, bind_query_parameters, schedule_instances
    from index_runtime_costs import summarize_samples, query_sha256
    from measure_index_runtime import STORAGE_BASELINE, normalize_owned_clone, NATIVE_BACKEND, materialize_native, clone_owned_database, collect_read_jobs, BACKEND, EngineGuard, dump, fingerprint, snapshot, run_batch, materialization_commands, ordered_result


def freeze_policy(training_enumeration, profile, prepared, selected, *, budget_bytes=None,
                  training_instance_ids=None, expected_query_plans=None):
    """One plan per shared query, using identical observed training support.

    This deliberately conservative policy cannot hide parameter-specific failed
    samples by averaging each plan over a different easy subset of requests.
    """
    costs = profile['candidate_costs']
    selected, visiting = set(selected), set()
    def close(cid):
        if cid not in costs:
            raise ValueError('Selected candidate has no measured training cost: ' + cid)
        if cid in visiting:
            raise ValueError('Selected candidate dependency cycle')
        visiting.add(cid)
        for dependency in costs[cid].get('requires', []):
            selected.add(dependency)
            close(dependency)
        visiting.remove(cid)
    for cid in list(selected):
        close(cid)
    size = Fraction()
    for cid in selected:
        row = costs[cid].get('storage', {})
        if row.get('value') is None or row.get('unit') != 'bytes':
            raise ValueError('Unknown selected storage: ' + cid)
        size += Fraction(str(row['value']))
    budget = profile['budget_bytes'] if budget_bytes is None else budget_bytes
    if size > Fraction(str(budget)):
        raise ValueError('Selected dependency closure exceeds the declared budget')
    plans = {p['id']: p for p in prepared['pending_plans']}
    jobs = {j['id']: j for j in prepared['jobs']}
    grouped, parameter_sets, distribution = {}, {}, {}
    support = set(training_instance_ids) if training_instance_ids is not None else None
    seen_support = set()
    for query in training_enumeration['input']['queries']:
        if query.get('role') == 'computation_source':
            continue
        template = query['template_id']
        count = sum(e['count'] for e in query['executions'])
        distribution[template] = distribution.get(template, 0) + count
        parameter_sets.setdefault(template, set()).add(query['parameter_sha256'])
        if support is not None and query['id'] not in support:
            continue
        seen_support.add(query['id'])
        entry = profile['query_costs'].get(query['id'], {})
        if entry.get('baseline', {}).get('value') is not None:
            grouped.setdefault(query['shared_query_id'], []).append((query, entry, count))
        elif support is not None:
            raise ValueError('Frozen selection support has an unmeasured training baseline: ' + query['id'])
    if support is not None and seen_support != support:
        raise ValueError('Frozen selection support refers to unknown training instances')
    decisions = {}
    for shared, rows in sorted(grouped.items()):
        if len({query['shared_query_sha256'] for query, _, _ in rows}) != 1:
            raise ValueError('Shared training query identities refer to different query sources: ' + shared)
        total = sum(count for _, _, count in rows)
        baseline = sum(count * Fraction(entry['baseline']['value']) for _, entry, count in rows)
        best, best_cost = None, baseline
        eligible = set.intersection(*[{p['id'] for p in entry.get('alternatives', [])
                                      if set(p['requires']) <= selected} for _, entry, _ in rows])
        for pid in sorted(eligible):
            proposal = plans.get(pid)
            if not proposal or proposal['query_id'] != shared or not set(proposal['requires']) <= selected:
                continue
            requirements = {tuple(sorted(p['requires'])) for _, entry, _ in rows
                            for p in entry['alternatives'] if p['id'] == pid}
            if requirements != {tuple(sorted(proposal['requires']))}:
                raise ValueError('The same shared plan changes physical requirements or differs from its prepared query: ' + pid)
            components = proposal['evidence']['components']
            if len(components) != 1 or components[0].get('owner') != shared or 'job_id' not in components[0]:
                continue
            value = sum(count * Fraction(next(p['cost']['value'] for p in entry['alternatives'] if p['id'] == pid))
                        for _, entry, count in rows)
            if value < best_cost:
                best, best_cost = pid, value
        decisions[shared] = {'plan_id': best, 'shared_query_sha256': rows[0][0]['shared_query_sha256'],
            'training_instances': len(rows), 'training_arrivals': total,
            'training_weighted_baseline_seconds': str(baseline),
            'training_weighted_policy_seconds': str(best_cost),
            'requires': plans[best]['requires'] if best else [],
            'cypher': jobs[plans[best]['evidence']['components'][0]['job_id']]['cypher'] if best else None}
    if expected_query_plans is not None:
        expected = {row['query']: row for row in expected_query_plans}
        if len(expected) != len(expected_query_plans) or set(expected) != set(decisions):
            raise ValueError('Selection query-plan groups differ from its frozen training support')
        for shared, decision in decisions.items():
            row = expected[shared]
            if row.get('plan') != decision['plan_id']:
                raise ValueError('Deployment plan differs from the frozen selected query plan: ' + shared)
            if row.get('cost') is not None and Fraction(str(row['cost'])) != (
                    Fraction(decision['training_weighted_policy_seconds']) / decision['training_arrivals']):
                raise ValueError('Selected query-plan cost differs from frozen training costs: ' + shared)
            if row.get('baseline_cost') is not None and Fraction(str(row['baseline_cost'])) != (
                    Fraction(decision['training_weighted_baseline_seconds']) / decision['training_arrivals']):
                raise ValueError('Selected baseline cost differs from frozen training costs: ' + shared)
            if row.get('frequency') is not None and profile.get('history_window_seconds') is not None:
                if Fraction(str(row['frequency'])) != Fraction(decision['training_arrivals']) / Fraction(str(profile['history_window_seconds'])):
                    raise ValueError('Selected frequency differs from observed training arrivals: ' + shared)
    return {'format_version': 1, 'selected': sorted(selected), 'budget_bytes': budget,
        'training_storage_bytes': str(size), 'physical_access_context': profile['context']['physical_access_context'],
        'training_context': profile['context'], 'decisions': decisions,
        'training_arrivals_by_template': distribution,
        'training_parameter_hashes': {k: sorted(v) for k, v in parameter_sets.items()},
        'training_support_instance_ids': sorted(seen_support),
        'policy': 'One training-arrival-weighted plan per shared query, identical measured training instances for all compared plans; baseline otherwise',
        'holdout_plan_selection': False}


def selection_training_support(selection):
    if not isinstance(selection, dict):
        return None
    common = selection.get('comparison_common_query_ids')
    execution = selection.get('execution_policy', {})
    groups = execution.get('groups')
    if groups is not None:
        declared = {qid for row in groups.values() for qid in row['training_instances']}
        if common is not None and declared != set(common):
            raise ValueError('Comparison support differs from the selected execution-policy provenance')
        return sorted(declared)
    return common


def deployment_query(query, policy, *, validation_mode='held-out-parameters'):
    seen = query['parameter_sha256'] in policy['training_parameter_hashes'].get(query['template_id'], [])
    if validation_mode not in ('held-out-parameters', 'fixed-workload'):
        raise ValueError('Unknown deployment validation mode')
    if validation_mode == 'held-out-parameters' and seen:
        raise ValueError('Held-out parameter combination overlaps training: ' + query['id'])
    if validation_mode == 'fixed-workload' and not seen:
        raise ValueError('Fixed-workload validation requires the frozen training parameters: ' + query['id'])
    decision = policy['decisions'].get(query['shared_query_id'])
    if decision and decision['shared_query_sha256'] != query['shared_query_sha256']:
        raise ValueError('Held-out shared query source differs from frozen training policy')
    if not decision or decision['plan_id'] is None:
        return query['cypher'], None
    return bind_query_parameters(decision['cypher'], query['parameter_spec'], query['parameters']), decision['plan_id']


def deployment_weights(queries, policy, mode):
    totals = {}
    for query in queries:
        totals[query['template_id']] = totals.get(query['template_id'], 0) + sum(e['count'] for e in query['executions'])
    result = {}
    for query in queries:
        count = sum(e['count'] for e in query['executions'])
        if mode == 'observed':
            result[query['id']] = Fraction(count)
        else:
            template = query['template_id']
            if template not in policy['training_arrivals_by_template']:
                raise ValueError('Held-out template has no declared training frequency: ' + template)
            result[query['id']] = Fraction(policy['training_arrivals_by_template'][template] * count, totals[template])
    return result


def deployment_summary(queries, measurements, weights):
    original, deployed, measured_weight, total_weight = Fraction(), Fraction(), Fraction(), sum(weights.values())
    templates, missing = {}, []
    for query in queries:
        qid, template = query['id'], query['template_id']
        row = templates.setdefault(template, {'instances': 0, 'measured_instances': 0,
            'weight': Fraction(), 'measured_weight': Fraction(), 'baseline_seconds': Fraction(), 'policy_seconds': Fraction()})
        row['instances'] += 1
        row['weight'] += weights[qid]
        record = measurements.get(qid)
        if not record or record.get('status') != 'measured':
            missing.append(qid)
            continue
        baseline = Fraction(record['baseline']['seconds']) * weights[qid]
        policy = Fraction(record['policy']['seconds']) * weights[qid]
        original += baseline
        deployed += policy
        measured_weight += weights[qid]
        row['measured_instances'] += 1
        row['measured_weight'] += weights[qid]
        row['baseline_seconds'] += baseline
        row['policy_seconds'] += policy
    for row in templates.values():
        row['speedup'] = str(row['baseline_seconds'] / row['policy_seconds']) if row['policy_seconds'] else None
        for field in ('weight', 'measured_weight', 'baseline_seconds', 'policy_seconds'):
            row[field] = str(row[field])
    return {'status': 'complete' if not missing else 'partial_unknown_costs',
        'instances': len(queries), 'measured_instances': len(queries) - len(missing), 'missing_instances': missing,
        'total_weight': str(total_weight), 'measured_weight': str(measured_weight),
        'unmeasured_weight': str(total_weight - measured_weight),
        'weighted_baseline_seconds': str(original), 'weighted_policy_seconds': str(deployed),
        'weighted_speedup_on_measured_instances': str(original / deployed) if deployed else None,
        'full_workload_speedup': str(original / deployed) if deployed and not missing else None,
        'per_template': templates, 'holdout_plan_selection': False,
        'interpretation': 'Weighted isolated complete-query service time, not measured concurrent throughput; no imputation for missing measurements'}


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--backend', choices=['rows', 'native'], help='Defaults to the training physical backend')
    parser.add_argument('--training', required=True, help='Completed measure_index_runtime output directory')
    parser.add_argument('--selection', required=True, help='JSON list or selector result containing selected IDs')
    parser.add_argument('--enumeration', required=True, help='Shared held-out enumeration; candidate definitions are taken from training')
    parser.add_argument('--manifest', default='examples/cpp/query_templates/ldbc-bi/enumeration/manifest-with-provenance.json')
    parser.add_argument('--database', required=True)
    parser.add_argument('--runner', default='build/examples/cpp/benchmark_index_queries')
    parser.add_argument('--output', required=True)
    parser.add_argument('--weights', choices=['observed', 'training-template-mix'], default='training-template-mix')
    parser.add_argument('--validation-mode', choices=['held-out-parameters', 'fixed-workload'],
                        default='held-out-parameters',
                        help='Explicitly distinguish parameter holdout from independent timing of the fixed training workload')
    parser.add_argument('--max-parameters-per-template', type=int)
    parser.add_argument('--query-prefix', action='append', default=[],
                        help='Measure these query prefixes; omitted holdout weight remains explicitly unmeasured')
    parser.add_argument('--runs', type=int, default=5)
    parser.add_argument('--warmup', type=int, default=1, help='Untimed warmup executions per query; explicitly use 0 for single-shot experiments')
    parser.add_argument('--query-batch-size', type=int, default=1)
    parser.add_argument('--timeout-seconds', type=int, default=180)
    parser.add_argument('--retry-timeout-seconds', type=int,
                        help='With query-batch-size > 1, retry only timed-out reads once using this longer deadline')
    parser.add_argument('--source-baseline-reference', help='Completed collector/deployment directory supplying a verified common original-database baseline')
    parser.add_argument('--build-timeout-seconds', type=int, default=600)
    parser.add_argument('--max-rows', type=int, default=100000)
    parser.add_argument('--resume', action='store_true')
    args = parser.parse_args(argv)
    if args.runs < 1 or args.warmup < 0 or min(args.timeout_seconds, args.max_rows, args.build_timeout_seconds, args.query_batch_size) <= 0 or (args.max_parameters_per_template is not None and args.max_parameters_per_template <= 0):
        parser.error('At least 1 timed sample, nonnegative warmup count, and positive collection limits are required')
    if args.retry_timeout_seconds is not None and (args.query_batch_size <= 1 or args.retry_timeout_seconds <= args.timeout_seconds):
        parser.error('Retry requires query-batch-size > 1 and a timeout greater than --timeout-seconds')
    if args.source_baseline_reference and args.query_batch_size <= 1:
        parser.error('Source baseline references require query-batch-size > 1')
    read = lambda path: json.loads(Path(path).read_text())
    train, folder = Path(args.training).resolve(), Path(args.output).resolve()
    database, runner = Path(args.database).resolve(), Path(args.runner).resolve()
    if folder == database or database in folder.parents:
        parser.error('Deployment output must be outside the original database')
    folder.mkdir(parents=True, exist_ok=True)
    profile = read(train / 'cost-profile.json')
    if profile['context'].get('index_rewrite_policy') != INDEX_REWRITE_POLICY:
        parser.error('Training costs did not isolate explicit reads from implicit FILL rewrites')
    enum = read(train / 'execution-enumeration.json')
    selected = read(args.selection)
    policy = freeze_policy(enum, profile, read(train / 'prepared.json'), selected if isinstance(selected, list) else selected['selected'],
                           budget_bytes=selected.get('budget_bytes') if isinstance(selected, dict) else None,
                           training_instance_ids=selection_training_support(selected),
                           expected_query_plans=selected.get('query_plans') if isinstance(selected, dict) else None)
    backend = policy['physical_access_context']
    if backend not in (BACKEND, NATIVE_BACKEND):
        parser.error('Unknown training physical backend')
    if args.backend and (NATIVE_BACKEND if args.backend == 'native' else BACKEND) != backend:
        parser.error('Requested backend differs from selected training candidates')
    guard, before = EngineGuard(runner), snapshot(database)
    if guard.digest != policy['training_context']['fingerprints']['engine'] or fingerprint(before) != policy['training_context']['fingerprints']['dataset']:
        parser.error('Training and deployment engine/dataset fingerprints differ')
    retry_policy = register_timeout_retry_policy(folder, args.timeout_seconds, args.retry_timeout_seconds)
    source_reference = (SourceBaselineReference(args.source_baseline_reference, folder,
        database=database, dataset=fingerprint(before), engine=guard.digest, runs=args.runs,
        query_batch_size=args.query_batch_size, max_rows=args.max_rows,
        timeout=args.timeout_seconds, retry_policy=retry_policy, warmup=args.warmup) if args.source_baseline_reference else None)
    holdout, _ = expand_execution_workload(read(args.enumeration), read(args.manifest) if args.manifest else {})
    all_queries = schedule_instances(holdout)
    requested = schedule_instances(holdout, args.query_prefix,
                                   max_parameters_per_template=args.max_parameters_per_template)
    weights = deployment_weights(all_queries, policy, args.weights)
    # Freeze all choices and validate the declared protocol before new timings.
    jobs = {query['id']: deployment_query(query, policy, validation_mode=args.validation_mode) for query in all_queries}
    assets = ([train / 'native-builds.json'] if backend == NATIVE_BACKEND else
              [train / ('source-' + cid + '-output.json') for cid in policy['selected']])
    session = {'policy': policy, 'heldout_queries': fingerprint([(q['id'], q['cypher'], str(weights[q['id']])) for q in all_queries]),
        'index_rewrite_policy': INDEX_REWRITE_POLICY,
        'query_prefix': args.query_prefix,
        'requested': [q['id'] for q in requested], 'runs': args.runs, 'max_rows': args.max_rows,
        'timeout_seconds': args.timeout_seconds, 'build_timeout_seconds': args.build_timeout_seconds, 'weights': args.weights,
        'physical_build_inputs': {path.name: hashlib.sha256(path.read_bytes()).hexdigest() for path in assets}}
    if args.query_batch_size != 1:
        session['query_batch_size'] = args.query_batch_size
    if args.validation_mode != 'held-out-parameters':
        session['validation_mode'] = args.validation_mode
    if args.warmup != 1:
        session['warmup'] = args.warmup
    if retry_policy is not None:
        session['retry_timeout_seconds'] = args.retry_timeout_seconds
        session['timeout_retry_policy'] = retry_policy
    if source_reference is not None:
        session['source_baseline_reference'] = source_reference.identity
    session_file = folder / 'deployment-session.json'
    if session_file.exists():
        if not args.resume or read(session_file) != session:
            parser.error('Deployment session differs; use a new output directory')
    else:
        dump(session_file, session)
    frozen = folder / 'frozen-policy.json'
    dump(frozen, policy)
    def batch(db, query_jobs, stem, **kwargs):
        return run_batch(runner, db, query_jobs, folder, stem, guard=guard, resume=args.resume,
                         cache_context=fingerprint(session), timeout=args.timeout_seconds,
                         max_rows=args.max_rows, **kwargs)
    candidates = {c['id']: c for c in enum['candidates']}
    native_builds = read(train / 'native-builds.json') if backend == NATIVE_BACKEND else {}
    if profile['context'].get('storage_baseline_policy') != STORAGE_BASELINE:
        parser.error('Training storage must use the normalized index-free clone baseline')
    commands = []
    if backend == BACKEND:
        commands = []
        imports = folder / 'imports'
        imports.mkdir(exist_ok=True)
        for cid in policy['selected']:
            exported = read(train / ('source-' + cid + '-output.json'))
            if not exported.get('complete') or len(exported.get('queries', [])) != 1 or not exported['queries'][0].get('ok'):
                raise ValueError('Selected candidate lacks a complete training source export: ' + cid)
            commands.extend(materialization_commands(candidates[cid], exported['queries'][0], imports)[0])
    sandbox, state_file = folder / 'sandbox-db', folder / 'deployment-materialization.json'
    if sandbox.exists():
        if not args.resume or not state_file.is_file() or read(state_file)['snapshot'] != [list(row) for row in snapshot(sandbox)]:
            parser.error('Existing deployment sandbox lacks an unchanged completed checkpoint')
    else:
        clone_owned_database(database, sandbox, 'selected-only ' + args.validation_mode + ' evaluation')
        normalize_owned_clone(runner, sandbox, folder, guard=guard, timeout=args.build_timeout_seconds)
        if backend == NATIVE_BACKEND:
            quantities = materialize_native(runner, sandbox, native_builds, policy['selected'], folder,
                                            guard=guard, timeout=args.build_timeout_seconds)
            storage = {cid: row['value'] for cid, row in quantities.items()}
        else:
            built = run_batch(runner, sandbox, [], folder, 'materialize', commands=commands, runs=1,
                              warmup=0, timeout=args.build_timeout_seconds, guard=guard)
            if not built.get('complete') or built['process_status'] != 0:
                raise RuntimeError('Selected-only materialization failed; no deployment costs accepted')
            storage = {}
            for cid in policy['selected']:
                access = candidates[cid]['storage']
                labels = [access['row_label']] + access['key_relationship_types']
                files = [p for p in sandbox.rglob('*') if p.is_file() and any(label in p.name for label in labels)]
                if not files:
                    raise ValueError('Selected physical storage is unknown: ' + cid)
                storage[cid] = sum(p.stat().st_blocks * 512 for p in files) + 4096 * len(labels)
        dump(state_file, {'snapshot': snapshot(sandbox), 'storage_bytes': storage,
                          'total_storage_bytes': sum(storage.values()),
                          'storage_baseline_policy': STORAGE_BASELINE,
                          'storage_evidence': ('Native per-file positive allocated block growth plus explicit 4 KiB/DDL metadata allowance' if backend == NATIVE_BACKEND else 'Allocated row/reference files plus explicit 4 KiB/object metadata allowance')})
    state = read(state_file)
    if state.get('storage_baseline_policy') != STORAGE_BASELINE:
        raise ValueError('Deployment storage lacks the normalized index-free baseline')
    if state['total_storage_bytes'] > Fraction(str(policy['budget_bytes'])):
        raise ValueError('Selected-only physical allocation exceeds budget; deployment comparison is infeasible')
    context = {**profile['context'], 'id': 'deployment-' + fingerprint(session)[:20]}
    context.pop('source_baseline_reference', None)
    if source_reference is not None:
        context['source_baseline_reference'] = source_reference.identity
    context['query_batch_size'] = args.query_batch_size
    context['measurement_protocol'] = {'timed_runs': args.runs, 'warmup_runs': args.warmup}
    context['resources'] = ('One engine thread; complete held-out queries; database open excluded; batch size ' +
                            str(args.query_batch_size) + '; timed runs ' + str(args.runs) + '; warmup runs ' + str(args.warmup))
    context['fingerprints'] = {**context['fingerprints'], 'resources': fingerprint([os.uname().nodename, 1, args.runs, args.query_batch_size, INDEX_REWRITE_POLICY])}
    if args.warmup != 1:
        context['fingerprints']['resources'] = fingerprint([context['fingerprints']['resources'], {'warmup_runs': args.warmup}])
    if retry_policy is not None:
        context['timeout_retry_policy'] = retry_policy
        context['fingerprints']['resources'] = fingerprint([context['fingerprints']['resources'], retry_policy])
        context['resources'] += '; all timeouts receive one fixed longer retry'
    else:
        context.pop('timeout_retry_policy', None)
    measured = {}
    def stats(text, raw):
        if not raw.get('complete') or len(raw.get('queries', [])) != 1 or not raw['queries'][0].get('ok'):
            raise ValueError('Complete execution failed or timed out: ' + str(raw['process_status']))
        result = summarize_samples({'context_id': context['id'], 'engine_fingerprint': guard.digest,
            'physical_access_context': backend, 'query_sha256': query_sha256(text),
            'samples': raw['queries'][0]['samples']}, context)
        if 'retry_provenance' in raw:
            result['retry_provenance'] = raw['retry_provenance']
        if 'source_baseline_reference' in raw:
            result['source_baseline_reference'] = raw['source_baseline_reference']
        return result
    original_batches, catalog_batches = {}, {}
    if args.query_batch_size > 1:
        original_entries, catalog_entries = [], []
        for query in requested:
            if query.get('computation_source_query_ids'):
                continue
            qid, base = query['id'], query['cypher']
            text, plan = jobs[qid]
            base_job = {'id': 'baseline', 'cypher': base, 'ordered': ordered_result(base)}
            referenced = source_reference.lookup(qid, base_job) if source_reference else None
            if referenced is None:
                original_entries.append({'stem': 'original-' + qid, 'query': base_job})
            else:
                original_batches['original-' + qid] = referenced
            catalog_entries.append({'stem': 'control-' + qid, 'query': base_job})
            if plan is not None:
                catalog_entries.append({'stem': 'policy-' + qid,
                    'query': {'id': plan, 'cypher': text, 'ordered': ordered_result(base)}})
        def read_jobs(db, entries):
            return collect_read_jobs(runner, db, entries, folder, batch_size=args.query_batch_size,
                runs=args.runs, warmup=args.warmup, max_rows=args.max_rows, timeout=args.timeout_seconds,
                guard=guard, resume=args.resume, cache_context=fingerprint(session),
                retry_timeout_seconds=args.retry_timeout_seconds)
        original_batches.update(read_jobs(database, original_entries))
        catalog_batches = read_jobs(sandbox, catalog_entries)
    for query in requested:
        qid, base = query['id'], query['cypher']
        if query.get('computation_source_query_ids'):
            measured[qid] = {'status': 'unknown', 'reason': 'Complete online producer pipeline is not yet timed'}
            continue
        text, plan = jobs[qid]
        ordered = ordered_result(base)
        try:
            original = (original_batches['original-' + qid] if args.query_batch_size > 1 else
                        batch(database, [{'id': 'baseline', 'cypher': base, 'ordered': ordered}], 'original-' + qid, runs=args.runs, warmup=args.warmup))
            control = (catalog_batches['control-' + qid] if args.query_batch_size > 1 else
                       batch(sandbox, [{'id': 'baseline', 'cypher': base, 'ordered': ordered}], 'control-' + qid, runs=args.runs, warmup=args.warmup))
            actual = control if plan is None else (catalog_batches['policy-' + qid] if args.query_batch_size > 1 else
                batch(sandbox, [{'id': plan, 'cypher': text, 'ordered': ordered}], 'policy-' + qid, runs=args.runs, warmup=args.warmup))
            base_stats, control_stats, actual_stats = stats(base, original), stats(base, control), stats(text, actual)
            if any(base_stats[key] != row[key] for row in (control_stats, actual_stats)
                   for key in ('row_count', 'result_sha256', 'schema_sha256')):
                raise ValueError('Selected-only catalog or frozen plan changed complete query results')
            measured[qid] = {'status': 'measured', 'plan_id': plan, 'baseline': base_stats,
                             'catalog_baseline': control_stats, 'policy': actual_stats}
        except (ValueError, KeyError, TypeError) as error:
            measured[qid] = {'status': 'unknown', 'plan_id': plan, 'reason': str(error)}
        dump(folder / 'deployment-measurements.json', measured)
        report = deployment_summary(all_queries, measured, weights)
        report.update(validation_mode=args.validation_mode, selected=policy['selected'], storage_bytes=state['total_storage_bytes'],
                      budget_bytes=policy['budget_bytes'], weight_policy=args.weights,
                      policy_sha256=fingerprint(policy), physical_access_context=backend, query_batch_size=args.query_batch_size)
        if retry_policy is not None:
            report['timeout_retry_policy'] = retry_policy
        if source_reference is not None:
            report['source_baseline_reference'] = source_reference.identity
            report['source_baseline_reference_instances'] = sum(row['status'] == 'reused' for row in source_reference.records.values())
        dump(folder / 'deployment-report.json', report)
    guard.verify(full=True)
    if snapshot(database) != before:
        raise RuntimeError('Original dataset changed during deployment validation')
    if source_reference is not None:
        source_reference.verify(full=True)
    dump(folder / 'deployment-measurements.json', measured)
    report = deployment_summary(all_queries, measured, weights)
    report.update(validation_mode=args.validation_mode, selected=policy['selected'], storage_bytes=state['total_storage_bytes'],
                  budget_bytes=policy['budget_bytes'], weight_policy=args.weights,
                  policy_sha256=fingerprint(policy), physical_access_context=backend, query_batch_size=args.query_batch_size)
    if retry_policy is not None:
        report['timeout_retry_policy'] = retry_policy
    if source_reference is not None:
        report['source_baseline_reference'] = source_reference.identity
        report['source_baseline_reference_instances'] = sum(row['status'] == 'reused' for row in source_reference.records.values())
    dump(folder / 'deployment-report.json', report)
    dump(folder / 'deployment-completed.json', {'session_sha256': fingerprint(session),
        'report_sha256': file_hash(folder / 'deployment-report.json'), 'context': context,
        'database': str(database), 'dataset_after': fingerprint(before),
        'scope': 'Collector finished and verified original database and engine unchanged; report may retain unrequested/unknown workload'})
    print(json.dumps({key: report[key] for key in ('status', 'measured_instances', 'instances', 'full_workload_speedup', 'weighted_speedup_on_measured_instances')}, indent=2))
    return 0 if report['status'] == 'complete' else 2


if __name__ == '__main__':
    sys.exit(main())
