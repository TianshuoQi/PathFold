#!/usr/bin/env python3
"""Price every Hetionet plan with the common logical row-work estimator.

Use measured physical sizes and catalog cardinality statistics, never latency
samples. A complete metadata planner pass is required for all supplied plans.
"""
import argparse
import copy
from fractions import Fraction as F
import hashlib
import json
from pathlib import Path
import subprocess

from myscripts.estimate_bi_index_costs import Statistics, estimate_plan, UNIT, MODEL
from myscripts.measure_index_runtime import EngineGuard, dump
from myscripts.index_statistics_cost_model import COST_MODEL_VERSION
from myscripts.index_cost_preparation import cost_job, provenance as cost_preparation, validate as validate_cost_preparation
from .coverage import fingerprint, summarize_coverage, require_logical_batch_model


def read(path):
    return json.loads(path.read_text())


ONLINE_UPDATE_COST_CONTRACT = 'scalar_updates_without_dependent_fill_maintenance'


def supplied_cost_job_ids(queries, prepared):
    """Include original online SETs as independent jobs, never source SELECT substitutes."""
    return ({'baseline:' + qid for qid, query in queries.items()
             if not prepared.get('retained_online_version') or query.get('role') != 'computation_source'}
            | {job['id'] for job in prepared['jobs']}
            | {job['id'] for job in prepared.get('online_producer_jobs', [])})


def retained_online_cost_evidence(prepared, queries, costs):
    """Recheck the original request ledger and the estimator's maintenance gate.

    This function is also used by the final model normalizer.  Deleting an
    ``unpriced`` marker cannot manufacture a complete-request price.
    """
    fields = ('baseline_components', 'online_producer_jobs', 'retained_online_requests', 'retained_online_version')
    if not any(field in prepared for field in fields):
        return {}
    if not all(field in prepared for field in fields):
        raise ValueError('Incomplete retained-online request contract')
    from myscripts.estimate_joint_index_plans import retained_online_components, RETAINED_ONLINE_VERSION
    if prepared['retained_online_version'] != RETAINED_ONLINE_VERSION:
        raise ValueError('Unknown retained-online request contract')
    commands = {qid: record['original_commands'] for qid, record in prepared['retained_online_requests'].items()}
    baselines, jobs, records = retained_online_components(queries, commands)
    if (prepared['baseline_components'] != baselines or prepared['online_producer_jobs'] != jobs
            or prepared['retained_online_requests'] != records):
        raise ValueError('Retained online request components or original commands changed')
    original_jobs = {job['id']: job for job in jobs}
    recipe_jobs = [job for job in prepared['jobs'] if job.get('allow_property_updates') is True]
    if recipe_jobs:
        from .producer_recipes import VERSION as RECIPE_VERSION
        if prepared.get('online_producer_recipe_version') != RECIPE_VERSION:
            raise ValueError('SET alternatives lack their explicit semantic recipe contract')
        for job in recipe_jobs:
            original = original_jobs.get(job.get('online_producer_original_job_id'))
            if (original is None or not job.get('index_rewrite_recipe')
                    or not job.get('online_producer_recipe_proof')
                    or any(job.get(key) != original.get(key) for key in
                           ('cypher', 'parameter_types', 'allow_property_updates', 'online_producer_sha256'))):
                raise ValueError('SET alternative must preserve the exact original command')
    proofs, catalog_hashes = {}, set()
    for job in jobs + recipe_jobs:
        estimate = costs.get(job['id'], {})
        proof = estimate.get('online_update_cost_evidence', {})
        if (proof.get('contract') != ONLINE_UPDATE_COST_CONTRACT
                or proof.get('has_property_updates') is not True
                or proof.get('allow_property_updates') is not True
                or proof.get('no_dependent_fill_maintenance') is not True
                or proof.get('cypher_sha256') != hashlib.sha256(job['cypher'].encode()).hexdigest()
                or proof.get('cypher_sha256') != job['online_producer_sha256']
                or proof.get('executes_queries') is not False
                or proof.get('implicit_rewrite_searches') != 0
                or type(proof.get('set_property_operator_count')) is not int
                or proof['set_property_operator_count'] < 1
                or type(proof.get('set_property_local_work')) is not int
                or proof['set_property_local_work'] < 0):
            raise ValueError('Original SET lacks complete metadata pricing and a proved full-catalog maintenance gate: ' + job['id'])
        catalog_hash = proof.get('catalog_fills_sha256')
        if (not isinstance(catalog_hash, str) or len(catalog_hash) != 64
                or any(char not in '0123456789abcdef' for char in catalog_hash)):
            raise ValueError('Original SET cost lacks exact complete-catalog identity')
        catalog_hashes.add(catalog_hash)
        if job in recipe_jobs:
            if proof.get('read_prefix_proof') != job['online_producer_recipe_proof']:
                raise ValueError('SET alternative lacks independently replayed generation proof')
            if (proof['read_prefix_proof']['set_operator_count'] != proof['set_property_operator_count']
                    or proof['read_prefix_proof']['set_local_work'] != proof['set_property_local_work']):
                raise ValueError('SET recipe price omitted actual update work')
        elif proof.get('read_prefix_proof'):
            raise ValueError('Original SET baseline unexpectedly used a view recipe')
        proofs[job['id']] = copy.deepcopy(proof)
    if len(catalog_hashes) > 1:
        raise ValueError('Online SET jobs were priced against different candidate catalogs')
    if recipe_jobs and prepared.get('online_producer_recipe_generation', {}).get(
            'catalog_fills_sha256') not in catalog_hashes:
        raise ValueError('SET recipe generation and independent pricing used different candidate catalogs')
    result = {qid: {'status': 'priced_original_updates_and_consumer',
                  'contract': ONLINE_UPDATE_COST_CONTRACT,
                  'components': copy.deepcopy(components),
                  'producer_cost_evidence': {component['job_id']: proofs[component['job_id']]
                                             for component in components[:-1]},
                  'source_select_prices_used': False,
                  'original_set_commands_retained_once_per_request': True}
            for qid, components in baselines.items()}
    if recipe_jobs:
        for qid, components in baselines.items():
            original_ids = {component['job_id'] for component in components[:-1]}
            result[qid]['producer_recipe_cost_evidence'] = {
                job['id']: proofs[job['id']] for job in recipe_jobs
                if job['online_producer_original_job_id'] in original_ids}
    return result


