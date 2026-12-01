#!/usr/bin/env python3
"""Estimate the full native candidate pool without a measurement allowlist.

Only temporary schema/statistics files and the metadata planner are used. Every
candidate remains in the output, including unknown costs and unsupported reads.
Logical work estimates are not seconds or an empirical speedup certificate.
"""
import argparse
import copy
from collections import deque
from concurrent.futures import ThreadPoolExecutor
from fractions import Fraction
import hashlib
import json
import math
import os
from pathlib import Path

if not __package__:
    import sys
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from selection.coverage import model_metadata, require_logical_batch_model
from myscripts.index_statistics_cost_model import COST_MODEL_VERSION
from myscripts.index_native_materialization import physical_source_enumeration
from myscripts.index_native_storage_model import maintenance_layout, storage_bytes
from myscripts.index_cost_preparation import cost_job, provenance as cost_preparation, validate as validate_cost_preparation

if __package__:
    from .estimate_bi_index_costs import (Statistics, catalog_properties, dump, estimate_plan,
        estimate_storage, key_labels, make_probe_input, run_probe, runtime_validation, type_width, UNIT)
    from .estimate_joint_index_plans import prepare_joint_jobs, price_joint_jobs, query_source_closure
    from .evaluate_index_candidates import cost_profile_template, evaluate_cost_profile, inventory
    from .index_native_cost_catalog import hypothetical_native_catalog
    from .measure_index_runtime import EngineGuard
else:
    from estimate_bi_index_costs import (Statistics, catalog_properties, dump, estimate_plan,
        estimate_storage, key_labels, make_probe_input, run_probe, runtime_validation, type_width, UNIT)
    from estimate_joint_index_plans import prepare_joint_jobs, price_joint_jobs, query_source_closure
    from evaluate_index_candidates import cost_profile_template, evaluate_cost_profile, inventory
    from index_native_cost_catalog import hypothetical_native_catalog
    from measure_index_runtime import EngineGuard


def sha(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(',', ':')).encode()).hexdigest()


def validate_source_layout(candidate, planned):
    if not planned.get('ok'):
        raise ValueError(planned.get('error', 'Candidate source planning failed'))
    columns = planned.get('columns', [])
    key_count = len(candidate['keys'])
    if len(columns) != key_count + len(candidate['columns']):
        raise ValueError('Candidate source projection arity differs from native keys/value layout')
    for actual, declared in zip(columns[key_count:], candidate['columns']):
        if actual.get('type') != declared['type']:
            raise ValueError('Candidate source value type differs from native property layout')


def estimate_native_storage(candidate, source, statistics, schema):
    """Use budget admission's complete native allocation and FILL-state model.

    Source cardinality belongs to this physical candidate. Canonical aggregate
    FILLs also persist private maintenance state, even when the public COUNT
    already supplies presence. Every statistics mode includes that state, CSR
    allocation and the same per-DDL metadata allowance used by admission.
    """
    size = estimate_storage(candidate, source, statistics)
    maintenance = maintenance_layout(candidate, schema)
    private_width = sum(type_width(column['type']) for column in maintenance['internal_columns'])
    size['bytes_per_record'] += private_width
    size['row_width_assumptions']['internal_state_bytes'] = private_width
    kind = candidate['storage']['kind']
    physical = storage_bytes(kind, key_labels(candidate), candidate['columns'],
        size['estimated_materialized_rows'], statistics,
        presence=bool(size['row_width_assumptions']['dense_presence_bytes']),
        relationship=candidate['storage'].get('relationship_type'),
        exact_empty_batch=kind == 'derived_edge' and not candidate['columns'],
        internal_columns=maintenance['internal_columns'], schema=schema)
    physical['maintenance_layout'] = maintenance
    branches = math.prod(len(domain) for domain in key_labels(candidate))
    ddl_count = branches * (1 if kind == 'derived_edge' else
        len(candidate['columns']) + size['row_width_assumptions']['dense_presence_bytes'])
    allowance = 4096 * max(1, ddl_count)
    physical['estimated_bytes'] += allowance - physical['shared_catalog_reserve_bytes']
    physical['shared_catalog_reserve_bytes'] = allowance
    physical['metadata_allowance_policy'] = '4 KiB per native DDL, matching deployment accounting'
    size.update(estimated_bytes=physical['estimated_bytes'], physical_estimate=physical,
                maintenance_layout=maintenance,
                not_included=['Degree skew and projected STRING-length distribution beyond supplied statistics'])
    return size


