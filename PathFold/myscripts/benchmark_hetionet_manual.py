#!/usr/bin/env python3
"""Build the unmodified fixed Hetionet manual index set and benchmark it.

Deduplicate byte-identical build definitions, never select a budget-dependent
manual subset. The archived optimized queries run with the production implicit
rewriter enabled. A second explicit-prefix policy uses exactly the same physical
manual views, avoiding ambiguity about automatic rewrite matching and overhead.
Both policies must match full typed original-query results. All setup is in an
owned database clone; source data and manual files are read-only.
"""
import argparse
from fractions import Fraction as F
import hashlib
import json
import os
from pathlib import Path
import re
import statistics
import subprocess

if __package__:
    from .manual_index_catalog import statements
    from .measure_index_runtime import (EngineGuard, allocation_snapshot, clone_owned_database,
        dump, fingerprint, materialize_native, normalize_owned_clone, snapshot, stable_signature,
        run_batch)
    from .index_source_baseline_reference import SourceBaselineReference
else:
    from manual_index_catalog import statements
    from measure_index_runtime import (EngineGuard, allocation_snapshot, clone_owned_database,
        dump, fingerprint, materialize_native, normalize_owned_clone, snapshot, stable_signature,
        run_batch)
    from index_source_baseline_reference import SourceBaselineReference


def file_hash(path):
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def manual_inputs(root, enumeration):
    builds, queries, files = {}, [], {}
    for query in sorted(enumeration['input']['queries'], key=lambda q: q['template_id']):
        name = query['template_id']
        index = root / 'index/hetionet' / name / 'index.cypher'
        optimized = root / 'optimized/hetionet' / name / 'query.cypher'
        baseline = root / 'baseline/hetionet' / (name + '.cypher')
        # Same full workload as the automatic experiment, including the seven
        # archived baseline-only requests. Never filter easy or difficult queries.
        if baseline.read_text().strip().rstrip(';') != query['cypher'].strip().rstrip(';'):
            raise ValueError('Manual and upstream baseline text differ: ' + name)
        files[str(baseline)] = file_hash(baseline)
        files[str(optimized)] = file_hash(optimized)
        row = {'id': query['id'], 'name': name, 'baseline': query['cypher'],
               'shipped': optimized.read_text(), 'explicit': query['cypher'],
               'requires': [], 'weight': sum(e['count'] for e in query['executions'])}
        if index.exists():
            commands = statements(index.read_text())
            cid = 'manual-' + fingerprint(commands)[:20]
            builds.setdefault(cid, {'commands': commands, 'files': []})['files'].append(str(index))
            files[str(index)] = file_hash(index)
            row['requires'] = [cid]
            fills = [text for text in commands if text.upper().startswith('FILL ')]
            if len(fills) != 1:
                raise ValueError('Expected one fixed prefix FILL per manual file')
            fill = fills[0]
            target = re.search(r'FILL\s+(\w+)\s*\(\s*(\w+)\s*\)', fill, re.I)
            anchor = re.search(r'RETURN\s+(\w+)\.id\s*,', fill, re.I)
            if not target or not anchor:
                raise ValueError('Unsupported manual target interface')
            depth = len(re.findall(r'\[:', fill))
            matches = [line.strip() for line in query['cypher'].splitlines()
                       if line.strip().upper().startswith('MATCH ')]
            if not 0 < depth < len(matches):
                raise ValueError('Manual definition is not a proper prefix')
            labels = re.findall(r'\[:(\w+)\]', fill)
            prefix_labels = [re.search(r'\[:(\w+)\]', line).group(1) for line in matches[:depth]]
            if labels != prefix_labels:
                raise ValueError('Manual FILL differs from the declared query prefix')
            variable = anchor.group(1)
            remaining = '\n'.join(matches[depth:])
            if '(' + variable not in remaining:
                raise ValueError('Manual anchor is not the residual query boundary')
            remaining = re.sub(r'\(' + re.escape(variable) + r'\)',
                               '(' + variable + ':' + target.group(1) + ')', remaining, count=1)
            total = 'SUM(' + variable + '.' + target.group(2) + ')'
            row['explicit'] = (remaining + '\nRETURN CASE WHEN ' + total
                               + ' IS NULL THEN 0 ELSE ' + total + ' END AS count')
        queries.append(row)
    return {'builds': builds, 'queries': queries, 'source_files_sha256': files,
            'policy': 'Entire original manual set, byte-identical definitions deduplicated; no re-selection',
            'source_root': str(root)}


