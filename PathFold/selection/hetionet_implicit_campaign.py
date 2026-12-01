"""Fresh Hetionet budget comparison using original queries and production FILL rewriting.

Every deployment is an owned database clone. Only identical selected sets in
this immutable campaign share measurements. Selection uses estimated complete
plan costs; latency measurements never feed back into index selection.
"""
import argparse
import csv
from fractions import Fraction
import hashlib
import json
from pathlib import Path
import time

from .indexed import measured
from .select import METHODS, digest, read, save, solve_budgets
from myscripts.index_runtime_batches import collect_read_jobs, IMPLICIT_INDEX_REWRITE_POLICY
from myscripts.measure_index_runtime import (EngineGuard, clone_owned_database,
    materialize_native, snapshot, StorageBudgetExceeded)

ROOT = Path(__file__).resolve().parents[1]
BUDGETS = [0, 2_000_000, 8_000_000, 32_000_000, 128_000_000]
LABELS = {'plan-approx': 'approximation', 'plan-exact': 'OPT (model optimum)',
          'frequency-first': 'frequency-first', 'single-gain-density': 'single-gain / space density'}


def file_hash(path):
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def event(stage, **values):
    print(json.dumps({'stage': stage, **values}, ensure_ascii=False), flush=True)


def _immutable_json_identity(text):
    """Compare JSON without losing number precision or conflating its types.

    select.read intentionally turns decimal numbers into strings for costing;
    that representation must not be compared to an unparsed Python payload.
    Tagged tuples are internal only: JSON arrays decode as lists, so numeric
    tokens cannot collide with user strings, arrays, integers or booleans.
    """
    return json.loads(text,
        parse_int=lambda token: ('integer', token),
        parse_float=lambda token: ('decimal', token),
        parse_constant=lambda token: ('constant', token))


def immutable(path, value):
    if path.exists() and _immutable_json_identity(path.read_text()) != _immutable_json_identity(
            json.dumps(value, ensure_ascii=False)):
        raise ValueError('Campaign inputs changed: ' + str(path))
    save(path, value)


def workload(history):
    """Use the original parameter-free text and integer counts, without rendering."""
    result = {}
    for item in read(history)['history']:
        if item.get('parameters'):
            raise ValueError('This campaign requires parameter-free Hetionet history')
        qid = item['query_id']
        count = item['count']
        if isinstance(count, bool) or not isinstance(count, int) or count <= 0:
            raise ValueError('History counts must be positive integers')
        if qid in result:
            if result[qid]['cypher'] != item['cypher']:
                raise ValueError('A query ID has multiple original query texts')
            result[qid]['count'] += count
        else:
            result[qid] = {'id': qid, 'model_query_id': item['shared_query_id'],
                           'cypher': item['cypher'], 'count': count}
    if len(result) != 26 or sum(q['count'] for q in result.values()) != 100000:
        raise ValueError('Expected the agreed 26-query, 100000-request workload')
    return [result[qid] for qid in sorted(result)]


def targets(builds, selected):
    result = {}
    for cid in selected:
        result[cid] = [{'table': branch['target'],
            'columns': branch['value_columns'] + ([branch['presence_column']]
                       if branch.get('presence_column') else [])}
            for branch in builds[cid]['branches']]
    return result


def database_snapshot(database):
    return [list(row) for row in snapshot(database)]


def require_snapshot(database, expected):
    if database_snapshot(database) != expected:
        raise ValueError('Owned deployment changed; refusing cached timing/catalog evidence: ' + str(database))


