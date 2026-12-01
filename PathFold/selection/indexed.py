"""FinBench/LSQB SF1 view-selection experiments with immutable staged inputs."""
import argparse
import json
import os
import statistics
import subprocess
from fractions import Fraction as F
from pathlib import Path

import yaml

from .indexed_workload import (ROOT, DEFAULT_QUERIES, source_inputs, archive_history,
                              sampling_query, history_from_samples, make_job, validate_manual_parameters,
                              functional_contract_jobs, functional_contracts)
from .select import save, solve_budgets, digest
from .history import sha
from .generate_rewrites import generate as generate_rewrites
from .estimate import priced_problem
from .budget import estimate_candidates, budget_value, require_deployment_budget, POLICY as BUDGET_POLICY
from myscripts.enumerate_bi_history import annotate_workload, validate_candidate_parameter_independence
from myscripts.index_candidate_refinements import assign_candidate_ids
from myscripts.estimate_bi_index_costs import Statistics, estimate_plan, UNIT
from myscripts.index_runtime_batches import runner_environment, collect_read_jobs
from myscripts.measure_index_runtime import (EngineGuard, clone_owned_database,
    normalize_owned_clone, materialize_native, run_batch, stable_signature, ordered_result, snapshot)
from myscripts.rewrite_index_query import render_query

DATA_ROOT = ROOT.parent / 'datasets'
DB_ROOT = ROOT.parent / 'databases'
DEFAULT_BUDGETS = '0,1048576,4194304,16777216,67108864,134217728'


def read(path):
    return json.loads(Path(path).read_text())


def fresh(folder):
    folder = Path(folder)
    if folder.exists() and any(folder.iterdir()):
        raise ValueError('Use a fresh stage directory: ' + str(folder))
    folder.mkdir(parents=True, exist_ok=True)
    return folder


def probe(engine, request, folder, stem='metadata', timeout=1800):
    folder.mkdir(parents=True, exist_ok=True)
    ip, op = folder / (stem + '-input.json'), folder / (stem + '-output.json')
    save(ip, request)
    with (folder / (stem + '.log')).open('w') as log:
        subprocess.run([str(engine), str(ip), str(op)], stdout=log, stderr=subprocess.STDOUT,
                       check=True, timeout=timeout, env=runner_environment())
    result = read(op)
    if not result.get('complete') or any(not row.get('ok') for row in result['queries']):
        raise ValueError('Metadata probe failed; see ' + str(op))
    return result


def resume_probe(engine, request, folder, *, batch_size=512, workers=4):
    """Complete a stopped metadata probe without discarding valid prefix plans."""
    if read(folder / 'metadata-input.json') != request:
        raise ValueError('Resumed metadata request changed')
    raw = read(folder / 'metadata-output.json')
    jobs, done = request['queries'], raw['queries']
    if ([r['id'] for r in done] != [j['id'] for j in jobs[:len(done)]] or
            len(done) > len(jobs) or len({j['id'] for j in jobs}) != len(jobs) or
            any(not r.get('ok') for r in done)):
        raise ValueError('Metadata checkpoint is not a successful prefix of the frozen jobs')
    if raw.get('complete') and len(done) != len(jobs):
        raise ValueError('Complete metadata checkpoint has missing jobs')
    if not (folder / 'metadata-resume-origin.json').exists():
        save(folder / 'metadata-resume-origin.json', {'completed_jobs': len(done),
            'input_sha256': sha(folder / 'metadata-input.json'),
            'checkpoint_sha256': sha(folder / 'metadata-output.json')})
    def complete_batch(start):
        chunk = jobs[start:start + batch_size]
        stem = 'metadata-resume-' + str(start)
        chunk_request = {**request, 'queries': chunk}
        ip, op = folder / (stem + '-input.json'), folder / (stem + '-output.json')
        part = None
        if ip.exists() and op.exists() and read(ip) == chunk_request:
            saved = read(op)
            if any(not r.get('ok') for r in saved['queries']):
                raise ValueError('Metadata batch contains a recorded planning failure')
            if saved.get('complete'):
                part = saved
        if part is None:
            part = probe(engine, chunk_request, folder, stem=stem)
        if ([r['id'] for r in part['queries']] != [j['id'] for j in chunk] or
                any(not r.get('ok') for r in part['queries']) or
                any(part.get(k) != raw.get(k) for k in ('schema_yaml', 'statistics', 'cost_unit'))):
            raise ValueError('Resumed metadata batch changed catalog or job identities')
        return stem, part
    # Independent metadata jobs use separate processes and files. Ordered
    # collection preserves the exact frozen job order even when batches finish
    # out of order; database timing stages start only after all workers exit.
    from concurrent.futures import ThreadPoolExecutor
    with ThreadPoolExecutor(max_workers=workers) as executor:
        for stem, part in executor.map(complete_batch, range(len(done), len(jobs), batch_size)):
            done.extend(part['queries'])
            raw['complete'] = len(done) == len(jobs)
            from myscripts.measure_index_runtime import dump
            dump(folder / 'metadata-output.json', raw)
            save(folder / 'metadata-resume-progress.json', {'completed_jobs': len(done),
                'total_jobs': len(jobs), 'last_batch': stem, 'metadata_workers': workers,
                'completed_checkpoint_jobs_repriced': False})
    if len(done) == len(jobs) and not raw.get('complete'):
        raw['complete'] = True
        from myscripts.measure_index_runtime import dump
        dump(folder / 'metadata-output.json', raw)
    return raw


