"""Budgeted LDBC-BI automatic/manual selection and frozen single-run policies."""
import os
import argparse
import copy
import re
from fractions import Fraction as F
from pathlib import Path
import sys

import yaml

from .history import read, save, sha
from .select import solve_budgets, digest
from .coverage import model_metadata
from myscripts.evaluate_index_candidates import evaluate_cost_profile
from myscripts.estimate_native_index_costs import known_problem
from myscripts.index_native_materialization import native_realizations
from myscripts.index_runtime_workload import bind_query_parameters
from myscripts.measure_frozen_index_policy import compile_policy, runner_job
from myscripts.measure_index_runtime import EngineGuard, snapshot, fingerprint
from myscripts.frozen_index_request_plans import prepare_frozen_pipeline_plan, instantiate_frozen_pipeline_request

ROOT = Path(__file__).resolve().parents[1]
DEFAULT_SOURCE = ROOT / 'logs/index-optimization-2026-10-31'
DEFAULT_BUDGETS = [0, 1048576, 4194304, 16777216, 67108864, 134217728, 268435456, 315432984]


def input_paths(source, database):
    full = source / 'full-pool-selection-v1'
    campaign = source / 'full-pool-benchmark-v1'
    return {
        'enumeration': source / 'manual-subset-v3/enumeration-final/result.json',
        'native': full / 'online-estimates/native-enumeration.json',
        'prepared': full / 'native-estimates/prepared.json',
        'profile': full / 'online-estimates/cost-profile.json',
        'evidence': full / 'online-estimates/request-cost-evidence.json',
        'instances': campaign / 'reuse-eta-audit/parameter-instances.json',
        'baseline_policy': campaign / 'automatic-policies/automatic-4f53cda18c2b.json',
        'manual_policy': campaign / 'manual-policy-v1/runner-policy-holdout32.json',
        'manual_shared': campaign / 'manual-policy-v1/policy-train128.json',
        'manual_costs': source / 'estimated-comparison-v1/manual-estimates/report.json',
        'manual_storage': full / 'fixed-manual-storage/fixed-original-manual-storage.json',
        'schema': database / 'graph.yaml'}


def inputs(source, database):
    paths = input_paths(source, database)
    return {k: yaml.safe_load(p.read_text()) if k == 'schema' else read(p) for k, p in paths.items()}, paths


def manual_problem(automatic, costs, storage, policy):
    if costs['unknown_manual_reads'] or costs['unknown_baselines']:
        raise ValueError('Incomplete manual whole-request costs')
    if set(policy['builds']) != set(storage['storage']):
        raise ValueError('Manual storage/build universe differs')
    auto_identity, manual_identity = model_metadata(automatic), model_metadata(costs)
    for key in ('cost_unit', 'cost_model_version', 'statistics_fingerprint'):
        if key in auto_identity or key in manual_identity:
            if auto_identity.get(key) != manual_identity.get(key):
                # Legacy reports may omit the unit but never imply a new model
                # implementation or statistics fingerprint.
                if key != 'cost_unit' or auto_identity.get(key, 'estimated_row_work') != 'estimated_row_work':
                    raise ValueError('Manual and automatic model identity differ: ' + key)
    problem = {'mode': 'plans', 'candidate_pool': 'manual', 'budget_bytes': 0,
        **manual_identity,
        'cost_unit': automatic.get('cost_unit', 'estimated_row_work'), 'candidates': [], 'queries': [], 'conflicts': [],
        'execution_policy': copy.deepcopy(automatic['execution_policy']),
        'plan_generation': {'complete': True, 'truncated': False,
            'scope': 'Original supplied manual complete-query reads plus baseline fallback; not all possible partial manual rewrites'}}
    for cid, build in sorted(policy['builds'].items()):
        problem['candidates'].append({'id': cid, 'size_bytes': storage['storage'][cid]['estimated_bytes'],
            'requires': build.get('requires', []), 'build_cost': 0, 'maintenance_cost': 0})
    for q in automatic['queries']:
        row = costs['query_costs'][q['id']]
        if F(row['baseline_cost']) != F(q['baseline_cost']) or F(row['frequency_per_second']) != F(q['frequency']):
            raise ValueError('Manual and automatic baseline/frequency differ: ' + q['id'])
        plans = []
        if row['read_requires']:
            plans.append({'id': 'manual:' + q['id'], 'cost': row['manual_read_cost'],
                'requires': row['retained_dependency_closure'], 'explicit_views': row['read_requires']})
        problem['queries'].append({'id': q['id'], 'frequency': q['frequency'],
            'baseline_cost': q['baseline_cost'], 'plans': plans})
    return problem


