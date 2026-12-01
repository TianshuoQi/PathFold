#!/usr/bin/env python3
"""Replan a synthetic skewed Hetionet history using existing costs and timings.

This program never opens a database or starts a query benchmark. Frequencies
are defined independently of timing results; selection uses estimated work.
"""
import argparse
import copy
import csv
from fractions import Fraction as F
import hashlib
import json
from pathlib import Path
from statistics import median


HOT = {
    '2-01-CbGaD': 30000,
    '3-03-CbGiGaD': 20000,
    '4-01-CbGiGiGaD': 10000,
    '4-02-CbGpBPpGaD': 8000,
    '4-03-CbGpPWpGaD': 7000,
    '3-10-CrCbGaD': 5000,
}
WARM = {
    '2-02-CdGuD', '2-05-CuGdD', '3-01-CbGbCtD', '3-02-CbGeAlD',
    '3-05-CdGdCtD', '3-06-CdGuCtD', '3-11-CtDdGdD', '3-12-CtDdGuD',
    '3-17-CuGdCtD', '3-18-CuGuCtD',
}
METHODS = ('plan-approx', 'plan-exact')
BUDGETS = (1454080, 32000000, 128000000)


def read(path):
    return json.loads(Path(path).read_text(), parse_float=str)


def save(path, value):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(value, ensure_ascii=False, indent=2) + '\n')


def sha(path):
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def write_csv(path, rows):
    with Path(path).open('w') as stream:
        writer = csv.DictWriter(stream, fieldnames=list(rows[0]))
        writer.writeheader()
        writer.writerows(rows)


def prepare(source, output, *, distribution='high-frequency'):
    normalized = read(source / 'enumeration/four-read-history.json')
    problem = read(source / 'estimated/problem.json')
    by_id = {q['id']: q for q in normalized['queries']}
    names = {q['names'][0] for q in by_id.values()}
    assert len(names) == 26 and HOT.keys() <= names and WARM <= names
    assert not HOT.keys() & WARM
    if distribution not in ('high-frequency', 'uniform'):
        raise ValueError('Unknown history distribution')
    counts = ({name: HOT.get(name, 1500 if name in WARM else 500) for name in names}
              if distribution == 'high-frequency' else
              {q['names'][0]: sum(e['count'] for e in q['executions']) for q in by_id.values()})
    total = sum(counts.values())
    if distribution == 'uniform' and len(set(counts.values())) != 1:
        raise ValueError('The archived original history is not uniform')
    history, frequency_rows = [], []
    for q in sorted(by_id.values(), key=lambda q: q['names'][0]):
        name = q['names'][0]
        assert not q['parameter_types']
        assert all(not e['parameters'] for e in q['executions'])
        count = counts[name]
        tier = ('hot' if name in HOT else 'warm' if name in WARM else 'cold') if distribution == 'high-frequency' else 'uniform'
        history.append({'execution_id': name + '-' + distribution,
            'query_id': name, 'shared_query_id': q['id'], 'cypher': q['cypher'],
            'query_sha256': hashlib.sha256(q['cypher'].encode()).hexdigest(),
            'parameters': {}, 'count': count, 'phase': 'performance',
            'synthetic': True, 'tier': tier})
        q['executions'] = [{'id': history[-1]['execution_id'], 'count': count,
                            'parameters': {}, 'template': name}]
        frequency_rows.append({'query': name, 'tier': tier, 'count': count,
            'frequency': str(F(count, total)), 'percent': count * 100 / total,
            'shared_query_id': q['id']})
    design = {'synthetic': True, 'distribution': distribution, 'total_executions': total, 'query_templates': 26,
        'scenario': ('Compound-Gene-Disease discovery; six related hot metapaths, ten warm gene-related queries, ten cold queries'
                     if distribution == 'high-frequency' else 'Original uniform archived workload'),
        'tier_counts': {'hot': 80000, 'warm': 15000, 'cold': 5000} if distribution == 'high-frequency' else {'uniform': total},
        'tier_templates': {'hot': 6, 'warm': 10, 'cold': 10} if distribution == 'high-frequency' else {'uniform': 26},
        'not_observed_traffic': True, 'arrival_timestamps_or_qps': None,
        'frequency_design_uses_latency': False, 'parameters_changed': False,
        'selection_cost_model': 'unchanged estimated_row_work',
        'budgets_bytes': list(BUDGETS), 'candidate_count': 258, 'plan_count': 2769,
        'timing_replay': 'sum_q count_q * existing median latency of the exact frozen query plan; unavailable measurements remain missing',
        'timing_source_priority': ['identical selected set and all frozen plans',
            'same query and exact plan from prior selected-only deployments (median of deployment medians)',
            'same query and exact plan from complete validated groups in the historical all-candidate collector',
            'missing; no substitution with another plan'],
        'source_root': str(source),
        'source_inputs': {rel: sha(source / rel) for rel in
            ['enumeration/four-read-history.json', 'estimated/problem.json',
             'training-full/prepared.json', 'training-full/execution-enumeration.json']}}
    save(output / 'design.json', design)
    save(output / 'history.json', {'dataset': 'hetionet',
        'description': design['scenario'] + '; counts are designed, not observed.',
        'provenance': design, 'history': history})
    normalized['history_metadata'] = {'source': str(output / 'history.json'),
        'sha256': sha(output / 'history.json'), 'rows': 26, 'execution_count': total,
        'synthetic': True, 'parameter_mode': 'shared',
        'frequency_semantics': 'normalized synthetic execution counts, not QPS',
        'candidate_generation_allowed': True, 'original_history': str(source / 'enumeration/four-read-history.json')}
    save(output / 'workload.json', normalized)
    write_csv(output / 'frequencies.csv', frequency_rows)
    for q in problem['queries']:
        q['frequency'] = str(F(counts[by_id[q['id']]['names'][0]], total))
    assert sum(F(q['frequency']) for q in problem['queries']) == 1
    original = read(source / 'estimated/problem.json')
    check = copy.deepcopy(problem)
    for q, old in zip(check['queries'], original['queries']):
        assert q['id'] == old['id']
        q['frequency'] = old['frequency']
    assert check == original, 'Only query frequencies may change'
    save(output / 'estimated/problem.json', problem)
    save(output / 'prepare-validation.json', {'only_frequencies_changed': True,
        'queries': len(problem['queries']), 'candidates': len(problem['candidates']),
        'plans': sum(len(q['plans']) for q in problem['queries']),
        'total_executions': total, 'normalized_frequency_sum': '1',
        'database_executions': 0, 'history_sha256': sha(output / 'history.json'),
        'problem_sha256': sha(output / 'estimated/problem.json')})
    print(json.dumps({'prepared': str(output), 'counts': counts}), flush=True)