def plan_batches(probe, prepared, base_job, directory, *, timeout, reuse, batch_size=256, workers=1,
                 execution_statistics=None, metadata_cache=()):
    """Checkpoint independent metadata batches, avoiding quadratic JSON rewrites.

Every job is retained. Round-robin ordering only improves partial coverage if
interrupted; it never establishes costs for unfinished jobs.
    """
    if isinstance(workers, bool) or not isinstance(workers, int) or workers < 1:
        raise ValueError('Planner workers must be a positive integer')
    groups = {}
    for job in prepared['jobs']:
        owner = prepared['job_records'][job['id']]['owner']
        job = cost_job(job, owner, execution_statistics)
        groups.setdefault(owner, deque()).append(job)
    queues = deque(groups.values())
    ordered = []
    while queues:
        queue = queues.popleft()
        ordered.append(queue.popleft())
        if queue:
            queues.append(queue)
    cache, references = {}, []
    if reuse and all(key in base_job for key in ('schema', 'stats_path', 'planner_engine_digest')):
        expected = hashlib.sha256()
        for name in ('schema', 'stats_path'):
            expected.update(Path(base_job[name]).read_bytes())
        expected.update(str(Path(probe).stat().st_mtime_ns).encode())
        inputs = {ip.resolve() for cache in (directory, *map(Path, metadata_cache))
                  for ip in cache.glob('native-plan-batch-*-input.json')}
        for ip in sorted(inputs):
            op = ip.with_name(ip.name.replace('-input.json', '-output.json'))
            if not op.is_file():
                continue
            saved, raw_bytes = json.loads(ip.read_text()), op.read_bytes()
            if (saved.get('estimator_input_fingerprint') != expected.hexdigest()
                    or saved.get('estimator_builder_environment', {}) != {
                        name: value for name, value in sorted(os.environ.items())
                        if name.startswith(('NEUG_DISABLE_', 'NEUG_ENABLE_'))}
                    or any(saved.get(key) != value for key, value in base_job.items()
                           if key not in ('schema', 'stats_path'))):
                continue
            raw = json.loads(raw_bytes)
            requested = {q['id']: q for q in saved.get('queries', [])}
            returned = raw.get('queries', [])
            if (raw.get('complete') is not True or len(returned) != len(requested)
                    or {q['id'] for q in returned} != set(requested)):
                continue
            reference = {'input': str(ip), 'input_sha256': hashlib.sha256(ip.read_bytes()).hexdigest(),
                         'output': str(op), 'output_sha256': hashlib.sha256(raw_bytes).hexdigest()}
            for record in returned:
                try:
                    validate_cost_preparation([requested[record['id']]],
                        {'complete': True, 'queries': [record]})
                except ValueError:
                    continue
                cache[sha(requested[record['id']])] = (record, reference)
    plans, pending, complete, batch_evidence = [], [], True, []
    for job in ordered:
        hit = cache.get(sha(job))
        if hit is None:
            pending.append(job)
        else:
            record, reference = hit
            plans.append(record)
            references.append({'job_id': job['id'], **reference})
    dump(directory / 'planning-reuse.json', {'scope': 'Exact query job, schema/statistics contents and planner/library identity',
        'requested_jobs': len(ordered), 'reused_jobs': len(plans), 'new_jobs': len(pending), 'references': references})
    reused_count = len(plans)
    def plan_chunk(chunk):
        stem = 'native-plan-batch-' + sha(chunk)[:20]
        job = {**base_job, 'checkpoint_every': len(chunk), 'queries': chunk}
        raw = run_probe(probe, job, directory, stem, timeout, reuse)
        validate_cost_preparation(chunk, raw, allow_partial=True)
        return chunk, stem, raw

    chunks = [pending[offset:offset + batch_size] for offset in range(0, len(pending), batch_size)]
    # Each process reads metadata only and owns distinct content-addressed
    # files. Consume results in proposal order so parallelism cannot change
    # the supplied model, plan identities, or the reuse/progress certificate.
    pool = ThreadPoolExecutor(max_workers=workers)
    try:
        for index, (chunk, stem, raw) in enumerate(pool.map(plan_chunk, chunks)):
            records = raw.get('queries', [])
            expected = {q['id'] for q in chunk}
            present = [q['id'] for q in records]
            if len(present) != len(set(present)) or not set(present) <= expected:
                raise ValueError('Metadata batch output IDs do not match the requested jobs')
            finished = raw.get('complete') is True and set(present) == expected
            complete = complete and finished
            plans.extend(records)
            batch_evidence.append({'stem': stem, 'requested_jobs': len(chunk),
                                   'returned_jobs': len(records), 'complete': finished})
            dump(directory / 'planning-progress.json', {'requested_jobs': len(ordered),
                'returned_jobs': len(plans), 'processed_batches': len(batch_evidence),
                'reused_jobs': reused_count,
                'planner_workers': workers,
                'complete_so_far': complete, 'all_batches_attempted': index + 1 == len(chunks)})
    finally:
        pool.shutdown(wait=True, cancel_futures=True)
    if not pending:
        dump(directory / 'planning-progress.json', {'requested_jobs': len(ordered),
            'returned_jobs': len(plans), 'processed_batches': 0, 'reused_jobs': reused_count,
            'complete_so_far': complete, 'all_batches_attempted': True})
    for reference in {row['input']: row for row in references}.values():
        for key in ('input', 'output'):
            if hashlib.sha256(Path(reference[key]).read_bytes()).hexdigest() != reference[key + '_sha256']:
                raise ValueError('Referenced metadata planning evidence changed during reuse')
    out = {'complete': complete, 'queries': plans, 'batches': batch_evidence,
           'cost_preparation': cost_preparation(),
           'executes_queries': False, 'uses_fill_rewriter': False,
           'planner_engine_digest': base_job['planner_engine_digest']}
    dump(directory / 'joint-output.json', out)
    return out


