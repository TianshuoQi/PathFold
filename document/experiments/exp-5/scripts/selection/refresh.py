"""Remeasure previously frozen Hetionet/BI selections on the current engine.

The archived finite cost models and decisions stay explicit inputs. This is a
fresh deployment/timing experiment, not a claim that old models were repriced.
"""
import argparse
import copy
from fractions import Fraction as F
from pathlib import Path

from .history import read, save, sha
from .select import digest
from .indexed import fresh, measure_requests
from myscripts.measure_index_runtime import (EngineGuard, snapshot, fingerprint,
    clone_owned_database, normalize_owned_clone, materialize_native)

ROOT = Path(__file__).resolve().parents[1]


def prepare_bi(source, output, database, runner):
    fresh(output)
    guard = EngineGuard(runner)
    session = read(source / 'session.json')
    archived_session = copy.deepcopy(session)
    session.update(database=str(database), engine_fingerprint=guard.digest,
                   source_dataset_fingerprint=fingerprint(snapshot(database)),
                   refresh_of=str(source), refresh_source_session_sha256=sha(source / 'session.json'),
                   cost_model_repriced=False, selection_recomputed=False,
                   measurement_engine_updated=True, refresh_date='2026-11-02')
    save(output / 'session.json', session)
    save(output / 'archived-session.json', archived_session)
    for name in ('requests.json', 'history-provenance.json'):
        save(output / name, read(source / name))
    paths = {}
    for record in read(source / 'unique-policies.json'):
        path = Path(record['policy']); policy = read(path)
        old_metadata = copy.deepcopy(policy['metadata'])
        policy['metadata'].update(engine_fingerprint=guard.digest,
            source_dataset_fingerprint=session['source_dataset_fingerprint'],
            refresh_source_policy=str(path), refresh_source_policy_sha256=sha(path),
            archived_metadata=old_metadata, cost_model_repriced=False)
        target = output / 'policies' / path.name
        save(target, policy); paths[str(path)] = str(target)
    for name in ('unique-policies.json', 'deployment-manifest.json'):
        records = read(source / name)
        for record in records:
            record['policy'] = paths[record['policy']]
        save(output / name, records)
    save(output / 'refresh-provenance.json', {'source': str(source), 'cost_model_repriced': False,
         'engine': guard.digest, 'source_hashes': {str(source / name): sha(source / name) for name in
         ('session.json', 'unique-policies.json', 'deployment-manifest.json', 'requests.json')},
         'scope': 'Unchanged frozen model decisions; fresh independent deployments and current-engine timing'})