def config(root):
    result = read(root / 'experiment.json')
    for filename, expected in result['input_hashes'].items():
        if sha(filename) != expected:
            raise ValueError('Experiment input changed: ' + filename)
    if snapshot(Path(result['database'])) != [tuple(row) for row in result['database_snapshot']]:
        raise ValueError('Source database changed after experiment preparation')
    return result


def prepare(args):
    root = args.root
    dataset = args.dataset
    budgets = [budget_value(b) for b in args.budgets.split(',')]
    database = (args.database or DB_ROOT / (dataset + '_sf1')).resolve()
    if root == database or database in root.parents or root in database.parents:
        raise ValueError('Experiment and database paths must be disjoint')
    fresh(root)
    inputs = source_inputs(dataset, args.queries_root, include_q5=args.include_q5,
                           automatic_only=getattr(args, 'automatic_workload', False))
    folder = fresh(root / 'prepare')
    runner, estimator = args.runner.resolve(), args.probe.resolve()
    before = snapshot(database)
    guard = EngineGuard(runner)
    probe_guard = EngineGuard(estimator)
    probe(estimator, {'database_path': str(database), 'queries': [],
        'schema_output': str(folder / 'schema.yaml'), 'stats_output': str(folder / 'statistics.json')},
        folder, stem='export')
    probe(estimator, {'schema': str(folder / 'schema.yaml'), 'stats_path': str(folder / 'statistics.json'),
        'queries': [{'id': 'baseline:' + q['id'], 'cypher': q['cypher'],
                     'parameter_types': q['parameter_types'], 'wire_columns': True} for q in inputs['queries']]}, folder)
    history, provenance, missing = archive_history(inputs, args.parameters, args.parameter_count)
    history_design = None
    distribution = getattr(args, 'history_distribution', 'archive')
    if distribution != 'archive':
        if dataset != 'lsqb':
            raise ValueError('Simulated indexed histories currently require LSQB')
        from .synthetic_history import write_history
        history, history_design = write_history(folder, inputs['queries'],
            distribution=distribution, total=args.history_requests, seed=args.history_seed)
        provenance = {qid: {'selection': 'synthetic query frequencies; no parameter substitution',
                           'distribution': distribution} for qid in history}
        missing = []
    if missing:
        samples = {}
        for query in inputs['queries']:
            if query['id'] not in missing:
                continue
            request = sampling_query(query, args.parameter_count)
            result = run_batch(runner, database, [request], folder, request['id'],
                               runs=1, warmup=0, max_rows=args.parameter_count + 1, timeout=args.timeout, guard=guard)
            if not result.get('complete') or result.get('process_status') != 0 or not result['queries'][0].get('ok'):
                raise ValueError('Parameter sampling failed: ' + query['id'])
            samples[query['id']] = [row[0] for row in result['queries'][0]['rows']]
            provenance[query['id']] = {'selection': 'matched identities from the same database; archive has no TSR file',
                                      'input': str(folder / (request['id'] + '-input.json')),
                                      'output': str(folder / (request['id'] + '-output.json'))}
        subset = {**inputs, 'queries': [q for q in inputs['queries'] if q['id'] in missing]}
        history.update(history_from_samples(subset, samples, args.parameter_count))
    schema = yaml.safe_load((folder / 'schema.yaml').read_text())
    contracts = None
    if dataset == 'lsqb':
        checks = functional_contract_jobs(schema, read(folder / 'statistics.json'))
        raw = run_batch(runner, database, checks, folder, 'functional-contracts',
                        runs=1, warmup=0, max_rows=1, timeout=args.timeout, guard=guard)
        contracts = functional_contracts(checks, raw)
        save(folder / 'relationship-contracts.json', {'relationships': contracts,
            'proof': 'complete immutable snapshot scans; no sample inference',
            'checks': checks, 'database_snapshot': before, 'engine_digest': guard.digest})
    job = make_job(inputs, schema, folder / 'schema.yaml', history, relationship_constraints=contracts)
    if history_design:
        job['history_metadata'].update(synthetic=True, distribution=distribution,
            frequency_semantics='normalized synthetic request counts; no QPS or concurrency model',
            history_design=str(folder / 'history-design.json'),
            trace_sha256=history_design['trace_sha256'])
    carriers = getattr(args, 'carriers', 'all')
    if carriers != 'all':
        job['carriers'] = [c for c in job['carriers'] if c['kind'] == carriers]
    job['benchmark_scope']['physical_carrier_kinds'] = [c['kind'] for c in job['carriers']]
    job['limits'].update(views=args.max_views, max_generated=args.max_plans, max_combinations=args.max_combinations)
    if getattr(args, 'paper_mode', False):
        if any(query.get('parameter_types') for query in job.get('queries', [])):
            raise ValueError('--paper-mode requires complete literal queries; prepare literal history first')
        job['limits'].update(paper_mode=True, path=4, views=3,
                             predicate_subsets=1)
    save(folder / 'sources.json', inputs); save(folder / 'history.json', history)
    save(folder / 'parameter-provenance.json', provenance); save(folder / 'job.json', job)
    hashes = {str(p.resolve()): sha(p) for p in [folder / 'metadata-input.json', folder / 'metadata-output.json', folder / 'schema.yaml']}
    save(folder / 'baseline-binding.json', {'metadata_input': str(folder / 'metadata-input.json'),
         'metadata_output': str(folder / 'metadata-output.json'), 'input_sha256': hashes})
    guard.verify(full=True)
    probe_guard.verify(full=True)
    # The readonly runner releases its transient database lock on close.
    if snapshot(database) != before:
        raise ValueError('Source database persistent files changed during preparation')
    input_hashes = {**inputs['source_files_sha256'],
                   **{str(p): sha(p) for p in folder.glob('*.json')},
                   str(folder / 'schema.yaml'): sha(folder / 'schema.yaml')}
    input_hashes.update({r['file']: r['sha256'] for r in provenance.values() if 'file' in r})
    if history_design:
        input_hashes[str(folder / 'history-trace.jsonl')] = history_design['trace_sha256']
    save(root / 'experiment.json', {'format': 'indexed-view-selection-v1', 'dataset': dataset, 'scale': args.scale,
         'database': str(database), 'database_snapshot': before, 'input_hashes': input_hashes,
         'runner': str(runner), 'probe': str(estimator), 'enumerator': str(args.engine.resolve()),
         'parameter_count': args.parameter_count, 'query_count': len(inputs['queries']),
         'history_distribution': distribution,
         'history_requests': sum(e['count'] for q in job['queries'] for e in q['executions']),
         'history_seed': args.history_seed if history_design else None,
         'physical_carrier_kinds': job['benchmark_scope']['physical_carrier_kinds'],
         'runs': args.runs, 'warmup': args.warmup, 'timeout': args.timeout,
         'build_timeout': args.build_timeout, 'max_rows': args.max_rows,
         'budgets': budgets, 'methods': args.methods.split(','),
         'paper_mode': getattr(args, 'paper_mode', False),
         'candidate_budget_bytes': max(budgets), 'candidate_budget_policy': BUDGET_POLICY,
         'catalog_policy': 'hypothetical_metadata_only; build selected deployments after selection',
         'engine_digest': guard.digest, 'probe_digest': probe_guard.digest,
         'manual_reference': 'fixed original full pool; measured separately',
         'parameter_execution': 'runtime ParamsMap; never inlined for candidate generation'})
    return {'status': 'prepared', 'queries': len(job['queries']),
            'requests': sum(len(q['executions']) for q in job['queries']), 'database': str(database)}