def choose_requests(baseline_policy, automatic, count):
    if count < 1:
        raise ValueError('At least one parameter per shared structure is required')
    groups = {}
    for request in baseline_policy['requests']:
        groups.setdefault(request['shared_query_id'], []).append(request)
    frequencies = {q['id']: F(q['frequency']) for q in automatic['queries']}
    if set(groups) != set(frequencies):
        raise ValueError('Parameter pool does not cover all shared workload structures')
    selected = []
    for sid, rows in sorted(groups.items()):
        # Parameter IDs/order are selected without consulting any latency.
        rows = sorted(rows, key=lambda r: r['id'])[:count]
        for row in rows:
            row = copy.deepcopy(row)
            row['weight'] = str(frequencies[sid]/len(rows))
            selected.append(row)
    return selected


def exclude_workload(automatic, manual, requests, selectors):
    """Exclude named templates (BI15 also matches BI15a), preserving other weights."""
    templates = {r['template_id'] for r in requests}
    excluded = set()
    for selector in selectors:
        matches = {tid for tid in templates
                   if re.fullmatch(re.escape(selector.lower()) + r'[a-z]?', tid.lower())}
        if not matches:
            raise ValueError('Unknown excluded query template: ' + selector)
        excluded.update(matches)
    retained = [r for r in requests if r['template_id'] not in excluded]
    if not retained:
        raise ValueError('Cannot exclude the entire workload')
    identifiers = {r['shared_query_id'] for r in retained}
    if identifiers & {r['shared_query_id'] for r in requests if r['template_id'] in excluded}:
        raise ValueError('A shared structure spans included and excluded templates')
    problems = []
    for problem in (automatic, manual):
        problem = copy.deepcopy(problem)
        problem['queries'] = [q for q in problem['queries'] if q['id'] in identifiers]
        if {q['id'] for q in problem['queries']} != identifiers:
            raise ValueError('Filtered model and requests cover different shared structures')
        problems.append(problem)
    return *problems, retained, sorted(excluded)


def history_provenance(enumeration, requests, duration, excluded_templates=()):
    source = enumeration.get('input', {}).get('history_metadata', {}).get('source')
    metadata = Path(source).with_suffix('.metadata.json') if source else None
    if metadata is None or not metadata.is_file():
        return {'history_kind': 'unspecified', 'frequency_mapping_verified': False}
    original = read(metadata)
    counts = {}
    for request in requests:
        tid = request['template_id']
        counts[tid] = counts.get(tid, F()) + F(request['weight']) * F(str(duration))
    expected = {k: F(v) for k, v in original['template_counts'].items()
                if k not in excluded_templates}
    if counts != expected:
        raise ValueError('Measured request weights differ from the original history')
    return {'metadata_path': str(metadata), 'metadata_sha256': sha(metadata),
        'history_kind': original.get('history_kind', 'unspecified'), 'seed': original.get('seed'),
        'original_events': original['events'], 'events': int(sum(counts.values())),
        'excluded_templates': list(excluded_templates),
        'template_counts': {k: str(v) for k, v in counts.items()},
        'measurement_request_count': len(requests), 'frequency_mapping_verified': True}