def valid_raw_timing(raw, request, cypher, signature):
    """Accept only a complete, exactly matching and result-checked timing group."""
    if not raw.get('complete') or raw.get('process_status') != 0:
        raise ValueError('incomplete_process')
    if len(raw.get('queries', [])) != 1 or len(request.get('queries', [])) != 1:
        raise ValueError('not_one_query')
    if request['queries'][0]['cypher'] != cypher:
        raise ValueError('different_query_text')
    if request.get('index_rewrite_policy') != 'explicit_reads_without_implicit_fill_rewrite_v1':
        raise ValueError('different_rewrite_policy')
    query = raw['queries'][0]
    samples = query.get('samples', [])
    if not query.get('ok') or not samples or any(not s.get('ok') for s in samples):
        raise ValueError('unsuccessful_query')
    if any([s.get('row_count'), s.get('result_sha256'), s.get('schema_sha256')] != signature
           for s in samples):
        raise ValueError('different_typed_result')
    timed = [F(s['elapsed_ms']) / 1000 for s in samples if s['phase'] == 'timed']
    if len(timed) != request['runs'] or len(timed) < 3:
        raise ValueError('incomplete_timed_samples')
    if any(t <= 0 for t in timed):
        raise ValueError('nonpositive_latency')
    return {'seconds': str(median(timed)), 'timed_samples': len(timed),
            'min_seconds': str(min(timed)), 'max_seconds': str(max(timed))}


def replay_total(rows, counts):
    available = [r for r in rows if r.get('seconds') is not None]
    if len({r['query'] for r in rows}) != len(rows) or {r['query'] for r in rows} != set(counts):
        raise ValueError('Replay must cover each query exactly once')
    partial = sum((counts[r['query']] * F(r['seconds']) for r in available), F())
    covered = sum(counts[r['query']] for r in available)
    complete = len(available) == len(counts)
    return {'status': 'complete_replay' if complete else 'missing_plan_timings',
        'covered_queries': len(available), 'total_queries': len(counts),
        'covered_executions': covered, 'total_executions': sum(counts.values()),
        'weighted_seconds': str(partial) if complete else None,
        'covered_weighted_seconds': str(partial),
        'mean_ms': str(partial * 1000 / sum(counts.values())) if complete else None}


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--source', type=Path, required=True)
    parser.add_argument('--output', type=Path, required=True)
    parser.add_argument('--distribution', choices=['high-frequency', 'uniform'], default='high-frequency')
    args = parser.parse_args(argv)
    prepare(args.source.resolve(), args.output.resolve(), distribution=args.distribution)