def generate(root):
    cfg = config(root); folder = fresh(root / 'enumeration')
    job = read(root / 'prepare/job.json')
    with (folder / 'engine.log').open('w') as log:
        subprocess.run([cfg['enumerator'], str(root / 'prepare/job.json'), str(folder / 'result.json')],
                       stdout=log, stderr=subprocess.STDOUT, check=True, timeout=1800, env=runner_environment())
    result = read(folder / 'result.json')
    assign_candidate_ids(result); annotate_workload(result)
    validate_candidate_parameter_independence(result)
    save(folder / 'result.json', result)
    # A sweep shares the pool for max(B); each smaller B is still enforced by
    # selection and deployment admission. Never materialize the entire pool to
    # discover which definitions were already too large for every budget.
    budget = max(budget_value(b) for b in cfg['budgets'])
    guard = EngineGuard(Path(cfg['probe']))
    if 'probe_digest' in cfg and guard.digest != cfg['probe_digest']:
        raise ValueError('Metadata planner changed since preparation')
    estimates = estimate_candidates(result, root / 'prepare/schema.yaml', root / 'prepare/statistics.json',
        cfg['probe'], folder / 'budget', timeout=cfg['timeout']) if budget else {}
    if not budget:
        save(folder / 'budget/storage-estimates.json', estimates)
    guard.verify(full=True)
    return generate_rewrites(folder / 'result.json', root / 'prepare/schema.yaml', root / 'plans',
                             max_views=job['limits']['views'], max_plans=job['limits']['max_generated'],
                             max_combinations=job['limits']['max_combinations'],
                             baseline_plans=root / 'prepare/baseline-binding.json',
                             budget_bytes=budget, storage_estimates=estimates)


def materialize(root):
    """Prepare a hypothetical catalog; no candidate is physically built here.

    The stage name is retained for existing experiment command sequences.
    """
    cfg = config(root); folder = fresh(root / 'catalog')
    from myscripts.index_native_cost_catalog import hypothetical_native_catalog
    enumeration = read(root / 'plans/admitted-enumeration.json')
    estimates = read(root / 'enumeration/budget/storage-estimates.json')
    catalog = hypothetical_native_catalog(enumeration, yaml.safe_load((root / 'prepare/schema.yaml').read_text()),
        read(root / 'prepare/statistics.json'), estimates)
    if catalog['failures']:
        save(folder / 'failures.json', catalog['failures'])
        raise ValueError('Hypothetical native catalog is incomplete; see catalog/failures.json')
    builds = read(root / 'plans/native-builds.json')
    if digest(catalog['builds']) != digest(builds):
        raise ValueError('Hypothetical catalog and generated native definitions differ')
    (folder / 'schema.yaml').write_text(yaml.safe_dump(catalog['schema'], sort_keys=False))
    save(folder / 'statistics.json', catalog['statistics'])
    save(folder / 'evidence.json', catalog['evidence'])
    storage = {c['id']: {'value': estimates[c['enumerated_candidate_id']]['estimated_bytes'],
        'unit': 'bytes', 'evidence': 'estimated', 'provenance': BUDGET_POLICY,
        'is_proven_bound': False} for c in catalog['enumeration']['candidates']}
    save(folder / 'completed.json', {'storage': storage, 'builds_sha256': sha(root / 'plans/native-builds.json'),
        'catalog_kind': 'hypothetical', 'engine_digest': cfg['engine_digest'],
        'input_sha256': {str(p): sha(p) for p in (folder / 'schema.yaml', folder / 'statistics.json',
            root / 'plans/budget-admission.json', root / 'enumeration/budget/storage-estimates.json')}})
    return {'status': 'hypothetical_catalog_ready', 'candidates': len(storage), 'physical_builds': 0}