def hetionet(source, automatic_catalog, output, database, runner):
    fresh(output); guard = EngineGuard(runner)
    original_snapshot = snapshot(database)
    base = output / 'base-db'
    clone_owned_database(database, base, 'readonly Hetionet refresh source')
    base_snapshot = snapshot(base)
    enumeration = read(source / 'manual/execution-enumeration.json')
    queries = {q['shared_query_id']: q for q in enumeration['input']['queries']}
    cfg = {'runner': str(runner), 'runs': 5, 'warmup': 1, 'max_rows': 1000000,
           'timeout': 600, 'build_timeout': 1800, 'engine_digest': guard.digest}
    files = [source / 'history.json', source / 'estimated/problem.json', source / 'manual/estimated/problem.json',
             source / 'selection/selection-summary.json', source / 'manual/selection/selection-summary.json',
             automatic_catalog / 'native-builds.json', source / 'manual/native-builds.json']
    policies, builds = [], {}
    for pool, directory in [('automatic', source), ('manual', source / 'manual')]:
        builds[pool] = read((automatic_catalog if pool == 'automatic' else directory) / 'native-builds.json')
        for selected in read(directory / 'selection/selection-summary.json'):
            folder = directory / 'selection' / str(selected['budget_bytes']) / selected['method']
            path = folder / 'frozen-replay-policy.json'; files.append(path)
            policy = read(path)
            policy.update(pool=pool, method=selected['method'], budget_bytes=selected['budget_bytes'])
            policies.append(policy)
    provenance = {'date': '2026-11-02', 'cost_model_repriced': False, 'selection_recomputed': False,
        'source': str(source), 'database': str(database), 'source_snapshot': original_snapshot,
        'protocol': cfg, 'source_hashes': {str(p): sha(p) for p in files},
        'scope': 'Fresh isolated physical deployments of the archived exact frozen decisions, no timing replay'}
    save(output / 'session.json', provenance)
    baseline_folder = fresh(output / 'baseline')
    entries = [{'stem': sid, 'query': {'id': sid, 'cypher': q['cypher'], 'ordered': False}}
               for sid, q in queries.items()]
    baselines = measure_requests(cfg, base, entries, baseline_folder, guard)
    save(baseline_folder / 'measurements.json', baselines)
    if any(row['median_ms'] is None for row in baselines.values()):
        raise ValueError('Incomplete common Hetionet baseline; inspect saved per-request failures')
    rows, cache = [], {}
    for policy in policies:
        key = digest({'pool': policy['pool'], 'selected': policy['selected'], 'queries': policy['queries']})
        if key in cache:
            result = {**cache[key], 'budget_bytes': policy['budget_bytes'], 'method': policy['method'],
                      'reused_identical_configuration': True}
        else:
            folder = fresh(output / 'deployments' / key[:16]); sandbox = folder / 'sandbox-db'
            save(folder / 'frozen-policy.json', policy)
            clone_owned_database(base, sandbox, 'Hetionet current-engine frozen selection')
            normalize_owned_clone(runner, sandbox, folder, guard=guard, timeout=1800)
            storage = materialize_native(runner, sandbox, builds[policy['pool']], policy['selected'],
                                         folder, guard=guard, timeout=1800)
            size = sum(s['value'] for s in storage.values())
            entries = []
            for q in policy['queries']:
                if not set(q['requires']) <= set(policy['selected']):
                    raise ValueError('Frozen query requires an unselected view')
                entries.append({'stem': q['shared_query_id'], 'query': {
                    'id': q['shared_query_id'], 'cypher': q['cypher'], 'ordered': False}})
            measured = measure_requests(cfg, sandbox, entries, folder, guard)
            requests = [{**q, 'baseline': baselines[q['shared_query_id']], 'selected': measured[q['shared_query_id']],
                         'equal': baselines[q['shared_query_id']]['signature'] == measured[q['shared_query_id']]['signature']}
                        for q in policy['queries']]
            save(folder / 'requests.json', requests)
            failed = [r for r in requests if r['selected']['median_ms'] is None]
            result = {'pool': policy['pool'], 'method': policy['method'], 'budget_bytes': policy['budget_bytes'],
                'storage_bytes': size, 'selected_count': len(policy['selected']), 'requests': len(requests),
                'qualified_requests': sum(r['equal'] for r in requests),
                'execution_failures': {r['shared_query_id']: r['selected']['reason'] for r in failed},
                'mismatches': [r['query'] for r in requests if not r['equal']], 'configuration_sha256': key,
                'weighted_baseline_ms': sum(r['count'] * r['baseline']['median_ms'] for r in requests),
                'weighted_selected_ms': None if failed else sum(r['count'] * r['selected']['median_ms'] for r in requests),
                'history_count': sum(r['count'] for r in requests), 'directory': str(folder)}
            cache[key] = result
        result['status'] = 'execution_failed' if result.get('execution_failures') else 'result_mismatch' if result['mismatches'] else (
            'over_budget' if result['storage_bytes'] > int(F(str(result['budget_bytes']))) else 'complete')
        rows.append(result); save(output / 'results.json', rows)
        print({k: result[k] for k in ('pool', 'method', 'budget_bytes', 'status', 'storage_bytes')}, flush=True)
    if snapshot(database) != original_snapshot or snapshot(base) != base_snapshot:
        raise ValueError('Original Hetionet data changed')
    for path, expected in provenance['source_hashes'].items():
        if sha(path) != expected:
            raise ValueError('Archived input changed: ' + path)
    guard.verify(full=True)
    save(output / 'completed.json', {'source_unchanged': True, 'engine_unchanged': True,
         'source_hashes_unchanged': True, 'cases': len(rows), 'unique_deployments': len(cache),
         'qualified_cases': sum(r['status'] == 'complete' for r in rows)})


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('dataset', choices=['hetionet', 'ldbc-bi'])
    parser.add_argument('--source', type=Path, required=True)
    parser.add_argument('--output', type=Path, required=True)
    parser.add_argument('--database', type=Path, required=True)
    parser.add_argument('--runner', type=Path, default=ROOT / 'build/examples/cpp/benchmark_index_queries')
    parser.add_argument('--automatic-catalog', type=Path,
                        default=ROOT / 'logs/hetionet-full-pool-2026-10-31/training-full')
    parser.add_argument('--prepare-only', action='store_true')
    args = parser.parse_args(argv)
    source, output, database, runner = (p.resolve() for p in (args.source, args.output, args.database, args.runner))
    if args.dataset == 'hetionet':
        hetionet(source, args.automatic_catalog.resolve(), output, database, runner)
    else:
        prepare_bi(source, output, database, runner)
        if not args.prepare_only:
            from .ldbc_run import run
            from .ldbc_audit import audit
            from .ldbc_report import summarize
            run(output)
            audit(output, runner)
            summarize(output)


if __name__ == '__main__':
    main()