def summary(raw):
    if not raw.get('ok'):
        raise ValueError('Query failed: ' + str(raw.get('error')))
    signature = stable_signature(raw)
    timed = [F(str(s['elapsed_ms'])) / 1000 for s in raw['samples'] if s['phase'] == 'timed']
    if len(timed) != 5 or sum(s['phase'] == 'warmup' for s in raw['samples']) != 1:
        raise ValueError('Expected exactly one warmup and five timed samples')
    return {'signature': list(signature), 'seconds': str(statistics.median(timed)),
            'min_seconds': str(min(timed)), 'max_seconds': str(max(timed))}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--manual-root', type=Path, default=Path(os.environ.get('PATHFOLD_EXPERIMENT_DOCS', 'PathFold-experiment-docs')) / 'NeuG/queries')
    parser.add_argument('--execution-enumeration', type=Path, required=True)
    parser.add_argument('--database', type=Path, required=True)
    parser.add_argument('--output', type=Path, required=True)
    parser.add_argument('--runner', type=Path, default=Path('build/examples/cpp/benchmark_index_queries'))
    parser.add_argument('--build-only', action='store_true')
    parser.add_argument('--source-baseline-reference', type=Path)
    args = parser.parse_args()
    folder, database, runner = args.output.resolve(), args.database.resolve(), args.runner.resolve()
    folder.mkdir(parents=True, exist_ok=True)
    guard, before = EngineGuard(runner), snapshot(database)
    inputs = manual_inputs(args.manual_root.resolve(), json.loads(args.execution_enumeration.read_text()))
    contract = {'inputs': inputs, 'engine': guard.digest, 'dataset': fingerprint(before), 'source': str(database)}
    state_path, sandbox = folder / 'build-state.json', folder / 'sandbox-db'
    if state_path.exists():
        state = json.loads(state_path.read_text())
        if state['contract'] != contract or state['snapshot'] != [list(x) for x in snapshot(sandbox)]:
            raise ValueError('Completed manual build changed')
    else:
        if sandbox.exists():
            raise ValueError('Incomplete build requires a fresh output directory')
        dump(folder / 'frozen-inputs.json', inputs)
        clone_owned_database(database, sandbox, 'fixed original Hetionet manual configuration')
        normalize_owned_clone(runner, sandbox, folder, guard=guard, timeout=1800)
        storage = materialize_native(runner, sandbox, inputs['builds'], inputs['builds'], folder,
                                     guard=guard, timeout=1800)
        state = {'contract': contract, 'storage': storage, 'storage_bytes': sum(s['value'] for s in storage.values()),
                 'snapshot': snapshot(sandbox), 'selected': sorted(inputs['builds'])}
        dump(state_path, state)
    print(json.dumps({'manual_views': len(state['selected']), 'manual_storage_bytes': state['storage_bytes']}), flush=True)
    if args.build_only:
        return
    reference = SourceBaselineReference(args.source_baseline_reference, folder,
        database=database, dataset=fingerprint(before), engine=guard.digest, runs=5, warmup=1,
        query_batch_size=8, max_rows=1000000, timeout=600, retry_policy=None) if args.source_baseline_reference else None
    baselines = {}
    for query in inputs['queries']:
        job = {'id': 'baseline', 'cypher': query['baseline'], 'ordered': False}
        raw = reference.lookup(query['id'], job) if reference else None
        if raw is None:
            raw = run_batch(runner, database, [job], folder, 'original-' + query['id'],
                            runs=5, warmup=1, max_rows=1000000, timeout=600, guard=guard)
        if not raw.get('complete') or raw.get('process_status') != 0:
            raise ValueError('Incomplete original baseline')
        baselines[query['id']] = summary(raw['queries'][0])
    outcomes = {}
    # Do not use measurements to choose between the archived and explicit
    # variants: report both independently as predeclared execution policies.
    for policy in ('shipped', 'explicit'):
        rows = {}
        for start in range(0, len(inputs['queries']), 8):
            group = inputs['queries'][start:start + 8]
            job = {'database': str(sandbox), 'commands': [], 'runs': 5, 'warmup': 1, 'max_rows': 1000000,
                   'queries': [{'id': q['id'], 'cypher': q[policy], 'ordered': False} for q in group]}
            stem = policy + '-' + str(start)
            ip, op = folder / (stem + '-input.json'), folder / (stem + '-output.json')
            dump(ip, job)
            env = dict(os.environ)
            if policy == 'shipped':
                env.pop('NEUG_DISABLE_INDEX_REWRITE', None)
            else:
                env['NEUG_DISABLE_INDEX_REWRITE'] = '1'
            guard.verify()
            with (folder / (stem + '.log')).open('w') as log:
                process = subprocess.run([str(runner), str(ip), str(op)], stdout=log, stderr=subprocess.STDOUT,
                                         timeout=3600, env=env)
            raw = json.loads(op.read_text())
            if process.returncode != 0 or not raw.get('complete'):
                raise ValueError('Incomplete manual query batch')
            for result in raw['queries']:
                measured = summary(result)
                if measured['signature'] != baselines[result['id']]['signature']:
                    rows[result['id']] = {'status': 'result_mismatch', 'baseline': baselines[result['id']], 'policy': measured}
                else:
                    rows[result['id']] = {'status': 'measured', 'baseline': baselines[result['id']], 'policy': measured}
            dump(folder / (policy + '-measurements.json'), rows)
        complete = len(rows) == 26 and all(r['status'] == 'measured' for r in rows.values())
        total_base = sum(F(baselines[q['id']]['seconds']) * q['weight'] for q in inputs['queries'])
        total_policy = sum(F(rows[q['id']]['policy']['seconds']) * q['weight'] for q in inputs['queries'])
        outcomes[policy] = {'status': 'complete' if complete else 'invalid_results',
            'storage_bytes': state['storage_bytes'], 'selected_count': len(state['selected']),
            'weighted_baseline_seconds': str(total_base), 'weighted_policy_seconds': str(total_policy),
            'speedup': str(total_base / total_policy) if complete else None, 'queries': rows}
        dump(folder / 'manual-report.json', outcomes)
    guard.verify(full=True)
    if snapshot(database) != before or any(file_hash(path) != value for path, value in inputs['source_files_sha256'].items()):
        raise ValueError('Source database or manual files changed')
    if reference:
        reference.verify(full=True)
    dump(folder / 'manual-completed.json', {'source_unchanged': True, 'manual_sources_unchanged': True,
        'engine': guard.digest, 'report_sha256': file_hash(folder / 'manual-report.json')})


if __name__ == '__main__':
    main()