def estimate(root, *, reuse_from=None, resume=False):
    if resume and reuse_from is not None:
        raise ValueError('Resume and reuse-estimates are separate operations')
    if resume and (root / 'estimated/problem.json').exists():
        raise ValueError('Costing is already complete; preserve the frozen model')
    cfg = config(root); folder = root / 'estimated' if resume else fresh(root / 'estimated')
    guard = EngineGuard(Path(cfg['probe']))
    if 'probe_digest' in cfg and guard.digest != cfg['probe_digest']:
        raise ValueError('Metadata planner changed since preparation')
    state = read(root / 'catalog/completed.json')
    if state.get('catalog_kind') != 'hypothetical':
        raise ValueError('Use a fresh run with budget admission and a hypothetical catalog')
    for filename, expected in state['input_sha256'].items():
        if sha(filename) != expected:
            raise ValueError('Hypothetical catalog changed: ' + filename)
    enumeration, prepared = read(root / 'plans/native-enumeration.json'), read(root / 'plans/prepared.json')
    jobs = [{'id': 'baseline:' + q['id'], 'cypher': q['cypher'], 'parameter_types': q['parameter_types']}
            for q in enumeration['input']['queries']] + prepared['jobs']
    reuse = None
    if reuse_from is not None:
        reuse_from = Path(reuse_from).resolve()
        source_cfg = config(reuse_from)
        source_enumeration = read(reuse_from / 'plans/native-enumeration.json')
        source_prepared = read(reuse_from / 'plans/prepared.json')
        source_jobs = [{'id': 'baseline:' + q['id'], 'cypher': q['cypher'],
                        'parameter_types': q['parameter_types']}
                       for q in source_enumeration['input']['queries']] + source_prepared['jobs']
        checked_files = ('catalog/schema.yaml', 'catalog/statistics.json', 'plans/native-builds.json')
        if (source_cfg['probe_digest'] != guard.digest or jobs != source_jobs or
                any(sha(root / rel) != sha(reuse_from / rel) for rel in checked_files)):
            raise ValueError('Reused estimates need identical engine, source plans, catalog and statistics')
        source_problem = read(reuse_from / 'estimated/problem.json')
        statistics_sha256 = source_problem['model_provenance']['statistics_sha256']
        costs = read(reuse_from / 'estimated/costs.json')
        reuse = {'source_root': str(reuse_from), 'only_history_weights_may_differ': True,
                 'job_count': len(jobs), 'jobs_sha256': digest(jobs),
                 'source_sha256': {str(reuse_from / rel): sha(reuse_from / rel)
                                  for rel in (*checked_files, 'estimated/problem.json', 'estimated/costs.json')},
                 'probe_digest': guard.digest, 'uses_runtime_timings': False}
        save(folder / 'reused-estimates.json', reuse)
    else:
        run_probe = resume_probe if resume else probe
        raw = run_probe(Path(cfg['probe']), {'schema': str(root / 'catalog/schema.yaml'),
                                        'stats_path': str(root / 'catalog/statistics.json'), 'queries': jobs,
                                        'checkpoint_every': 64}, folder)
        stats = Statistics(raw['statistics']); records = {q['id']: q for q in raw['queries']}
        costs = {job['id']: estimate_plan(records[job['id']], job['cypher'], stats) for job in jobs}
        statistics_sha256 = digest(raw['statistics'])
    prepared['missing_baselines'] = []  # All baseline jobs were just successfully priced.
    problem = priced_problem(enumeration, prepared, state['storage'], costs,
        provenance={'parameter_cost_policy': 'shared template logical row work; no latency or parameter-specific oracle',
                    'statistics_sha256': statistics_sha256, 'native_builds_sha256': state['builds_sha256'],
                    'engine_digest': cfg['engine_digest'], 'catalog_kind': 'hypothetical',
                    'storage_evidence': 'metadata_estimate', 'budget_admission': read(root / 'plans/budget-admission.json'),
                    'reused_estimates': reuse})
    save(folder / 'costs.json', costs); save(folder / 'problem.json', problem)
    guard.verify(full=True)
    return {'status': 'estimated', 'candidates': len(problem['candidates']), 'cost_unit': UNIT,
            'plans': sum(len(q['plans']) for q in problem['queries'])}


def select(root):
    cfg = config(root)
    solve_budgets(read(root / 'estimated/problem.json'), cfg['budgets'], root / 'selection',
                  methods=cfg['methods'])
    return {'status': 'selected', 'cases': len(read(root / 'selection/selection-summary.json'))}


def query_job(query, execution, cypher):
    return {'id': execution['id'], 'cypher': cypher, 'parameters': execution['parameters'],
            'parameter_types': query['parameter_types'], 'ordered': ordered_result(query['cypher'])}


def measured(raw, runs, warmup):
    if not raw.get('complete') or raw.get('process_status') != 0 or len(raw['queries']) != 1:
        raise ValueError('Incomplete query process')
    row = raw['queries'][0]
    if not row.get('ok'):
        raise ValueError(row.get('error', 'Query failed'))
    signature = stable_signature(row)
    timed = [s['elapsed_ms'] for s in row['samples'] if s['phase'] == 'timed']
    if len(timed) != runs or sum(s['phase'] == 'warmup' for s in row['samples']) != warmup:
        raise ValueError('Incomplete timing samples')
    return {'signature': list(signature), 'median_ms': statistics.median(timed),
            'columns': row.get('columns'), 'types': row.get('types'), 'row_count': signature[0]}


