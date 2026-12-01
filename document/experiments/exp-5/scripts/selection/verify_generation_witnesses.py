"""Execute a small, explicitly selected set of generated coverage witnesses.

The manifest only selects existing generated jobs. It cannot supply Cypher or
index definitions, and is never an input to candidate generation or selection.
"""
import argparse
from pathlib import Path

from .indexed import config, measured, read
from .select import save
from .budget import require_deployment_budget
from myscripts.measure_index_runtime import (
    EngineGuard, clone_owned_database, materialize_native, normalize_owned_clone,
    run_batch, snapshot,
)


def verify(root, manifest, *, output=None, reuse_build=None):
    root = Path(root).resolve()
    cfg = config(root)
    folder = Path(output).resolve() if output else root / 'coverage-verification'
    folder.mkdir(exist_ok=False)
    prepared = read(root / 'plans/prepared.json')
    native = read(root / 'plans/native-enumeration.json')
    candidates = {c['id']: c for c in native['candidates']}
    jobs = {j['id']: j for j in prepared['jobs']}
    selected = read(manifest)
    witnesses = {}
    for qid, job_id in selected.items():
        record = prepared['job_records'][job_id]
        if record['owner'] != qid:
            raise ValueError('Coverage witness belongs to a different query')
        witnesses[qid] = {'job': jobs[job_id], 'record': record,
                         'candidates': [candidates[c] for c in record['requires']]}
    if set(selected) != {q['id'] for q in native['input']['queries']}:
        raise ValueError('Coverage witnesses must cover the exact query set')
    # Audit induced closure over every admitted local read, not only witnesses.
    audited = 0
    for use in native['uses']:
        if use.get('scope', 'local') != 'local':
            continue
        part = native['query_parts'][use.get('query_part_ref', use['source'])]
        for cid, index_read in zip(use['candidate_ids'], use['reads']):
            vertices = {n['binding'] for n in candidates[cid]['nodes']}
            bindings = {old for old, new in index_read['bindings'].items() if new in vertices}
            indices = {i for i, n in enumerate(part['nodes']) if n['binding'] in bindings}
            closed = {i for i, r in enumerate(part['relationships'])
                      if r['source'] in indices and r['destination'] in indices}
            if closed != set(index_read['covered_relationships']):
                raise ValueError('Non-induced local candidate: ' + cid)
            audited += 1
    identifiers = sorted({c for w in witnesses.values() for c in w['record']['requires']})
    estimates = read(root / 'enumeration/budget/storage-estimates.json')
    storage = {cid: {'value': estimates[candidates[cid]['enumerated_candidate_id']]['estimated_bytes']}
               for cid in identifiers}
    budget = max(cfg['budgets'])
    estimated = require_deployment_budget(identifiers, storage, budget)
    save(folder / 'witnesses.json', {'witnesses': witnesses, 'selected': identifiers,
        'induced_local_reads_checked': audited, 'estimated_storage_bytes': estimated,
        'budget_bytes': budget, 'manual_plan_used_for_generation': False})
    runner, database = Path(cfg['runner']), Path(cfg['database'])
    guard = EngineGuard(runner)
    if guard.digest != cfg['engine_digest']:
        raise ValueError('Engine changed since generation preparation')
    before = snapshot(database)
    baseline_jobs = [{'id': q['id'], 'cypher': q['cypher'], 'parameter_types': {}}
                     for q in native['input']['queries']]
    baseline = run_batch(runner, database, baseline_jobs, folder, 'baseline',
                         runs=1, warmup=0, timeout=cfg['timeout'], guard=guard)
    if not baseline.get('complete') or not all(q.get('ok') for q in baseline['queries']):
        raise ValueError('Incomplete baseline verification')
    builds = read(root / 'plans/native-builds.json')
    if reuse_build:
        # A renderer-only correction may reuse identical owned index files.
        # Pin the engine, definitions, commands and source snapshot; query
        # results and timings are always collected again.
        from myscripts.measure_index_runtime import fingerprint
        reuse_build = Path(reuse_build).resolve()
        previous = read(reuse_build / 'result.json')
        old_witnesses = read(reuse_build / 'witnesses.json')
        statuses = read(reuse_build / 'native-build-status.json')
        old_candidates = {c['id']: c for w in old_witnesses['witnesses'].values()
                          for c in w['candidates']}
        sandbox = reuse_build / 'database'
        if (previous['engine_digest'] != guard.digest or
                previous['selected_candidates'] != identifiers or
                not previous['source_database_unchanged'] or
                any(old_candidates[c] != candidates[c] or
                    statuses[c]['commands_sha256'] != fingerprint(builds[c]['commands'])
                    for c in identifiers) or
                not (sandbox / '.index-runtime-sandbox').is_file()):
            raise ValueError('Prior build does not match these generated definitions')
        actual = read(reuse_build / 'native-storage-progress.json')
        require_deployment_budget(identifiers, actual, budget)
    else:
        sandbox = folder / 'database'
        clone_owned_database(database, sandbox, {'purpose': 'generated LSQB coverage witnesses'})
        normalize_owned_clone(runner, sandbox, folder, guard=guard, timeout=cfg['build_timeout'])
        actual = materialize_native(runner, sandbox, builds,
            identifiers, folder, guard=guard, timeout=cfg['build_timeout'], budget_bytes=budget)
    built_before = snapshot(sandbox)
    rewritten_jobs = [dict(w['job'], id=qid) for qid, w in witnesses.items()]
    rewritten = run_batch(runner, sandbox, rewritten_jobs, folder, 'generated',
                          runs=1, warmup=0, timeout=cfg['timeout'], guard=guard)
    rows = {}
    original = {q['id']: q for q in baseline['queries']}
    for q in rewritten.get('queries', []):
        left = measured(dict(baseline, queries=[original[q['id']]]), 1, 0)
        right = measured(dict(rewritten, queries=[q]), 1, 0)
        rows[q['id']] = {'baseline': left, 'generated': right,
                        'equivalent': left['signature'] == right['signature']}
    unchanged = before == snapshot(database) and built_before == snapshot(sandbox)
    result = {'status': 'passed' if len(rows) == len(selected) and unchanged and
              all(q['equivalent'] for q in rows.values()) else 'failed',
              'queries': rows, 'query_count': len(rows),
              'source_database_unchanged': unchanged, 'engine_digest': guard.digest,
              'selected_candidates': identifiers, 'budget_bytes': budget,
              'estimated_storage_bytes': estimated,
              'allocated_storage_bytes': sum(s['value'] for s in actual.values()),
              'induced_local_reads_checked': audited,
              'reused_build': str(reuse_build) if reuse_build else None,
              'timing_scope': 'one verification sample; not optimizer-selected performance'}
    save(folder / 'result.json', result)
    return result


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--root', type=Path, required=True)
    parser.add_argument('--manifest', type=Path, required=True)
    parser.add_argument('--output', type=Path)
    parser.add_argument('--reuse-build', type=Path)
    args = parser.parse_args()
    result = verify(args.root, args.manifest, output=args.output, reuse_build=args.reuse_build)
    print(result)
    raise SystemExit(0 if result['status'] == 'passed' else 1)