def verify_plan(row, selected_targets, implicit):
    if row.get('plan_capture_ok') is not True or row.get('plan_source') != 'opened_database_catalog':
        raise ValueError('Missing actual-catalog plan: ' + row.get('plan_capture_error', 'unknown'))
    expected = '0' if implicit else '1'
    if row.get('NEUG_DISABLE_INDEX_REWRITE') != expected:
        raise ValueError('Unexpected rewrite environment')
    if implicit and row.get('NEUG_INDEX_REWRITE_ALLOW_TARGETS') is not None:
        raise ValueError('Production rewrite is restricted by an inherited target allowlist')
    ready = row.get('ready_fill_indexes', [])
    if not selected_targets and ready:
        raise ValueError('Index-free baseline unexpectedly contains READY FILL indexes')
    missing = []
    for cid, branches in selected_targets.items():
        for branch in branches:
            if not any(index['table'] == branch['table'] and index['state'] == 'READY'
                       and set(branch['columns']).issubset(index['target_columns'])
                       for index in ready):
                missing.append({'candidate': cid, **branch})
    if missing:
        raise ValueError('Selected physical targets missing from actual READY catalog: ' + str(missing))
    def belongs_to_selection(index):
        actual = set(index['target_columns'])
        return any(index['table'] == branch['table'] and set(branch['columns']).issubset(actual)
                   and all(name.startswith('__neug_fill_state_')
                           for name in actual - set(branch['columns']))
                   for branches in selected_targets.values() for branch in branches)
    if any(not belongs_to_selection(index) for index in ready):
        raise ValueError('Actual catalog includes an unselected READY FILL index')
    plan = row['logical_plan']
    # Generated names include a unique candidate digest. This is deliberately
    # labelled plan-name evidence, not an execution-level physical-read trace.
    hits = sorted(cid for cid, branches in selected_targets.items()
                  if any(name in plan for branch in branches
                         for name in ([branch['table']] if branch['table'].startswith('IVF_')
                                      else []) + branch['columns']))
    return {'plan_capture_ok': True, 'plan_source': row['plan_source'],
            'plan_mentions_selected_candidates': hits,
            'ready_fill_index_count': len(ready), 'logical_plan': plan,
            **{key: row[key] for key in ('execution_cost', 'index_rewrite_search',
                'diagnostic_prepare_ms', 'logical_plan_stage') if key in row}}


def measure(cfg, database, folder, queries, guard, selected_targets, *, baseline=None):
    folder.mkdir(parents=True, exist_ok=True)
    implicit = baseline is not None
    before = database_snapshot(database)
    immutable(folder / 'database-snapshot.json', before)
    context = digest({'experiment': cfg, 'selected_targets': selected_targets,
                      'database_snapshot': before,
                      'baseline_signatures': None if baseline is None else
                          {q: v['signature'] for q, v in baseline['queries'].items()}})
    entries = [{'stem': q['id'], 'query': {'id': q['id'], 'cypher': q['cypher'],
                 'ordered': False, 'capture_logical_plan': True}} for q in queries]
    raw = collect_read_jobs(Path(cfg['runner']), database, entries, folder,
        batch_size=26, runs=cfg['runs'], warmup=cfg['warmup'], max_rows=100000,
        timeout=cfg['query_timeout_seconds'], guard=guard, resume=True,
        cache_context=context, implicit_rewrite=implicit,
        statistics_collection_limits=cfg.get('statistics_collection_limits'))
    require_snapshot(database, before)
    observations, failures = {}, []
    for query in queries:
        qid = query['id']
        try:
            observation = measured(raw[qid], cfg['runs'], cfg['warmup'])
            plan = verify_plan(raw[qid]['queries'][0], selected_targets, implicit)
            if baseline is not None and observation['signature'] != baseline['queries'][qid]['signature']:
                raise ValueError('Typed result/schema signature differs from the no-index baseline')
            observations[qid] = {**observation, **plan, 'count': query['count'],
                'model_query_id': query['model_query_id'], 'result_matches_baseline': baseline is not None,
                'samples': raw[qid]['queries'][0]['samples']}
        except (KeyError, ValueError) as error:
            failures.append({'query_id': qid, 'error': str(error)})
    result = {'status': 'passed' if not failures else 'failed', 'queries': observations,
        'failures': failures, 'database': str(database), 'implicit_rewrite': implicit,
        'validated_queries': len(observations),
        'queries_with_selected_target_in_plan': sum(bool(q['plan_mentions_selected_candidates'])
                                                   for q in observations.values()),
        'used_candidates_in_plans': sorted({cid for q in observations.values()
                                          for cid in q['plan_mentions_selected_candidates']})}
    result['weighted_total_ms'] = (sum(q['count'] * q['median_ms'] for q in observations.values())
                                   if not failures else None)
    save(folder / 'validated.json', result)
    if failures:
        raise ValueError('Invalid timing or rewrite evidence; see ' + str(folder / 'validated.json'))
    return result