def prepare(source, database, output, parameters, budgets, runner, excluded_templates=()):
    data, paths = inputs(source, database)
    if output.exists() and any(output.iterdir()):
        raise ValueError('Use a new LDBC output directory')
    evaluated = evaluate_cost_profile(data['native'], data['profile'])
    automatic, unknown = known_problem(data['native'], data['profile'], evaluated)
    if automatic is None or unknown or len(automatic['candidates']) != len(data['enumeration']['candidates']):
        raise ValueError('Automatic full-pool model is incomplete')
    automatic.update(candidate_pool='automatic')
    automatic.setdefault('cost_unit', data['profile'].get('cost_unit', 'estimated_row_work'))
    manual = manual_problem(automatic, data['manual_costs'], data['manual_storage'], data['manual_shared'])
    requests = choose_requests(data['baseline_policy'], automatic, parameters)
    # Validate the original frequency mapping before applying an intentional exclusion.
    history_provenance(data['enumeration'], requests, data['profile']['history_window_seconds'])
    automatic, manual, requests, excluded = exclude_workload(
        automatic, manual, requests, excluded_templates)
    fixed = data['profile'].get('context', {}).get('parameter_instances')
    if fixed is not None and any(fixed.get(r['shared_query_id']) != r['parameters'] for r in requests):
        raise ValueError('Estimated parameter instances differ from the requested benchmark instances')
    provenance = history_provenance(data['enumeration'], requests,
                                   data['profile']['history_window_seconds'], excluded)
    arrivals = sum((F(r['weight']) for r in requests), F()) * F(str(data['profile']['history_window_seconds']))
    if arrivals.denominator != 1:
        raise ValueError('Retained history event count is not integral')
    resources = {'source_dataset_fingerprint': fingerprint(snapshot(database)),
                 'engine_fingerprint': EngineGuard(runner).digest}
    session = {'source': str(source), 'database': str(database), 'input_sha256': {str(p): sha(p) for p in paths.values()},
        'parameters_per_shared_structure': parameters, 'request_count': len(requests),
        'shared_structures': len(automatic['queries']), 'query_templates': len({r['template_id'] for r in requests}),
        'budgets_bytes': budgets, 'runs': 1, 'warmup': 0, 'retries': 0,
        'selection_uses_latencies': False, 'history_arrivals': int(arrivals),
        'excluded_templates': excluded,
        'history_window_seconds': data['profile']['history_window_seconds'],
        'storage_model': 'Fixed per-candidate estimated bytes; actual selected-only allocation checked after build',
        'cost_model_limitations': 'Uncalibrated row-work, including known LEFT JOIN cardinality inconsistency; never a latency prediction',
        'model_metadata': {'automatic': model_metadata(automatic), 'manual': model_metadata(manual)},
        **resources}
    save(output / 'session.json', session)
    save(output / 'automatic/problem.json', automatic)
    save(output / 'manual/problem.json', manual)
    save(output / 'requests.json', requests)
    save(output / 'history-provenance.json', provenance)
    print({'prepared': str(output), 'requests': len(requests), 'automatic_candidates': len(automatic['candidates']),
           'automatic_plans': sum(len(q['plans']) for q in automatic['queries']), 'manual_candidates': len(manual['candidates'])}, flush=True)


def select(output, methods, time_limit, max_evaluations):
    session = read(output / 'session.json')
    for pool in ('automatic', 'manual'):
        solve_budgets(read(output / pool / 'problem.json'), session['budgets_bytes'], output / pool / 'selection',
            methods=tuple(methods.split(',')), time_limit=time_limit, max_evaluations=max_evaluations)


def selected_scratch_schema(schema, physical, selected):
    """Preserve original manual DEFAULTs when a materialization owns a field."""
    pattern = r'ALTER\s+TABLE\s+`?(\w+)`?\s+ADD\s+(?:IF\s+NOT\s+EXISTS\s+)?`?(\w+)`?'
    declared = set()
    for cid in selected:
        for command in physical[cid]['commands']:
            match = re.match(pattern, command, re.I)
            if match:
                declared.add(tuple(match.groups()))
    result = []
    for command in schema:
        match = re.match(pattern, command, re.I)
        if not match or tuple(match.groups()) not in declared:
            result.append(command)
    return result