def run_read(cfg, database, job, folder, stem, guard, *, implicit=False):
    if not implicit:
        raw = run_batch(Path(cfg['runner']), database, [job], folder, stem,
            runs=cfg['runs'], warmup=cfg['warmup'], max_rows=cfg['max_rows'], timeout=cfg['timeout'], guard=guard)
    else:
        # The shipped FinBench/LSQB manual queries depend on production FILL
        # matching. Enable it only in the isolated fixed-manual configuration.
        ip, op = folder / (stem + '-input.json'), folder / (stem + '-output.json')
        save(ip, {'database': str(database), 'queries': [job], 'commands': [],
                  'runs': cfg['runs'], 'warmup': cfg['warmup'], 'max_rows': cfg['max_rows']})
        with (folder / (stem + '.log')).open('w') as log:
            result = subprocess.run([cfg['runner'], str(ip), str(op)], stdout=log, stderr=subprocess.STDOUT,
                timeout=cfg['timeout'], env={**os.environ, 'NEUG_DISABLE_INDEX_REWRITE': '0'})
        raw = {**read(op), 'process_status': result.returncode}
    return measured(raw, cfg['runs'], cfg['warmup'])


def measure_requests(cfg, database, entries, folder, guard, *, implicit=False):
    """Batch process startup while timing each complete request separately."""
    if not implicit:
        raw = collect_read_jobs(Path(cfg['runner']), database, entries, folder,
            batch_size=8, runs=cfg['runs'], warmup=cfg['warmup'], max_rows=cfg['max_rows'],
            timeout=cfg['timeout'], guard=guard, resume=True, cache_context=digest(cfg))
        results = {}
        for key, value in raw.items():
            try:
                results[key] = measured(value, cfg['runs'], cfg['warmup'])
            except ValueError as error:
                row = value.get('queries', [{}])[0]
                results[key] = {'status': 'execution_failed',
                    'reason': f'{error}; process_status={value.get("process_status")}; {row.get("error", "")}',
                    'signature': None, 'median_ms': None, 'row_count': None,
                    'raw_output': str(folder / (key + '-output.json')), 'query_id': key}
        return results
    results = {}
    for start in range(0, len(entries), 8):
        group = entries[start:start + 8]
        ip, op = folder / f'manual-batch-{start}-input.json', folder / f'manual-batch-{start}-output.json'
        save(ip, {'database': str(database), 'queries': [e['query'] for e in group], 'commands': [],
                  'runs': cfg['runs'], 'warmup': cfg['warmup'], 'max_rows': cfg['max_rows'],
                  'index_rewrite_policy': 'fixed_manual_pool_production_fill_rewriter'})
        guard.verify()
        with (folder / f'manual-batch-{start}.log').open('w') as log:
            status = subprocess.run([cfg['runner'], str(ip), str(op)], stdout=log, stderr=subprocess.STDOUT,
                timeout=cfg['timeout'] * len(group), env={**os.environ, 'NEUG_DISABLE_INDEX_REWRITE': '0'})
        raw = read(op)
        if len(raw.get('queries', [])) != len(group):
            raise ValueError('Incomplete manual batch: ' + str(op))
        for entry, row in zip(group, raw['queries']):
            if row['id'] != entry['query']['id']:
                raise ValueError('Manual batch request order changed')
            try:
                results[entry['stem']] = measured({'complete': raw['complete'], 'process_status': status.returncode,
                                                    'queries': [row]}, cfg['runs'], cfg['warmup'])
            except ValueError as error:
                # A broken shipped manual query must not hide the remaining
                # requests or become an invented zero-time observation.
                results[entry['stem']] = {'status': 'execution_failed', 'reason': str(error),
                    'signature': None, 'median_ms': None, 'row_count': None,
                    'raw_output': str(op), 'query_id': row['id']}
    return results


def baseline(root):
    cfg = config(root); guard = EngineGuard(Path(cfg['runner']))
    if guard.digest != cfg['engine_digest']:
        raise ValueError('Engine changed since preparation')
    queries = read(root / 'prepare/job.json')['queries']
    baseline_folder = root / 'baseline'; baseline_folder.mkdir(exist_ok=True)
    baseline_path = baseline_folder / 'completed.json'
    if baseline_path.exists():
        baselines = read(baseline_path)
    else:
        baselines = {}
        entries = []
        for query in queries:
            for execution in query['executions']:
                job = query_job(query, execution, query['cypher'])
                entries.append({'stem': job['id'], 'query': job})
        raw = collect_read_jobs(Path(cfg['runner']), Path(cfg['database']), entries, baseline_folder,
                               batch_size=8, runs=cfg['runs'], warmup=cfg['warmup'], max_rows=cfg['max_rows'],
                               timeout=cfg['timeout'], guard=guard, resume=True, cache_context=digest(cfg))
        for identifier, result in raw.items():
            baselines[identifier] = measured(result, cfg['runs'], cfg['warmup'])
        save(baseline_path, baselines)
    guard.verify(full=True); config(root)
    return {'status': 'baseline_validated', 'requests': len(baselines),
            'nonempty_requests': sum(r['row_count'] > 0 for r in baselines.values())}