def deploy(cfg, base, builds, selected, folder, budget, guard):
    folder.mkdir(parents=True, exist_ok=True)
    immutable(folder / 'selected.json', {'selected': sorted(selected),
        'engine_digest': guard.digest, 'builds_sha256': digest({cid: builds[cid] for cid in selected})})
    database = folder / 'database'
    complete = folder / 'build-complete.json'
    if complete.exists():
        result = read(complete)
        if not database.is_dir():
            raise ValueError('Completed deployment database is missing')
        require_snapshot(database, result['database_snapshot'])
        return database, result
    if database.exists():
        raise ValueError('Partial build requires a fresh deployment directory: ' + str(database))
    clone_owned_database(base, database, 'Hetionet original-query implicit-rewrite budget comparison')
    started = time.monotonic()
    storage = materialize_native(Path(cfg['runner']), database, builds, selected, folder,
        guard=guard, timeout=cfg['build_timeout_seconds'], budget_bytes=budget,
        statistics_collection_limits=cfg.get('statistics_collection_limits'))
    result = {'selected': sorted(selected), 'storage': storage,
        'storage_bytes': sum(item['value'] for item in storage.values()),
        'allocated_growth_bytes': sum(item['allocated_file_growth_bytes'] for item in storage.values()),
        'metadata_allowance_bytes': sum(item['metadata_allowance_bytes'] for item in storage.values()),
        'build_wall_seconds': time.monotonic() - started, 'database_snapshot': database_snapshot(database)}
    save(complete, result)
    return database, result


