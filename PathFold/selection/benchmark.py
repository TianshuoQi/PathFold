#!/usr/bin/env python3
"""Deploy and time an already frozen estimated-model selection.

No latency sample can change the selected views or per-query plan. Compatible
original-baseline certificates allow the manual and automatic cases to share
the same verified five-sample baseline. Every case uses its own owned clone.
"""
import argparse
from fractions import Fraction as F
import hashlib
import json
import os
from pathlib import Path

from .timing import summary
from myscripts.index_runtime_batches import collect_read_jobs, INDEX_REWRITE_POLICY
from myscripts.index_source_baseline_reference import SourceBaselineReference
from myscripts.measure_index_runtime import (EngineGuard, clone_owned_database, dump, fingerprint,
    materialize_native, normalize_owned_clone, snapshot, STORAGE_BASELINE, NATIVE_BACKEND)
from myscripts.validate_index_deployment import deployment_summary


def read(path):
    return json.loads(Path(path).read_text())


def file_hash(path):
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def freeze(selection, enumeration, prepared):
    queries = {q.get('shared_query_id', q['id']): q for q in enumeration['input']['queries']}
    if len(queries) != len(enumeration['input']['queries']):
        raise ValueError('This fixed Hetionet experiment expects one instance per shared query')
    if any(q.get('parameters') or q.get('parameter_types') for q in queries.values()):
        raise ValueError('This benchmark adapter requires parameter-free query instances')
    plans = {p['id']: p for p in prepared['pending_plans']}
    jobs = {j['id']: j for j in prepared['jobs']}
    if {p['query'] for p in selection['query_plans']} != set(queries):
        raise ValueError('Frozen selection must cover all original queries')
    if not selection['feasible']:
        raise ValueError('Cannot deploy an infeasible selection')
    rows = []
    for decision in selection['query_plans']:
        query = queries[decision['query']]
        pid = decision['plan']
        text, requires = query['cypher'], []
        if pid is not None:
            plan = plans[pid]
            components = plan['evidence']['components']
            if plan['query_id'] != decision['query'] or len(components) != 1:
                raise ValueError('Frozen plan does not belong to the complete query')
            requires = plan['requires']
            if not set(requires) <= set(selection['selected']):
                raise ValueError('Frozen query requires an unselected view')
            text = jobs[components[0]['job_id']]['cypher']
        rows.append({'query_id': query['id'], 'template_id': query['template_id'], 'plan_id': pid,
            'baseline': {'id': 'baseline', 'cypher': query['cypher'], 'ordered': False},
            'selected': {'id': pid or 'baseline', 'cypher': text, 'ordered': False}, 'requires': requires})
    return {'selected': selection['selected'], 'build_order': selection['build_order'],
        'budget_bytes': int(F(selection['budget_bytes'])), 'queries': rows,
        'policy': 'One complete query plan frozen using estimates, before any selected-configuration timing'}


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--catalog', '--training', dest='training', type=Path, required=True)
    parser.add_argument('--selection', type=Path, required=True)
    parser.add_argument('--database', type=Path, required=True)
    parser.add_argument('--output', type=Path, required=True)
    parser.add_argument('--source-baseline-reference', type=Path)
    parser.add_argument('--runner', type=Path, default=Path('build/examples/cpp/benchmark_index_queries'))
    args = parser.parse_args(argv)
    training, folder, database, runner = (p.resolve() for p in (args.training, args.output, args.database, args.runner))
    folder.mkdir(parents=True, exist_ok=True)
    guard, before = EngineGuard(runner), snapshot(database)
    enumeration = read(training / 'execution-enumeration.json')
    policy = freeze(read(args.selection), enumeration, read(training / 'prepared.json'))
    session = {'policy': policy, 'runs': 5, 'warmup': 1, 'query_batch_size': 8,
        'max_rows': 1000000, 'timeout_seconds': 600, 'index_rewrite_policy': INDEX_REWRITE_POLICY,
        'dataset': fingerprint(before), 'engine': guard.digest,
        'builds_sha256': file_hash(training / 'native-builds.json')}
    session_path = folder / 'deployment-session.json'
    if session_path.exists() and read(session_path) != session:
        raise ValueError('Deployment immutable inputs changed')
    dump(session_path, session)
    dump(folder / 'frozen-policy.json', policy)
    sandbox, state_path = folder / 'sandbox-db', folder / 'deployment-materialization.json'
    if state_path.exists():
        state = read(state_path)
        if state['snapshot'] != [list(row) for row in snapshot(sandbox)]:
            raise ValueError('Completed selected-only build changed')
    else:
        clone_owned_database(database, sandbox, 'estimated-model selected-only comparison')
        normalize_owned_clone(runner, sandbox, folder, guard=guard, timeout=1800)
        storage = materialize_native(runner, sandbox, read(training / 'native-builds.json'),
                                     policy['build_order'], folder, guard=guard, timeout=1800)
        state = {'snapshot': snapshot(sandbox), 'storage': storage,
            'total_storage_bytes': sum(s['value'] for s in storage.values()),
            'storage_baseline_policy': STORAGE_BASELINE}
        dump(state_path, state)
    if state['total_storage_bytes'] > policy['budget_bytes']:
        raise ValueError('Actual selected-only allocation exceeds the budget')
    reference = SourceBaselineReference(args.source_baseline_reference, folder, database=database,
        dataset=fingerprint(before), engine=guard.digest, runs=5, warmup=1, query_batch_size=8,
        max_rows=1000000, timeout=600, retry_policy=None) if args.source_baseline_reference else None
    originals, pending = {}, []
    for query in policy['queries']:
        qid = query['query_id']
        raw = reference.lookup(qid, query['baseline']) if reference else None
        if raw is None:
            pending.append({'stem': 'original-' + qid, 'query': query['baseline']})
        else:
            originals['original-' + qid] = raw
    def collect(db, entries):
        return collect_read_jobs(runner, db, entries, folder, runs=5, warmup=1, batch_size=8,
            max_rows=1000000, timeout=600, guard=guard, resume=True, cache_context=fingerprint(session))
    originals.update(collect(database, pending))
    actual = collect(sandbox, [{'stem': 'policy-' + q['query_id'], 'query': q['selected']} for q in policy['queries']])
    measured = {}
    for query in policy['queries']:
        qid = query['query_id']
        a, b = originals['original-' + qid], actual['policy-' + qid]
        if any(not r.get('complete') or r.get('process_status') != 0 or len(r['queries']) != 1 for r in (a, b)):
            raise ValueError('Incomplete execution: ' + qid)
        baseline, selected = summary(a['queries'][0]), summary(b['queries'][0])
        if baseline['signature'] != selected['signature']:
            raise ValueError('Frozen complete query changed the typed result: ' + qid)
        measured[qid] = {'status': 'measured', 'plan_id': query['plan_id'], 'baseline': baseline, 'policy': selected}
    queries = enumeration['input']['queries']
    weights = {q['id']: sum((F(str(e['count'])) for e in q['executions']), F()) for q in queries}
    report = deployment_summary(queries, measured, weights)
    report.update(selected=policy['selected'], storage_bytes=state['total_storage_bytes'],
        budget_bytes=policy['budget_bytes'], validation_mode='frozen_estimated_model_policy',
        runtime_measurements_used_for_selection=False)
    dump(folder / 'deployment-measurements.json', measured)
    dump(folder / 'deployment-report.json', report)
    context = {'id': 'estimated-deployment-' + fingerprint(session)[:20],
        'physical_access_context': NATIVE_BACKEND,
        'measurement_protocol': {'timed_runs': 5, 'warmup_runs': 1},
        'fingerprints': {'dataset': fingerprint(before), 'engine': guard.digest,
            'resources': fingerprint([os.uname().nodename, 1, 5, 8, INDEX_REWRITE_POLICY])}}
    guard.verify(full=True)
    if snapshot(database) != before:
        raise ValueError('Original database changed during deployment')
    if reference:
        reference.verify(full=True)
    dump(folder / 'deployment-completed.json', {'session_sha256': fingerprint(session),
        'report_sha256': file_hash(folder / 'deployment-report.json'), 'context': context,
        'database': str(database), 'dataset_after': fingerprint(before),
        'scope': 'All original and frozen selected queries validated; original database and engine unchanged'})
    print(json.dumps({'status': report['status'], 'selected': len(policy['selected']),
        'storage_bytes': state['total_storage_bytes'], 'speedup': report['full_workload_speedup']}), flush=True)


if __name__ == '__main__':
    main()