def known_problem(enumeration, profile, evaluation):
    """Normalize only priced query terms for an explicitly provisional frontier.

No candidate may disappear. Missing baseline queries remain separately named;
their workload weights are never renormalized. Unknown candidate benefit is not
declared zero. Structural, unit, storage or dependency gaps block normalization.
    """
    _, workload, counts, candidates, _, prerequisites = inventory(enumeration)
    unknown = {qid for qid in workload
               if profile['query_costs'][qid]['baseline'].get('value') is None}
    for gap in evaluation['missing_cost_data']:
        field = gap['field']
        if field.startswith('candidate_costs.') and field.endswith('.read_cost_alternative'):
            continue
        if any(field.startswith('query_costs.' + qid + '.baseline') for qid in unknown):
            continue
        return None, sorted(unknown)
    if any(prerequisites.values()):
        return None, sorted(unknown)
    problem = {'mode': 'plans', 'budget_bytes': profile['budget_bytes'],
        'candidates': [], 'queries': [], 'conflicts': copy.deepcopy(profile['conflicts']),
        'plan_generation': copy.deepcopy(profile['plan_generation']),
        'plan_universe': copy.deepcopy(evaluation['plan_universe'])}
    problem.update(model_metadata(evaluation))
    problem.update(model_metadata(profile))
    for cid in sorted(candidates):
        cost = profile['candidate_costs'][cid]
        problem['candidates'].append({'id': cid, 'size_bytes': int(cost['storage']['value']),
            'requires': copy.deepcopy(cost['requires']), 'build_cost': '0', 'maintenance_cost': '0'})
    for qid in sorted(set(workload) - unknown):
        costs = profile['query_costs'][qid]
        problem['queries'].append({'id': qid,
            'frequency': str(counts[qid] / Fraction(str(profile['history_window_seconds']))),
            'baseline_cost': costs['baseline']['value'], 'plans': [
                {**{key: copy.deepcopy(p[key]) for key in ('id', 'requires', 'explicit_views', 'read_use_count')},
                 'cost': p['cost']['value']} for p in costs['alternatives']]})
    problem['execution_policy'] = {
        'kind': 'one_fixed_plan_per_shared_query', 'parameter_specific_oracle_minima': False,
        'costs': 'Parameter-agnostic logical-plan estimates, weighted by full historical arrival counts; not per-parameter latency estimates',
        'unpriced_baseline_queries': sorted(unknown), 'diagnostic_only': True}
    if profile.get('context',{}).get('data_statistics_used'):
        problem['execution_policy']['costs']='Typed data statistics and the declared fixed parameter instances; no measured query latencies'
    if profile.get('cost_model_version') in ('execution-work-v1', 'execution-work-v2'):
        problem['execution_policy']['costs'] = 'Production execution-work estimates after normal preparation; no measured query latencies'
    return problem, sorted(unknown)