def report(root, cfg, rows, baseline):
    save(root / 'results.json', {'configuration': cfg, 'baseline_weighted_total_ms': baseline['weighted_total_ms'],
                               'results': rows})
    columns = ['budget_bytes', 'method', 'status', 'selected_count', 'estimated_storage_bytes',
        'actual_storage_bytes', 'weighted_total_seconds', 'weighted_average_ms', 'speedup',
        'queries_with_selected_target_in_plan', 'validated_queries', 'model_gain_ratio_to_opt',
        'model_complete_plan_cost', 'selection_wall_seconds', 'build_wall_seconds', 'configuration_id']
    with (root / 'results.csv').open('w') as output:
        writer = csv.DictWriter(output, fieldnames=columns, extrasaction='ignore')
        writer.writeheader()
        writer.writerows(rows)
    text = ['# Hetionet automatic indexes: implicit rewriting of the original queries at different budgets', '',
        'Budgets are in decimal MB. 26 original queries with total frequency 100,000; each is warmed up once and timed 5 times, and the median is taken.',
        'Simulated total time = Σ(request frequency × measured median of the query). This is a frequency-weighted simulation of serial request cost, not a concurrent throughput test.',
        'The index-free baseline turns FILL rewriting off; the index configurations submit exactly the same original queries with the normal production rewriter on and no target allow-list.',
        'Each query gives stable results across all warm-up and timed samples and is compared with the index-free baseline on row count, typed result hash and result schema hash.',
        'Plan evidence comes from the catalog actually recovered after opening the database; a hit means that the logical plan references the unique physical name of a selected index.', '',
        f'Simulated total time of 100,000 requests on the index-free baseline: **{baseline["weighted_total_ms"] / 1000:.3f} s**.', '',
        '| Budget (MB) | Method | Indexes | Estimated/measured space (MB) | Simulated total time (s) | Speedup | Queries hit | Check |',
        '|---:|---|---:|---:|---:|---:|---:|---|']
    for row in rows:
        if row['status'] != 'passed':
            text.append(f'| {row["budget_bytes"] / 1e6:g} | {LABELS[row["method"]]} | — | — | — | — | — | {row["status"]} |')
            continue
        text.append(f'| {row["budget_bytes"] / 1e6:g} | {LABELS[row["method"]]} | {row["selected_count"]} | '
            f'{row["estimated_storage_bytes"] / 1e6:.3f} / {row["actual_storage_bytes"] / 1e6:.3f} | '
            f'{row["weighted_total_seconds"]:.3f} | {row["speedup"]:.2f}× | '
            f'{row["queries_with_selected_target_in_plan"]}/26 | {row["validated_queries"]}/26 |')
    text += ['', 'The four methods share the candidate pool, complete query plan costs, candidate space estimates and budgets. OPT is the proven optimum of the finite cost model; '
             'its CP-SAT status must be OPTIMAL with no feasible strictly better solution; it is not the global optimum of measured database latency.',
        'Approximation uses the existing bundle greedy. Frequency-first sorts by the total frequency of the queries an index serves directly; density sorts by the cost saved, with each query run once, '
        'by the best complete plans an index enables, divided by the index space. Both use a fixed order and skip items over budget.',
        'Measured space is the per-file positive allocated-block growth after index construction plus a 4 KiB metadata reservation per DDL statement; '
        'the common checkpoint layout growth of the first database open is normalized before index construction.',
        'Identical selected index sets in one run share one database deployment and measurement; the zero budget shares the index-free baseline. '
        'Index construction cost is recorded separately and not counted in steady-state query time. All raw samples, index statements, actual plans and selection lists are kept.', '',
        'See [per-configuration data](results.json), [CSV](results.csv), [selections and OPT proofs](selections/selection-summary.json), '
        '[original queries and frequencies](workload.json) and [baseline samples](baseline/validated.json).']
    (root / 'report.md').write_text('\n'.join(text) + '\n')


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--root', type=Path, default=ROOT / 'selection/runs/hetionet-implicit-budget-2026-11-04')
    parser.add_argument('--database', type=Path, default=ROOT.parent / 'databases/hetionet')
    parser.add_argument('--history', type=Path, default=ROOT / 'selection/workloads/hetionet-high-frequency.json')
    parser.add_argument('--runner', type=Path, default=ROOT / 'build/examples/cpp/benchmark_index_queries')
    parser.add_argument('--probe', type=Path, default=ROOT / 'build/examples/cpp/estimate_index_queries')
    parser.add_argument('--enumerator', type=Path, default=ROOT / 'build/examples/cpp/enumerate_bi_history')
    parser.add_argument('--rewrite-probe', type=Path, default=ROOT / 'build/examples/cpp/check_index_rewrites')
    parser.add_argument('--stage', choices=['all', 'prepare', 'select', 'measure'], default='all')
    parser.add_argument('--cost-model', choices=['execution-work-v1', 'execution-work-v2'], default='execution-work-v2',
                        help='Price complete requests with the production execution-work model')
    args = parser.parse_args(argv)
    root = args.root.resolve()
    root.mkdir(parents=True, exist_ok=True)
    paths = {name: str(getattr(args, name).resolve()) for name in
             ('database', 'history', 'runner', 'probe', 'enumerator', 'rewrite_probe')}
    guard = EngineGuard(Path(paths['runner']))
    cfg = {**paths, 'budgets_bytes': BUDGETS, 'methods': list(METHODS), 'runs': 5, 'warmup': 1,
        'query_timeout_seconds': 600, 'build_timeout_seconds': 1800,
        'timing': 'sum_original_query_frequency_times_fresh_median_latency',
        'rewrite_policy': IMPLICIT_INDEX_REWRITE_POLICY, 'engine_digest': guard.digest,
        'history_sha256': file_hash(args.history), 'database_snapshot': [list(r) for r in snapshot(args.database)]}
    if args.cost_model:
        cfg['cost_model_version'] = args.cost_model
    immutable(root / 'experiment.json', cfg)
    queries = workload(args.history)
    immutable(root / 'workload.json', queries)
    if args.stage in ('all', 'prepare'):
        from .hetionet_implicit_prepare import prepare
        event('prepare_started')
        prepared = prepare(root, args.database.resolve(), args.history.resolve(), args.runner.resolve(),
                           args.probe.resolve(), args.enumerator.resolve(), args.rewrite_probe.resolve(), BUDGETS,
                           cost_model_version=args.cost_model)
        save(root / 'prepared-campaign.json', prepared)
        event('prepare_completed')
    problem = read(root / 'estimated/problem.json')
    frequencies = {q['id']: Fraction(str(q['frequency'])) for q in problem['queries']}
    if frequencies != {q['model_query_id']: Fraction(q['count'], 100000) for q in queries}:
        raise ValueError('Selection and runtime workload frequencies differ')
    if args.stage in ('all', 'select'):
        event('selection_started')
        solve_budgets(problem, BUDGETS, root / 'selections', methods=tuple(METHODS),
            enumeration=read(root / 'enumeration/result.json'), workers=1, time_limit=3600)
        event('selection_completed')
    if args.stage in ('all', 'measure'):
        selections = read(root / 'selections/selection-summary.json')
        base = root / 'prepare/base-db'
        require_snapshot(base, read(root / 'prepare/base-db-snapshot.json'))
        builds = read(root / 'plans/native-builds.json')
        immutable(root / 'measurement-session.json', {'experiment': cfg,
            'files_sha256': {str(path.relative_to(ROOT)): file_hash(path) for path in (
                Path(__file__), ROOT / 'myscripts/index_runtime_batches.py',
                ROOT / 'myscripts/measure_index_runtime.py', ROOT / 'selection/indexed.py',
                root / 'plans/native-builds.json', root / 'selections/selection-summary.json')}})
        event('baseline_started')
        baseline = measure(cfg, base, root / 'baseline', queries, guard, {})
        event('baseline_completed', weighted_total_seconds=baseline['weighted_total_ms'] / 1000)
        rows = []
        for summary in selections:
            budget, method = summary['budget_bytes'], summary['method']
            row = {'budget_bytes': budget, 'method': method, 'status': summary['selection_status']}
            if summary['selection_status'] != 'completed':
                rows.append(row)
                continue
            decision = read(root / 'selections' / str(budget) / method / 'deployment-selection.json')
            selected = decision['selected']
            cid = digest(sorted(selected))[:20] if selected else 'no-index'
            event('configuration_started', budget_bytes=budget, method=method,
                  selected_count=len(selected), configuration_id=cid)
            if selected:
                folder = root / 'configurations' / cid
                if (folder / 'budget-stop.json').exists() and read(folder / 'budget-stop.json')['budget_bytes'] != budget:
                    folder = root / 'configurations' / (cid + '-budget-' + str(budget))
                if (folder / 'budget-stop.json').exists():
                    row.update(status='actual_storage_budget_exceeded', selected_count=len(selected),
                               selected=selected, configuration_id=folder.name,
                               evidence=str(folder / 'budget-stop.json'))
                    rows.append(row)
                    report(root, cfg, rows, baseline)
                    continue
                try:
                    database, deployment = deploy(cfg, base, builds, selected, folder, budget, guard)
                except StorageBudgetExceeded:
                    row.update(status='actual_storage_budget_exceeded', selected_count=len(selected),
                               selected=selected, configuration_id=folder.name,
                               evidence=str(folder / 'budget-stop.json'))
                    rows.append(row)
                    report(root, cfg, rows, baseline)
                    event('configuration_exceeded_actual_budget', budget_bytes=budget, method=method)
                    continue
                if deployment['storage_bytes'] > budget:
                    raise ValueError('Deployed allocation exceeds Budget: ' + str(folder))
                result = measure(cfg, database, folder / 'measurements', queries, guard,
                                 targets(builds, selected), baseline=baseline)
            else:
                deployment = {'storage_bytes': 0, 'build_wall_seconds': 0}
                result = baseline
            row.update(status='passed', selected_count=len(selected), selected=selected,
                estimated_storage_bytes=float(Fraction(str(summary['storage_bytes']))),
                actual_storage_bytes=deployment['storage_bytes'],
                weighted_total_seconds=result['weighted_total_ms'] / 1000,
                weighted_average_ms=result['weighted_total_ms'] / 100000,
                speedup=baseline['weighted_total_ms'] / result['weighted_total_ms'],
                queries_with_selected_target_in_plan=result['queries_with_selected_target_in_plan'],
                validated_queries=result['validated_queries'],
                model_gain_ratio_to_opt=summary['gain_ratio_to_complete_plan_optimum'],
                model_complete_plan_cost=summary['complete_plan_cost'],
                selection_wall_seconds=summary['selection_wall_seconds'],
                build_wall_seconds=deployment['build_wall_seconds'], configuration_id=cid)
            rows.append(row)
            report(root, cfg, rows, baseline)
            event('configuration_completed', **{k: row[k] for k in
                ('budget_bytes', 'method', 'weighted_total_seconds', 'speedup', 'validated_queries')})
        report(root, cfg, rows, baseline)
    guard.verify(full=True)
    if [list(row) for row in snapshot(args.database)] != cfg['database_snapshot']:
        raise ValueError('Source database snapshot changed during campaign')
    event('stage_completed', stage_name=args.stage)


if __name__ == '__main__':
    main()
