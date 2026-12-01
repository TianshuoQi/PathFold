"""Publish completed LSQB history experiments, preserving failed cases."""
import argparse
import csv
from fractions import Fraction
from pathlib import Path

from .history import sha
from .indexed import config, read
from .select import save


def collect(root):
    root = Path(root).resolve()
    profiles, rows, hashes, engines, models = {}, [], {}, set(), []
    def load(path):
        hashes[str(path)] = sha(path)
        return read(path)
    for distribution in ('uniform', 'hotspot'):
        folder = root / distribution
        cfg = config(folder)
        load(folder / 'experiment.json')
        design = load(folder / 'prepare/history-design.json')
        if design['distribution'] != distribution or design['frequency_design_uses_timings']:
            raise ValueError('Invalid simulated-history provenance')
        if sha(design['trace_file']) != design['trace_sha256']:
            raise ValueError('Simulated request sequence changed')
        job = load(folder / 'prepare/job.json')
        counts = {q['id']: sum(e['count'] for e in q['executions']) for q in job['queries']}
        if counts != design['counts'] or sum(counts.values()) != design['total_requests']:
            raise ValueError('History and executed workload weights differ')
        generation = load(folder / 'plans/generation-summary.json')
        problem = load(folder / 'estimated/problem.json')
        for query in problem['queries']:
            if Fraction(query['frequency']) != Fraction(counts[query['id']], design['total_requests']):
                raise ValueError('Selection weights differ from simulated history')
        models.append({'candidates': problem['candidates'], 'queries': [
            {k: q[k] for k in ('id', 'baseline_cost', 'plans')} for q in problem['queries']]})
        if problem['execution_policy']['runtime_measurements_used_for_selection']:
            raise ValueError('History experiment selection cannot use query timings')
        selections = load(folder / 'selection/selection-summary.json')
        automatic = load(folder / 'measurement/results.json')
        manual = load(folder / 'manual/results.json')
        expected = {(b, 'plan-approx' if m == 'greedy' else 'plan-exact')
                    for b in cfg['budgets'] for m in cfg['methods']}
        if (len(automatic) != len(expected) or len(selections) != len(expected) or len(manual) != 1 or
                {(r['budget_bytes'], r['method']) for r in automatic} != expected or
                {(r['budget_bytes'], r['method']) for r in selections} != expected):
            raise ValueError('Incomplete requested experiment cases: ' + distribution)
        decisions = []
        for budget, method in sorted(expected):
            target = folder / 'selection' / str(budget) / method
            certificate = load(target / 'selection.json')
            deployment = load(target / 'deployment-selection.json')
            proof = certificate.get('statistics', {})
            if method == 'plan-exact' and (proof.get('status') != 'OPTIMAL' or
                    proof.get('strict_improvement_status') != 'INFEASIBLE'):
                raise ValueError('Exact selection lacks a complete optimality certificate')
            decisions.append({'budget_bytes': budget, 'method': method,
                'selected': deployment['selected'], 'query_plans': deployment['query_plans'],
                'optimality_status': proof.get('status'),
                'strict_improvement_status': proof.get('strict_improvement_status')})
        bases = load(folder / 'baseline/completed.json')
        total = design['total_requests']
        baseline_ms = sum(e['count'] * bases[e['id']]['median_ms']
                          for q in job['queries'] for e in q['executions']) / total
        engines.add(cfg['engine_digest'])
        profiles[distribution] = {'design': design, 'query_count': len(counts),
            'candidate_count': generation['candidate_count'],
            'complete_plans': generation['pending_plan_count'],
            'budget_admission': generation['budget_admission'],
            'runs': cfg['runs'], 'warmup': cfg['warmup'], 'engine_digest': cfg['engine_digest'],
            'selection_quality': selections, 'decisions': decisions,
            'estimated_model': str(folder / 'estimated/problem.json')}
        for field, records in (('automatic', automatic), ('fixed-manual', manual)):
            for record in records:
                okay = record['status'] == 'complete'
                mean = record['weighted_selected_ms'] / total if okay else None
                build_error, build_log = None, None
                if record.get('failed_candidate'):
                    path = Path(record['directory']) / ('native-build-' + record['failed_candidate'] + '.log')
                    hashes[str(path)] = sha(path)
                    build_log = str(path)
                    messages = [line for line in path.read_text().splitlines()
                                if 'Binder exception:' in line or '"message":' in line]
                    build_error = messages[-1][:2048] if messages else record.get('reason')
                if okay and (record['history_count'] != total or
                        record['qualified_requests'] != len(counts) or record['mismatches']):
                    raise ValueError('A complete measurement lacks full weighted result coverage')
                rows.append({'history': distribution, 'pool': field, 'method': record['method'],
                    'budget_bytes': record['budget_bytes'], 'status': record['status'],
                    'selected_count': record['selected_count'], 'storage_bytes': record['storage_bytes'],
                    'history_count': total, 'request_count': record['requests'],
                    'qualified_requests': record['qualified_requests'],
                    'baseline_mean_ms': baseline_ms, 'selected_mean_ms': mean,
                    'speedup': baseline_ms / mean if mean and okay else None,
                    'simulated_total_seconds': record['weighted_selected_ms'] / 1000 if okay else None,
                    'mismatches': record['mismatches'],
                    'failure_reason': record.get('reason'),
                    'failed_candidate': record.get('failed_candidate'),
                    'build_error': build_error, 'build_log': build_log,
                    'execution_failures': record.get('execution_failures', {}),
                    'source_directory': record['directory']})
    if len(engines) != 1 or models[0] != models[1]:
        raise ValueError('History comparison requires the same engine and unweighted cost model')
    comparisons = []
    for uniform, hot in zip(profiles['uniform']['decisions'], profiles['hotspot']['decisions']):
        if (uniform['budget_bytes'], uniform['method']) != (hot['budget_bytes'], hot['method']):
            raise ValueError('History profiles use different selection cases')
        plans = [{q['query']: q['plan'] for q in d['query_plans']} for d in (uniform, hot)]
        costs = [{q['query']: q.get('cost') for q in d['query_plans']} for d in (uniform, hot)]
        comparisons.append({'budget_bytes': hot['budget_bytes'], 'method': hot['method'],
            'only_uniform': sorted(set(uniform['selected']) - set(hot['selected'])),
            'only_hotspot': sorted(set(hot['selected']) - set(uniform['selected'])),
            'changed_query_plans': sorted(q for q in plans[0] if plans[0][q] != plans[1][q]),
            'changed_unweighted_query_costs': sorted(q for q in costs[0] if costs[0][q] != costs[1][q])})
    return {'date': '2026-11-03', 'dataset': 'lsqb', 'scale': 'SF1',
            'experiment_root': str(root), 'profiles': profiles, 'rows': rows,
            'history_selection_comparison': comparisons,
            'source_sha256': hashes, 'selection_uses_timings': False,
            'histories_share_identical_unweighted_model': True,
            'history_semantics': 'synthetic request sequence; frequency-weighted measured medians; no concurrency or QPS simulation',
            'units': {'mean': 'ms/request', 'storage': 'bytes', 'simulated_total': 'seconds'},
            'failed_cases_have_no_published_selected_latency': True}


def publish(root, output):
    result = collect(root)
    output = Path(output)
    save(output.with_suffix('.json'), result)
    with output.with_suffix('.csv').open('w') as stream:
        writer = csv.DictWriter(stream, fieldnames=list(result['rows'][0]))
        writer.writeheader()
        writer.writerows(result['rows'])
    return result


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--root', type=Path, required=True)
    parser.add_argument('--output', type=Path, required=True)
    args = parser.parse_args()
    result = publish(args.root, args.output)
    print({'profiles': list(result['profiles']), 'cases': len(result['rows']),
           'successful_cases': sum(r['status'] == 'complete' for r in result['rows'])})