def retained_online_plan_components(prepared, query_id, plan):
    """Retain each original command once, accepting only proved SET recipes."""
    baseline = prepared.get('baseline_components', {}).get(query_id)
    components = plan.get('evidence', {}).get('components', [])
    if baseline is None:
        return None
    if (plan.get('evidence', {}).get('retained_online_request') != prepared.get('retained_online_version')
            or plan.get('evidence', {}).get('original_set_producers_retained_once') is not True
            or len(components) != len(baseline)
            or components[-1].get('owner') != query_id or components[-1].get('role') != 'consumer'
            or plan.get('cost_scope') != 'whole_query_pipeline'):
        raise ValueError('Online plan must retain every original SET once, in order, with its complete consumer')
    jobs = {job['id']: job for job in prepared['jobs']}
    consumer = components[-1]
    if consumer != baseline[-1]:
        if (consumer['job_id'] not in jobs or jobs[consumer['job_id']].get('allow_property_updates')
                or prepared.get('job_records', {}).get(consumer['job_id'], {}).get('owner') != query_id):
            raise ValueError('Online plan lacks its complete consumer')
    changed = []
    for component, original in zip(components[:-1], baseline[:-1]):
        if component == original:
            continue
        from .producer_recipes import VERSION as RECIPE_VERSION
        job = jobs.get(component.get('job_id'), {})
        identity = dict(component, job_id=original['job_id'])
        if (identity != original or prepared.get('online_producer_recipe_version') != RECIPE_VERSION
                or plan['evidence'].get('online_producer_recipe_version') != RECIPE_VERSION
                or job.get('allow_property_updates') is not True
                or job.get('online_producer_original_job_id') != original['job_id']
                or job.get('online_producer_sha256') != original['command_sha256']
                or not job.get('online_producer_requires')
                or not set(job['online_producer_requires']) <= set(plan['requires'])
                or prepared.get('job_records', {}).get(job.get('id'), {}).get('baseline_job_id') != original['job_id']):
            raise ValueError('Changed producer must use its exact original full-SET recipe')
        changed.append(dict(owner=query_id, ordinal=original['ordinal'], command_id=original['command_id'],
            job_id=job['id'], rewrite=dict(version=RECIPE_VERSION, recipe=job['index_rewrite_recipe'],
                                         proof=job['online_producer_recipe_proof'])))
    if plan['evidence'].get('producer_rewrites', []) != changed:
        raise ValueError('Online producer recipe evidence changed or is incomplete')
    if any(rewrite.get('owner') != query_id for rewrite in plan.get('evidence', {}).get('rewrites', [])):
        raise ValueError('Read-only rewrite evidence cannot replace an online producer')
    return components