def freeze(output):
    from myscripts.index_execution_costs import normalize_read
    session = read(output / 'session.json')
    if any(sha(p) != h for p, h in session['input_sha256'].items()):
        raise ValueError('Frozen source inputs changed')
    data, _ = inputs(Path(session['source']), Path(session['database']))
    requests = read(output / 'requests.json')
    shared = {q['id']: q for q in data['native']['input']['queries']}
    primary = {n['type_name']: n['primary_keys'][0] for n in data['schema']['schema']['vertex_types'] if len(n.get('primary_keys', [])) == 1}
    native, accesses, builds, rejected = native_realizations(data['enumeration'], primary)
    # The exact physical definitions being deployed must be the priced ones.
    original = {c['id']: c for c in data['native']['candidates']}
    for candidate in native['candidates']:
        for key in ('source_query', 'definition_key', 'keys', 'columns', 'nodes', 'storage'):
            if candidate[key] != original[candidate['id']][key]:
                raise ValueError('Automatic definition changed since costing')
    plans = {p['id']: p for p in data['prepared']['pending_plans']}
    jobs = {j['id']: j for j in data['prepared']['jobs']}
    human = {r['id']: r for r in data['manual_policy']['requests']}
    schema = data['baseline_policy']['baseline_schema_commands']
    manifest, unique = [], {}
    for pool in ('automatic', 'manual'):
        problem = read(output / pool / 'problem.json')
        expected_metadata = model_metadata(problem)
        if session.get('model_metadata', {}).get(pool, expected_metadata) != expected_metadata:
            raise ValueError('Frozen model identity differs from prepared session')
        for row in read(output / pool / 'selection/selection-summary.json'):
            budget, method = row['budget_bytes'], row['method']
            decision = read(output / pool / 'selection' / str(budget) / method / 'deployment-selection.json')
            if expected_metadata and model_metadata(decision) != expected_metadata:
                raise ValueError('Frozen selection lost or changed model identity')
            chosen = {q['query']: q for q in decision['query_plans']}
            frozen_requests, pipeline_cache = [], {}
            for item in requests:
                sid = item['shared_query_id']; pick = chosen[sid]
                request = copy.deepcopy(item)
                baseline = copy.deepcopy(item['baseline'])
                if pool == 'manual':
                    alternative = copy.deepcopy(human[item['id']]['selected']) if pick['plan'] else copy.deepcopy(baseline)
                    alternative.setdefault('requires', [])
                    request['selected'] = alternative
                elif shared[sid].get('computation_source_query_ids'):
                    if sid not in pipeline_cache:
                        pipeline_cache[sid] = prepare_frozen_pipeline_plan(data['native'], query_id=sid, decision=pick,
                            selected_candidates=decision['selected'], profile=data['profile'], native_prepared=data['prepared'],
                            online_evidence=data['evidence'], accesses=accesses, source_schema=data['schema'],
                            source_root=ROOT / 'examples/cpp/query_templates/ldbc-bi')
                    instance = data['instances'][item['id']]
                    compiled = instantiate_frozen_pipeline_request(pipeline_cache[sid], shared[sid], instance['parameters'],
                        request_id=item['id'], weight=item['weight'], parameter_spec=instance['parameter_spec'])
                    if runner_job(compiled, 'baseline') != runner_job(item, 'baseline'):
                        raise ValueError('Complete online baseline differs from the common request')
                    request['selected'] = compiled['selected']
                elif pick['plan']:
                    plan = plans[pick['plan']]
                    components = plan['evidence']['components']
                    if len(components) != 1 or components[0]['owner'] != sid:
                        raise ValueError('Expected one complete ordinary query')
                    instance = data['instances'][item['id']]
                    text = bind_query_parameters(jobs[components[0]['job_id']]['cypher'], instance['parameter_spec'], instance['parameters'])
                    request['selected'] = {'cypher': text, 'online_commands': [], 'requires': plan['requires'], 'proof': plan['evidence']}
                else:
                    request['selected'] = copy.deepcopy(baseline)
                request['baseline'] = baseline
                # Model and deployment must share the same planning scope for
                # originals, indexed reads, and every baseline fallback. Online
                # producers retain their complete original command sequence.
                rule = data['profile'].get('context', {}).get('all_read_boundary_rule')
                for mode in ('baseline', 'selected'):
                    request[mode]['cypher'] = normalize_read(request[mode]['cypher'], rule)
                request['selected_plan_id'] = pick['plan']
                frozen_requests.append(request)
            physical = builds if pool == 'automatic' else data['manual_shared']['builds']
            selected_schema = schema
            if pool == 'manual':
                # A precreated scratch column makes the original manual ADD IF
                # NOT EXISTS ... DEFAULT a no-op. Let selected manual builds
                # create their shared weight fields with their own defaults.
                selected_schema = selected_scratch_schema(schema, physical, decision['selected'])
            if any(cid in rejected for cid in decision['selected']):
                raise ValueError('Selected candidate has no supported physical build')
            policy = compile_policy(decision['selected'], physical, frozen_requests, build_order=decision['build_order'],
                baseline_schema_commands=schema, selected_schema_commands=selected_schema, budget_bytes=budget,
                metadata={'pool': pool, 'method': method, 'estimated_storage_bytes': decision['size_bytes'],
                    'selection_model_metadata': model_metadata(decision),
                    'plan_universe': copy.deepcopy(decision.get('plan_universe')),
                    'plan_generation': copy.deepcopy(decision.get('plan_generation')),
                    'selection_uses_latencies': False, 'manual_subset_optimized': pool == 'manual',
                    'source_dataset_fingerprint': session['source_dataset_fingerprint'],
                    'engine_fingerprint': session['engine_fingerprint']})
            # Identical selected objects AND full bound requests may share one
            # deployment/measurement across budget and method labels.
            key = digest({'selected': sorted(policy['selected']), 'builds': policy['builds'],
                'model_metadata': model_metadata(decision),
                'build_order': policy['build_order'],
                'requests': [{'weight': r['weight'], 'baseline': runner_job(r, 'baseline'),
                              'selected': runner_job(r, 'selected')} for r in policy['requests']],
                'schema': schema, 'selected_schema': selected_schema})
            identifier = ('baseline' if not policy['selected'] else pool) + '-' + key[:12]
            if key not in unique:
                path = output / 'policies' / (identifier + '.json')
                save(path, policy)
                unique[key] = {'id': identifier, 'policy': str(path), 'minimum_budget_bytes': budget,
                    'selected_count': len(decision['selected']), 'pool': pool}
            else:
                if budget < unique[key]['minimum_budget_bytes']:
                    raise ValueError('Freeze budgets in ascending order')
            manifest.append({'pool': pool, 'method': method, 'budget_bytes': budget,
                'estimated_storage_bytes': decision['size_bytes'], 'selected_count': len(decision['selected']),
                'policy_id': unique[key]['id'], 'policy': unique[key]['policy'],
                'selection': str(output / pool / 'selection' / str(budget) / method / 'selection.json')})
    save(output / 'deployment-manifest.json', manifest)
    save(output / 'unique-policies.json', list(unique.values()))
    print({'frozen_cases': len(manifest), 'unique_policies': len(unique), 'requests_per_policy': len(requests)}, flush=True)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('stage', choices=['prepare', 'select', 'freeze', 'measure', 'audit', 'report', 'subset-audit'])
    parser.add_argument('--source', type=Path, default=DEFAULT_SOURCE)
    parser.add_argument('--database', type=Path,
                        default=Path(os.environ['PATHFOLD_DATA_DIR']) / 'bi_sf1' if 'PATHFOLD_DATA_DIR' in os.environ else None,
                        help='SF1 BI database (default: $PATHFOLD_DATA_DIR/bi_sf1)')
    parser.add_argument('--output', type=Path, required=True)
    parser.add_argument('--parameters-per-structure', type=int, default=1)
    parser.add_argument('--exclude-templates', default='', help='Comma-separated template IDs; bi15 also excludes bi15a')
    parser.add_argument('--budgets', default=','.join(map(str, DEFAULT_BUDGETS)))
    parser.add_argument('--methods', default='greedy,exact')
    parser.add_argument('--time-limit', type=float, default=600)
    parser.add_argument('--max-evaluations', type=int, default=100000)
    parser.add_argument('--runner', type=Path, default=ROOT / 'build/examples/cpp/benchmark_index_queries')
    args = parser.parse_args(argv)
    output = args.output.resolve()
    if args.stage == 'prepare':
        prepare(args.source.resolve(), args.database.resolve(), output, args.parameters_per_structure,
                [int(b) for b in args.budgets.split(',')], args.runner.resolve(),
                [t.strip() for t in args.exclude_templates.split(',') if t.strip()])
    elif args.stage == 'select':
        select(output, args.methods, args.time_limit, args.max_evaluations)
    elif args.stage == 'freeze':
        freeze(output)
    elif args.stage == 'measure':
        from .ldbc_run import run
        run(output)
    elif args.stage == 'audit':
        from .ldbc_audit import audit
        audit(output, args.runner.resolve())
    elif args.stage == 'subset-audit':
        from .ldbc_subset_audit import summarize
        summarize(output)
    else:
        from .ldbc_report import summarize
        summarize(output)