def estimate_native(enumeration, schema_path, statistics_path, probe, output,
                    *, max_plans=2048, max_combinations=65536, reuse=False, timeout=300, planner_workers=1,
                    metadata_cache=()):
    import yaml
    directory = Path(output)
    directory.mkdir(parents=True, exist_ok=True)
    dump(directory / 'status.json', {'status': 'running', 'actual_speedup_measured': False})
    (directory / 'provisional-known-cost-problem.json').unlink(missing_ok=True)
    software_names = ('estimate_native_index_costs.py', 'index_native_cost_catalog.py',
                      'index_native_materialization.py', 'index_native_endpoint_pairs.py',
                      'index_native_functional_projection.py',
                      'index_native_full_distinct_count.py',
                      'index_native_distinct_identity.py', 'index_native_demand_counts.py',
                      'index_native_recursive_path_cut.py', 'index_native_prefix_identity.py',
                      'export_index_fill_document.py',
                      'estimate_bi_index_costs.py', 'estimate_joint_index_plans.py',
                      'rewrite_index_query.py', 'index_rewrite_group_uniqueness.py',
                      'index_candidate_domain_reads.py', 'index_native_presence.py', 'index_statistics_cost_model.py',
                      'index_native_storage_model.py', 'index_stage_statistics.py',
                      'index_execution_costs.py', 'index_execution_boundaries.py',
                      'index_cost_preparation.py', 'index_execution_work_model.py',
                      'index_query_plan_combinations.py')
    software_hashes = {name: hashlib.sha256(Path(__file__).with_name(name).read_bytes()).hexdigest()
                       for name in software_names}
    dump(directory / 'software-inputs.json', software_hashes)
    schema = yaml.safe_load(Path(schema_path).read_text())
    statistics = json.loads(Path(statistics_path).read_text())
    require_logical_batch_model(statistics)
    original_stats = Statistics(statistics)
    execution_model = original_stats.selection_statistics.get('cost_model_version') in ('execution-work-v1', 'execution-work-v2')
    unit = 'estimated_execution_work' if execution_model else UNIT
    guard = EngineGuard(Path(probe))
    physical_enumeration = physical_source_enumeration(enumeration)
    source_job = make_probe_input(physical_enumeration, schema_path, statistics_path)
    from myscripts.index_execution_costs import prepare_native_boundaries
    source_job['queries'] = [cost_job(job, job['id'].removeprefix('baseline:'), statistics)
                            if job['id'].startswith('baseline:') else job
                            for job in source_job['queries']]
    source_job['planner_engine_digest'] = guard.digest
    dump(directory / 'planner-engine.json', {'digest': guard.digest, 'files': guard.stats})
    raw = run_probe(probe, source_job,
                    directory, 'source', timeout, reuse)
    baseline_jobs = [job for job in source_job['queries'] if job['id'].startswith('baseline:')]
    validate_cost_preparation(baseline_jobs, {**raw, 'queries': [row for row in raw.get('queries', [])
        if row.get('id', '').startswith('baseline:')]}, allow_partial=True)
    planned = {p['id']: p for p in raw.get('queries', [])}
    query_estimates, storage, failures = {}, {}, {}
    for query in enumeration['input']['queries']:
        try:
            query_estimates[query['id']] = estimate_plan(planned.get('baseline:' + query['id'], {}),
                query['cypher'], original_stats.for_query(query['id']))
        except (ValueError, KeyError, TypeError) as error:
            failures[query['id']] = str(error)
    for candidate in physical_enumeration['candidates']:
        cid = candidate['id']
        try:
            source_plan = planned.get('candidate:' + cid, {})
            validate_source_layout(candidate, source_plan)
            source = estimate_plan(source_plan, candidate['source_query'],
                                   original_stats, candidate)
            storage[cid] = estimate_native_storage(candidate, source, original_stats, schema)
            if candidate.get('native_physical_realization'):
                storage[cid].update(physical_source_query=candidate['source_query'],
                    physical_definition_key=candidate['physical_definition_key'],
                    native_physical_realization=candidate['native_physical_realization'])
        except (ValueError, KeyError, TypeError) as error:
            failures[cid] = str(error)
    catalog = hypothetical_native_catalog(enumeration, schema, statistics, storage)
    native = catalog['enumeration']
    dump(directory / 'native-enumeration.json', native)
    dump(directory / 'catalog-evidence.json', catalog['evidence'])
    sp, st = directory / 'native-schema.yaml', directory / 'native-statistics.json'
    sp.write_text(yaml.safe_dump(catalog['schema'], sort_keys=False))
    dump(st, catalog['statistics'])
    candidates = {c['id']: c for c in native['candidates']}
    # There is no measurement-based candidate cap. The plan search remains
    # bounded and records every truncation; that bound is not a full-pool OPT.
    prepared = prepare_joint_jobs(native, candidates, catalog['accesses'], query_estimates,
        max_views=max(1, len(candidates)), max_plans=max_plans,
        max_combinations=max_combinations, baseline_plans=planned)
    prepare_native_boundaries(prepared, statistics)
    dump(directory / 'prepared.json', prepared)
    guard.verify()
    joint_raw = plan_batches(probe, prepared, {'schema': str(sp.resolve()), 'stats_path': str(st.resolve()),
        'catalog_properties': catalog_properties(native), 'planner_engine_digest': guard.digest},
        directory, timeout=timeout, reuse=reuse, workers=planner_workers,
        execution_statistics=statistics, metadata_cache=metadata_cache) if prepared['jobs'] else {'queries': [], 'complete': True}
    priced = price_joint_jobs(prepared, joint_raw, planned, Statistics(catalog['statistics']), estimate_plan)
    context_id = 'native-full-pool-row-work:' + sha({'enumeration': enumeration,
        'schema': schema, 'statistics': statistics, 'source_plans': raw, 'joint_plans': joint_raw,
        'sources': software_hashes, 'planner_engine_digest': guard.digest})[:20]
    profile = cost_profile_template(native, 'query_only')
    profile.update(cost_unit=unit, budget_bytes=0, assumptions={'storage_additive': True, 'independent_additive': False},
        conflicts=[], conflict_policy='Namespaced native properties/relations; use-site edge overlap is checked by Usage proofs, not a global deployment conflict',
        context={'id': context_id, 'dataset': 'Provided graph schema and count statistics',
            'parameter_distribution': 'Full observed arrival frequencies; one parameter-agnostic logical-plan estimate per shared query, not a measured 128-parameter mean',
            'resources': 'Abstract serial logical work; native metadata access paths; no seconds calibration',
            'cost_model': 'native-full-pool-row-work-v1'},
        plan_generation=priced['plan_generation'], runtime_validation=runtime_validation())
    profile.update({key: copy.deepcopy(value) for key, value in priced['coverage'].items()
                    if key != 'plan_generation'})
    profile.update(statistics_fingerprint=sha(statistics),
                   statistics_schema_version=original_stats.selection_statistics.get('version'),
                   plan_fingerprint=sha({'source_plans': raw, 'joint_plans': joint_raw}),
                   model_provenance={'sources': software_hashes, 'planner_engine_digest': guard.digest,
                                     'cost_preparation': cost_preparation(),
                                     'enumeration_fingerprint': sha(enumeration)})
    if original_stats.selection_statistics.get('version') == 1:
        profile['cost_model_version'] = COST_MODEL_VERSION
        profile['context'].update(cardinality_model=COST_MODEL_VERSION, cost_model_version=COST_MODEL_VERSION,
            storage_model='native_capacity_csr_v1',
            parameter_distribution=original_stats.selection_statistics.get('parameter_scope'),
            parameter_instances=original_stats.selection_statistics.get('query_parameters',{}),
            data_statistics_used=True, measured_query_latencies_used=False)
    if execution_model:
        version = original_stats.selection_statistics['cost_model_version']
        profile['cost_model_version'] = version
        profile['context'].update(cost_model=version, cost_model_version=version,
            resources='Abstract production execution work; no seconds calibration')
    rule = original_stats.selection_statistics.get('all_read_boundary_rule')
    if rule:
        if not original_stats.selection_statistics.get('execution_plan_model'):
            raise ValueError('Whole-workload boundaries require execution preparation costing')
        profile['context']['all_read_boundary_rule'] = rule

    def quantity(value, unit, provenance):
        return {'value': str(value), 'unit': unit, 'context_id': context_id,
                'evidence': 'estimated', 'provenance': provenance}

    _, workload, _, _, _, _ = inventory(native)
    for qid in workload:
        sources = query_source_closure({q['id']: q for q in native['input']['queries']}, qid)
        if qid in query_estimates and not sources:
            profile['query_costs'][qid]['baseline'] = quantity(query_estimates[qid]['work'], unit,
                ('Complete original query logical plan; statistics conditioned on frozen request parameters'
                 if original_stats.selection_statistics.get('version') == 1 else
                 'Complete original query logical plan; parameter-agnostic cardinality estimate'))
        else:
            profile['query_costs'][qid]['baseline'] = {'value': None, 'unit': unit,
                'context_id': context_id, 'evidence': None,
                'provenance': 'Complete producer request cost unknown' if sources else failures.get(qid, 'Missing baseline plan')}
    for cid, candidate in candidates.items():
        original = candidate['enumerated_candidate_id']
        if original in storage:
            profile['candidate_costs'][cid]['storage'] = quantity(storage[original]['estimated_bytes'], 'bytes',
                'Physical source cardinality, public values/presence, private FILL state, native allocation and per-DDL metadata; estimate, not measured allocation')
    for plan in priced['alternatives']:
        row = {key: copy.deepcopy(plan[key]) for key in
               ('id', 'requires', 'explicit_views', 'read_use_count', 'semantic_check', 'cost_scope')}
        row['cost'] = quantity(plan['cost'], unit, 'Complete native-index rewrite rebound and replanned against hypothetical native metadata')
        profile['query_costs'][plan['query_id']]['alternatives'].append(row)
    used = {cid for q in profile['query_costs'].values() for p in q['alternatives'] for cid in p['requires']}
    coverage = {'input_candidates': len(enumeration['candidates']), 'retained_candidates': len(candidates),
        'storage_estimated_candidates': len(storage), 'native_access_candidates': len(catalog['accesses']),
        'costed_complete_plan_candidates': len(used), 'unpriced_candidates': sorted(set(candidates) - used),
        'complete_plans': len(priced['alternatives']), 'failed_plans': priced['failed_plans'],
        'realization_failures': catalog['failures'], 'source_estimation_failures': failures,
        'measurement_allowlist_applied': False, 'manual_inputs': False,
        'candidate_ids': sorted(candidates), 'plan_generation': priced['plan_generation']}
    dump(directory / 'cost-profile.json', profile)
    dump(directory / 'candidate-coverage.json', coverage)
    dump(directory / 'cost-evidence.json', {'candidate_storage': storage,
        'query_estimates': query_estimates, 'component_estimates': priced['component_estimates'],
        'component_errors': priced['component_errors']})
    evaluation = evaluate_cost_profile(native, profile)
    dump(directory / 'evaluation.json', evaluation)
    problem, unknown = known_problem(native, profile, evaluation)
    if problem is not None:
        dump(directory / 'provisional-known-cost-problem.json', problem)
    for name, expected in software_hashes.items():
        if hashlib.sha256(Path(__file__).with_name(name).read_bytes()).hexdigest() != expected:
            raise ValueError('Estimation software changed during this run; rerun with --reuse: ' + name)
    guard.verify(full=True)
    dump(directory / 'status.json', {'status': evaluation['status'],
        'candidate_count': len(candidates), 'priced_candidate_count': len(used),
        'plan_count': len(priced['alternatives']), 'unpriced_baseline_queries': unknown,
        'provisional_problem_available': problem is not None, 'actual_speedup_measured': False})
    return native, profile, evaluation, coverage


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--enumeration', required=True)
    parser.add_argument('--schema', required=True)
    parser.add_argument('--statistics', required=True)
    parser.add_argument('--probe', default='build/examples/cpp/estimate_index_queries')
    parser.add_argument('--output', required=True)
    parser.add_argument('--max-plans', type=int, default=2048)
    parser.add_argument('--max-combinations', type=int, default=65536)
    parser.add_argument('--timeout-seconds', type=int, default=300)
    parser.add_argument('--planner-workers', type=int, default=1, help='Independent metadata-only planner processes; query timings remain serial')
    parser.add_argument('--reuse', action='store_true')
    parser.add_argument('--metadata-cache', action='append', default=[],
                        help='Read-only prior metadata batches; requires identical jobs, schema/statistics contents and planner identity')
    args = parser.parse_args(argv)
    if min(args.max_plans, args.max_combinations, args.timeout_seconds, args.planner_workers) <= 0:
        parser.error('Plan work limits and timeout must be positive')
    enumeration = json.loads(Path(args.enumeration).read_text())
    _, _, evaluation, coverage = estimate_native(enumeration, args.schema, args.statistics,
        args.probe, args.output, max_plans=args.max_plans, max_combinations=args.max_combinations,
        reuse=args.reuse, timeout=args.timeout_seconds, planner_workers=args.planner_workers,
        metadata_cache=args.metadata_cache)
    print(json.dumps({'status': evaluation['status'], 'candidates': coverage['retained_candidates'],
        'priced_candidates': coverage['costed_complete_plan_candidates'], 'plans': coverage['complete_plans']}))
    return 0 if evaluation['status'] == 'ready' else 2


if __name__ == '__main__':
    raise SystemExit(main())