def priced_problem(enumeration, prepared, storage, costs, *, provenance=None):
    """Normalize only fully priced supplied plans; preserve search uncertainty."""
    all_queries = enumeration['input']['queries']
    query_map = {query['id']: query for query in all_queries}
    online_evidence = retained_online_cost_evidence(prepared, query_map, costs)
    queries = ([query for query in all_queries if query.get('role') != 'computation_source']
               if prepared.get('retained_online_version') else all_queries)
    candidates = enumeration['candidates']
    if len({c['id'] for c in candidates}) != len(candidates) or set(storage) != {c['id'] for c in candidates}:
        raise ValueError('Storage must cover each declared candidate exactly once')
    if prepared.get('missing_baselines') or prepared.get('unpriced_pipeline_queries'):
        raise ValueError('Incomplete complete-request baseline costs')
    if (not prepared.get('retained_online_version')
            and any(query.get('online_pipeline') or query.get('computation_source_query_ids')
                    for query in all_queries if query.get('role') != 'computation_source')):
        raise ValueError('Online requests require an explicit complete original-producer cost contract')
    expected = supplied_cost_job_ids(query_map, prepared)
    if set(costs) != expected:
        raise ValueError('Incomplete supplied plan costs')
    for identifier, estimate in costs.items():
        try:
            if isinstance(estimate.get('work'), bool) or F(str(estimate.get('work'))) < 0:
                raise ValueError
        except (ValueError, TypeError, ZeroDivisionError) as error:
            raise ValueError('Missing finite nonnegative plan cost: ' + identifier) from error
    units = {estimate.get('cost_unit', UNIT) for estimate in costs.values()}
    if len(units) != 1:
        raise ValueError('All baselines and alternatives must use the same cost unit')
    unit, = units
    counts = {q['id']: sum(F(str(e['count'])) for e in q['executions']) for q in queries}
    total = sum(counts.values())
    if len(counts) != len(queries) or any(value < 0 for value in counts.values()) or total <= 0:
        raise ValueError('Expected unique workload IDs and positive total execution count')
    coverage = summarize_coverage(enumeration, prepared, cost_coverage={
        'complete': True, 'scope': 'all_supplied_baselines_and_complete_plans',
        'baseline_count': len(queries), 'priced_job_count': len(costs),
        'priced_plan_count': len(prepared['pending_plans'])})
    problem = {'mode': 'plans', 'budget_bytes': 128000000, 'cost_unit': unit,
        'candidates': [{**{key: copy.deepcopy(c[key]) for key in ('id', 'requires', 'resources') if key in c},
            'size_bytes': storage[c['id']]['value'], 'build_cost': 0, 'maintenance_cost': 0}
            for c in candidates],
        'queries': [], 'conflicts': copy.deepcopy(enumeration.get('conflicts', [])),
        'execution_policy': {'kind': 'one_fixed_plan_per_shared_query',
            'parameter_specific_oracle_minima': False, 'costs': unit,
            'runtime_measurements_used_for_selection': False}, **coverage,
        'model_provenance': copy.deepcopy(provenance or {})}
    for key in ('resource_limits', 'resource_provenance'):
        if key in enumeration:
            problem[key] = copy.deepcopy(enumeration[key])
    if enumeration.get('native_capability_evidence'):
        gate = enumeration['native_capability_evidence']
        from .native_capabilities import validate_priced_scope
        validate_priced_scope(gate, enumeration['candidates'])
        problem['model_provenance']['native_capability_evidence'] = copy.deepcopy(gate)
        problem['execution_policy']['physical_candidate_scope'] = gate['scope']
    if online_evidence:
        if prepared.get('online_update_cost_evidence') != online_evidence:
            raise ValueError('Online complete-price evidence is missing or changed')
        problem['execution_policy'].update(original_online_producers_retained=True,
            online_property_update_cost_contract=ONLINE_UPDATE_COST_CONTRACT,
            online_pipeline_scope=('retained_original_commands_complete_set_recipes'
                if prepared.get('online_producer_recipe_version') else 'retained_original_producers_consumer_only'),
            normalized_source_select_is_request_cost=False)
        problem['model_provenance']['online_update_cost_evidence'] = copy.deepcopy(online_evidence)
    for query in queries:
        qid = query['id']
        shared_qid = query.get('shared_query_id', qid)
        plans = []
        for plan in prepared['pending_plans']:
            if plan['query_id'] != shared_qid:
                continue
            components = plan['evidence']['components']
            online_components = retained_online_plan_components(prepared, shared_qid, plan)
            if online_components is not None:
                if any(component['job_id'] not in costs for component in online_components):
                    raise ValueError('Incomplete original-SET and rewritten-consumer plan costs')
                cost = sum(costs[component['job_id']]['work'] for component in online_components)
            elif (len(components) != 1 or 'job_id' not in components[0]
                    or components[0].get('owner', shared_qid) != shared_qid
                    or plan.get('cost_scope', 'whole_query') not in ('whole_query', 'whole_query_pipeline')):
                raise ValueError('Expected a complete single-query plan')
            else:
                if components[0]['job_id'] not in costs:
                    raise ValueError('Incomplete supplied plan costs: ' + components[0]['job_id'])
                cost = costs[components[0]['job_id']]['work']
            plans.append({**{k: copy.deepcopy(plan[k]) for k in
                ('id', 'requires', 'explicit_views', 'read_use_count', 'cost_scope') if k in plan},
                'cost': cost})
        baseline_components = prepared.get('baseline_components', {}).get(shared_qid)
        baseline = (sum(costs[component['job_id']]['work'] for component in baseline_components)
                    if baseline_components is not None else costs['baseline:' + qid]['work'])
        problem['queries'].append({'id': shared_qid, 'frequency': str(counts[qid] / total),
            'baseline_cost': baseline, 'plans': plans})
    if (sum(len(q['plans']) for q in problem['queries']) != len(prepared['pending_plans'])
            or len({q['id'] for q in problem['queries']}) != len(queries)):
        raise ValueError('Each complete plan must belong to exactly one shared query')
    problem['plan_fingerprint'] = fingerprint({'queries': problem['queries'], 'prepared': prepared})
    return problem


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--root', type=Path, required=True)
    parser.add_argument('--catalog', type=Path, help='Materialized candidate catalog; defaults to root/catalog')
    parser.add_argument('--probe', type=Path, default=Path('build/examples/cpp/estimate_index_queries'))
    parser.add_argument('--cost-model', choices=['execution-work-v1', 'execution-work-v2'],
                        help='Use the production execution-work score for all complete requests')
    args = parser.parse_args(argv)
    root, probe = args.root.resolve(), args.probe.resolve()
    training = args.catalog.resolve() if args.catalog else root / 'catalog'
    folder = root / 'estimated'
    folder.mkdir(parents=True, exist_ok=True)
    enumeration = read(training / 'execution-enumeration.json')
    prepared = read(training / 'prepared.json')
    storage = read(training / 'native-storage-progress.json')
    queries = enumeration['input']['queries']
    jobs = [cost_job({'id': 'baseline:' + q['id'], 'cypher': q['cypher'],
                     'parameter_types': q.get('parameter_types', {})}, q['id']) for q in queries]
    jobs += [cost_job(job) for job in prepared['jobs']]
    if set(storage) != {c['id'] for c in enumeration['candidates']}:
        raise ValueError('Storage must cover the declared candidate universe')
    if len({job['id'] for job in jobs}) != len(jobs):
        raise ValueError('Planner job IDs must be unique')
    guard = EngineGuard(probe)
    request = {'database_path': str(training / 'sandbox-db'), 'queries': jobs,
        'checkpoint_every': 64, 'schema_output': str(folder / 'catalog-schema.yaml'),
        'stats_output': str(folder / 'catalog-statistics.json')}
    dump(folder / 'planner-input.json', request)
    with (folder / 'planner.log').open('w') as log:
        subprocess.run([str(probe), str(folder / 'planner-input.json'), str(folder / 'planner-output.json')],
                       stdout=log, stderr=subprocess.STDOUT, timeout=1800, check=True)
    guard.verify(full=True)
    raw = read(folder / 'planner-output.json')
    validate_cost_preparation(jobs, raw)
    if args.cost_model:
        raw['statistics'].setdefault('selection_statistics', {})['cost_model_version'] = args.cost_model
    dump(folder / 'cost-statistics.json', raw['statistics'])
    require_logical_batch_model(raw['statistics'])
    records = {q['id']: q for q in raw['queries']}
    if (not raw['complete'] or len(raw['queries']) != len(jobs) or len(records) != len(jobs)
            or set(records) != {j['id'] for j in jobs}):
        raise ValueError('Incomplete metadata planner pass')
    stats = Statistics(raw['statistics'])
    costs = {job['id']: estimate_plan(records[job['id']], job['cypher'], stats) for job in jobs}
    dump(folder / 'cost-estimates.json', costs)
    provenance = {'enumeration_fingerprint': fingerprint(enumeration),
        'cost_preparation': cost_preparation(),
        'prepared_fingerprint': fingerprint(prepared), 'storage_fingerprint': fingerprint(storage),
        'statistics_fingerprint': fingerprint(raw['statistics']), 'planner_engine_digest': guard.digest,
        'estimator_implementation_sha256': hashlib.sha256(
            (Path(__file__).resolve().parents[1] / 'myscripts/estimate_bi_index_costs.py').read_bytes()).hexdigest()}
    provenance['implementation_fingerprints'] = {relative: hashlib.sha256(
        (Path(__file__).resolve().parents[1] / relative).read_bytes()).hexdigest()
        for relative in ('selection/estimate.py', 'selection/coverage.py',
                         'myscripts/index_cost_preparation.py', 'myscripts/index_execution_costs.py',
                         'myscripts/index_execution_work_model.py',
                         'myscripts/index_statistics_cost_model.py')}
    problem = priced_problem(enumeration, prepared, storage, costs, provenance=provenance)
    problem.update(cost_model_version=args.cost_model or
                   (COST_MODEL_VERSION if raw['statistics'].get('selection_statistics', {}).get('version') == 1 else MODEL),
                   statistics_fingerprint=provenance['statistics_fingerprint'],
                   statistics_schema_version=raw['statistics'].get('selection_statistics', {}).get('version'))
    dump(folder / 'problem.json', problem)
    dump(folder / 'model-provenance.json', {**provenance, 'cost_unit': problem['cost_unit'],
        'cost_model_version': problem['cost_model_version'], 'coverage_summary': problem['coverage_summary'],
        'model': 'One common cost model over execution preparation plans for all baselines and alternatives',
        'cardinality_statistics': 'Exported from the already materialized full native catalog',
        'storage': 'All declared candidate physical layout costs under one additive charging rule',
        'runtime_measurements_used_for_selection': False,
        'candidates': len(problem['candidates']), 'complete_plans': sum(len(q['plans']) for q in problem['queries']),
        'planner_records': len(records), 'planner_engine_digest': guard.digest,
        'problem_sha256': hashlib.sha256((folder / 'problem.json').read_bytes()).hexdigest()})
    print(json.dumps({'status': 'complete', 'candidates': len(problem['candidates']), 'plans': len(prepared['pending_plans']), 'cost_unit': problem['cost_unit']}), flush=True)


if __name__ == '__main__':
    main()