def measure(root, *, manual=False, resume=False):
    cfg = config(root); guard = EngineGuard(Path(cfg['runner']))
    if guard.digest != cfg['engine_digest']:
        raise ValueError('Engine changed since preparation')
    inputs = read(root / 'prepare/sources.json'); queries = read(root / 'prepare/job.json')['queries']
    originals = {q['id']: q for q in inputs['queries']}
    if manual and inputs.get('automatic_only'):
        raise ValueError('This workload defines no manual reference; run automatic selection only')
    baseline(root)
    baselines = read(root / 'baseline/completed.json')
    if manual:
        validate_manual_parameters(inputs, queries)
        builds = inputs['manual_builds']
        configurations = [{'method': 'fixed-manual', 'budget_bytes': None, 'selected': sorted(builds),
                           'query_plans': [{'query': q['id'], 'plan': 'shipped'} for q in queries]}]
        plans, jobs = {}, {}
    else:
        builds = read(root / 'plans/native-builds.json'); prepared = read(root / 'plans/prepared.json')
        plans = {p['id']: p for p in prepared['pending_plans']}; jobs = {j['id']: j for j in prepared['jobs']}
        configurations = [{**read(root / 'selection' / str(r['budget_bytes']) / r['method'] / 'deployment-selection.json'),
                           'method': r['method']} for r in read(root / 'selection/selection-summary.json')]
        # Validate all deployments before cloning or issuing any DDL. Frozen
        # older measured catalogs also supply valid byte inputs for this check.
        storage_prior = read(root / 'catalog/completed.json')['storage']
        for policy in configurations:
            # The rational solver serializes exact numbers as strings. The
            # native executor requires an integer byte limit, including zero.
            policy['budget_bytes'] = budget_value(policy['budget_bytes'])
            require_deployment_budget(policy['selected'], storage_prior, policy['budget_bytes'])
    folder = root / ('manual' if manual else 'measurement')
    if not resume or not folder.exists():
        fresh(folder)
    results = []
    previous = read(folder / 'results.json') if resume and (folder / 'results.json').exists() else []
    cache = {r['configuration_sha256']: r for r in previous if not r.get('budget_stopped')}
    budget_stops = {(r['configuration_sha256'], r['budget_bytes']): r for r in previous
                    if r.get('budget_stopped')}
    for policy in configurations:
        signature = digest({'views': policy['selected'], 'plans': policy['query_plans']})
        stopped = budget_stops.get((signature, policy['budget_bytes']))
        if stopped:
            results.append({**stopped, 'method': policy['method'], 'reused_identical_configuration': True})
            continue
        if signature in cache:
            record = {**cache[signature], 'method': policy['method'], 'budget_bytes': policy['budget_bytes'],
                      'reused_identical_configuration': True}
            if (policy['budget_bytes'] is not None and record['storage_bytes'] is not None and
                    record['storage_bytes'] > int(F(str(policy['budget_bytes'])))):
                record['status'] = 'over_budget'
            results.append(record); continue
        # A failed B-constrained build cannot be reused for a larger budget.
        # Separate directories also keep such attempts resumable/auditable.
        target = folder / (signature[:16] + ('' if manual else '-B' + str(policy['budget_bytes'])))
        sandbox = target / 'sandbox-db'
        budget_stop = None
        if resume and target.exists():
            if read(target / 'frozen-policy.json') != policy:
                raise ValueError('Resumed deployment policy changed')
            storage = read(target / 'native-storage-progress.json') if policy['selected'] else {}
            statuses = read(target / 'native-build-status.json') if policy['selected'] else {}
            if set(storage) != set(policy['selected']) or set(statuses) != set(policy['selected']) or any(
                    not r['complete'] or r['process_status'] != 0 for r in statuses.values()):
                raise ValueError('Cannot resume an incomplete physical deployment')
            from myscripts.measure_index_runtime import fingerprint
            if any(statuses[c]['commands_sha256'] != fingerprint(builds[c]['commands']) for c in statuses):
                raise ValueError('Resumed build commands changed')
            if not (sandbox / '.index-runtime-sandbox').is_file():
                raise ValueError('Resumed database is not an owned experiment clone')
        else:
            fresh(target)
            save(target / 'frozen-policy.json', policy)
            clone_owned_database(Path(cfg['database']), sandbox, 'indexed SF1 frozen selection')
            normalize_owned_clone(Path(cfg['runner']), sandbox, target, guard=guard, timeout=cfg['build_timeout'])
            from myscripts.measure_index_runtime import StorageBudgetExceeded, NativeMaterializationFailed
            try:
                storage = materialize_native(Path(cfg['runner']), sandbox, builds, policy['selected'], target,
                    guard=guard, timeout=cfg['build_timeout'],
                    **({'budget_bytes': policy['budget_bytes']} if not manual else {}))
            except StorageBudgetExceeded as error:
                storage, budget_stop = error.storage, str(error)
            except NativeMaterializationFailed as error:
                record = {'method': policy['method'], 'budget_bytes': policy['budget_bytes'],
                    'storage_bytes': None, 'selected_count': len(policy['selected']),
                    'built_count': len(error.storage), 'status': 'build_failed',
                    'reason': str(error), 'failed_candidate': error.candidate,
                    'requests': 0, 'history_count': 0, 'qualified_requests': 0,
                    'mismatches': [], 'execution_failures': {},
                    'weighted_baseline_ms': None, 'weighted_selected_ms': None,
                    'directory': str(target), 'configuration_sha256': signature}
                cache[signature] = record
                results.append(record); save(folder / 'results.json', results)
                continue
        size = sum(s['value'] for s in storage.values())
        over_budget = policy['budget_bytes'] is not None and size > int(F(str(policy['budget_bytes'])))
        if over_budget:
            record = {'method': policy['method'], 'budget_bytes': policy['budget_bytes'],
                'storage_bytes': size, 'selected_count': len(policy['selected']),
                'built_count': len(storage), 'status': 'over_budget', 'budget_stopped': True,
                'reason': budget_stop or 'Measured deployment exceeds B', 'requests': 0,
                'history_count': 0, 'qualified_requests': 0, 'mismatches': [], 'execution_failures': {},
                'weighted_baseline_ms': None, 'weighted_selected_ms': None,
                'directory': str(target), 'configuration_sha256': signature}
            budget_stops[(signature, policy['budget_bytes'])] = record
            results.append(record); save(folder / 'results.json', results)
            continue
        decisions = {p['query']: p['plan'] for p in policy['query_plans']}
        rows, entries, requests = [], [], []
        for query in queries:
            qid = query['id']; pid = decisions[qid]; text = query['cypher']
            if manual:
                text = originals[qid]['manual_cypher']
            elif pid is not None:
                plan = plans[pid]
                if not set(plan['requires']) <= set(policy['selected']):
                    raise ValueError('Plan uses unselected views')
                components = plan['evidence']['components']
                if len(components) != 1:
                    raise ValueError('Only complete single-request rewrites are supported')
                text = jobs[components[0]['job_id']]['cypher']
            for execution in query['executions']:
                base = baselines[execution['id']]
                # Freeze the public output contract as well as values/types.
                if text != query['cypher']:
                    columns = [{'name': n} for n in base['columns']]
                    restored = render_query(text, [], {}, {}, output_columns=columns)
                    # UNION queries already carry public aliases in the source;
                    # the renderer may decline them. In that case execute the
                    # unchanged text and let the strict wire-result check decide.
                    final_text = restored['cypher'] if restored['status'] == 'rewritten' else text
                else:
                    final_text = text
                job = query_job(query, execution, final_text)
                entries.append({'stem': job['id'], 'query': job})
                requests.append({'query': qid, 'request': job['id'], 'count': execution['count'], 'plan': pid,
                                 'baseline': base})
        actual = measure_requests(cfg, sandbox, entries, target, guard, implicit=manual)
        for request in requests:
            row = actual[request['request']]
            rows.append({**request, 'selected': row, 'equal': row['signature'] == request['baseline']['signature']})
        save(target / 'requests.json', rows)
        okay = all(row['equal'] for row in rows)
        failed = [r for r in rows if r['selected']['median_ms'] is None]
        record = {'method': policy['method'], 'budget_bytes': policy['budget_bytes'], 'storage_bytes': size,
                  'selected_count': len(policy['selected']),
                  'status': 'execution_failed' if failed else 'result_mismatch' if not okay else
                            'over_budget' if over_budget else 'complete',
                  'requests': len(rows), 'mismatches': [r['request'] for r in rows if not r['equal']],
                  'history_count': sum(r['count'] for r in rows),
                  'qualified_requests': sum(r['equal'] for r in rows),
                  'execution_failures': {r['request']: r['selected']['reason'] for r in failed},
                  'weighted_baseline_ms': sum(r['count'] * r['baseline']['median_ms'] for r in rows),
                  'weighted_selected_ms': None if failed else sum(r['count'] * r['selected']['median_ms'] for r in rows),
                  'directory': str(target), 'configuration_sha256': signature}
        cache[signature] = record; results.append(record)
        save(folder / 'results.json', results)
    guard.verify(full=True); config(root); save(folder / 'results.json', results)
    return results


def report(root):
    cfg = config(root)
    result = {'dataset': cfg['dataset'], 'scale': cfg['scale'], 'database': cfg['database'],
              'selection_uses_timings': False, 'manual_is_model_optimum': False,
              'status': 'prepared', 'completed_stages': []}
    if (root / 'prepare/history-design.json').is_file():
        result['simulated_history'] = read(root / 'prepare/history-design.json')
    if (root / 'plans/generation-summary.json').is_file():
        generation = read(root / 'plans/generation-summary.json')
        result['generation'] = {k: generation[k] for k in ('candidate_count', 'pending_plan_count', 'query_generation')}
        if 'budget_admission' in generation:
            result['generation']['budget_admission'] = generation['budget_admission']
        result['enumerator_coverage'] = read(root / 'enumeration/result.json')['coverage']
    if (root / 'baseline/completed.json').is_file():
        rows = read(root / 'baseline/completed.json')
        result['baseline'] = {'requests': len(rows), 'nonempty_result_requests': sum(r['row_count'] > 0 for r in rows.values()),
                              'runs': cfg['runs'], 'warmup': cfg['warmup']}
    for stage, filename in [('baseline', 'baseline/completed.json'), ('generate', 'plans/generation-summary.json'), ('estimate', 'estimated/problem.json'),
                             ('select', 'selection/selection-summary.json'), ('measure', 'measurement/results.json'),
                             ('manual', 'manual/results.json')]:
        if (root / filename).is_file():
            result['completed_stages'].append(stage)
    for field, filename in [('automatic', 'measurement/results.json'), ('manual', 'manual/results.json')]:
        if (root / filename).is_file():
            result[field] = read(root / filename)
    expected = len(cfg['budgets']) * len(cfg['methods'])
    if len(result.get('automatic', [])) == expected and all(r['status'] == 'complete' for r in result['automatic']):
        result['status'] = 'automatic_measurements_complete'
    failures = sorted({r['status'] for field in ('automatic', 'manual')
                       for r in result.get(field, []) if r['status'] != 'complete'})
    if failures:
        result['status'] = 'completed_with_failures'
        result['failure_statuses'] = failures
    build_status = root / 'catalog/native-build-status.json'
    if build_status.exists():
        failed_builds = {cid: row for cid, row in read(build_status).items()
                        if not row.get('complete') or row.get('process_status') != 0}
        if failed_builds:
            result['status'] = 'automatic_materialization_failed'
            result['failed_materializations'] = failed_builds
    save(root / 'summary.json', result)
    return result


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('stage', choices=['prepare', 'baseline', 'generate', 'materialize', 'estimate', 'select', 'measure', 'manual', 'report', 'run'])
    parser.add_argument('--root', type=Path, required=True)
    parser.add_argument('--dataset', choices=['finbench', 'lsqb'])
    parser.add_argument('--scale', default='SF1', help='Explicit label when overriding the default database')
    parser.add_argument('--database', type=Path)
    parser.add_argument('--queries-root', type=Path, default=DEFAULT_QUERIES)
    parser.add_argument('--parameters', type=Path, default=DATA_ROOT / 'finbench_sf1_params/sf1_read_params')
    parser.add_argument('--parameter-count', type=int, default=10)
    parser.add_argument('--history-distribution', choices=['archive', 'uniform', 'hotspot'], default='archive')
    parser.add_argument('--history-requests', type=int, default=100000)
    parser.add_argument('--history-seed', type=int, default=20261103)
    parser.add_argument('--include-q5', action='store_true')
    parser.add_argument('--automatic-workload', action='store_true',
                        help='Discover all LSQB baseline queries independently of manual index files')
    parser.add_argument('--resume', action='store_true', help='Resume stopped metadata costing or saved automatic measurements without retrying recorded failures')
    parser.add_argument('--reuse-estimates', type=Path,
                        help='Reuse identical metadata plan costs from another history; estimate stage only')
    parser.add_argument('--carriers', choices=['all', 'vertex', 'derived_edge'], default='all',
                        help='Declared physical candidate universe; restricted runs use a fresh directory')
    parser.add_argument('--runner', type=Path, default=ROOT / 'build/examples/cpp/benchmark_index_queries')
    parser.add_argument('--probe', type=Path, default=ROOT / 'build/examples/cpp/estimate_index_queries')
    parser.add_argument('--engine', type=Path, default=ROOT / 'build/examples/cpp/enumerate_bi_history')
    parser.add_argument('--budgets', default=DEFAULT_BUDGETS)
    parser.add_argument('--methods', choices=['greedy', 'exact', 'greedy,exact',
                                               'paper_greedy', 'paper_greedy,exact'],
                        default='greedy,exact')
    parser.add_argument('--paper-mode', action='store_true',
                        help='Use simple path candidates with L=4 and r=3')
    parser.add_argument('--max-views', type=int, default=3)
    parser.add_argument('--max-plans', type=int, default=None,
                        help='Default: LSQB 32768; FinBench 4096')
    parser.add_argument('--max-combinations', type=int, default=None,
                        help='Default: LSQB 262144; FinBench 32768')
    parser.add_argument('--runs', type=int, default=3)
    parser.add_argument('--warmup', type=int, default=1)
    parser.add_argument('--timeout', type=int, default=600)
    parser.add_argument('--build-timeout', type=int, default=1800)
    parser.add_argument('--max-rows', type=int, default=1000000)
    parser.add_argument('--through', choices=['prepare', 'baseline', 'generate', 'materialize', 'estimate', 'select', 'measure', 'manual'], default='measure')
    args = parser.parse_args(argv); args.root = args.root.resolve()
    if args.max_plans is None:
        args.max_plans = 32768 if args.dataset == 'lsqb' else 4096
    if args.max_combinations is None:
        args.max_combinations = 262144 if args.dataset == 'lsqb' else 32768
    if args.resume and args.stage not in ('measure', 'estimate'):
        parser.error('--resume applies only to the measure and estimate stages')
    if args.reuse_estimates and args.stage != 'estimate':
        parser.error('--reuse-estimates applies only to the estimate stage')
    if min(args.parameter_count, args.runs, args.timeout, args.build_timeout, args.max_views,
           args.max_plans, args.max_combinations, args.max_rows) < 1 or args.warmup < 0:
        parser.error('Positive limits and nonnegative warmup required')
    if args.stage in ('prepare', 'run') and not args.dataset:
        parser.error('--dataset is required for prepare/run')
    if args.stage == 'run':
        stages = ['prepare', 'baseline', 'generate', 'materialize', 'estimate', 'select', 'measure', 'manual']
        for stage in stages[:stages.index(args.through) + 1]:
            print('RUN ' + stage, flush=True)
            result = prepare(args) if stage == 'prepare' else measure(args.root, manual=True) if stage == 'manual' else globals()[stage](args.root)
            print(json.dumps(result, ensure_ascii=False), flush=True)
        result = report(args.root)
    elif args.stage == 'prepare':
        result = prepare(args)
    elif args.stage == 'manual':
        result = measure(args.root, manual=True)
    elif args.stage == 'measure':
        result = measure(args.root, resume=args.resume)
    elif args.stage == 'estimate':
        result = estimate(args.root, reuse_from=args.reuse_estimates, resume=args.resume)
    else:
        result = globals()[args.stage](args.root)
    print(json.dumps(result, ensure_ascii=False, indent=2))


if __name__ == '__main__':
    main()
