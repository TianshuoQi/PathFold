"""Summarize completed selected-configuration query benchmarks."""
import argparse
import csv
from fractions import Fraction as F
from pathlib import Path

from .select import METHODS, read, save


def report(root):
    root = Path(root)
    selections = read(root / 'selection/selection-summary.json')
    if any(row['method'] not in METHODS.values() for row in selections):
        raise ValueError('Only query-rewrite selections belong in this report')
    by_case = {(row['budget_bytes'], row['method']): row for row in selections}
    incomplete = [row for row in selections if row.get('selection_status', 'completed') != 'completed']
    unproved_budgets = {row['budget_bytes'] for row in incomplete if row['method'] == 'plan-exact'}
    manifest_path = root / 'deployment-manifest.json'
    manifest = read(manifest_path) if manifest_path.is_file() else []
    rows, per_query = [], []
    for entry in manifest:
        if entry['method'] not in METHODS.values():
            raise ValueError('Only query-rewrite selections belong in this report')
        model = by_case[(entry['budget_bytes'], entry['method'])]
        if model.get('selection_status', 'completed') != 'completed':
            continue  # Never consume a stale deployment for an unproved exact run.
        measurement = read(Path(entry['measurement_directory']) / 'deployment-report.json')
        if measurement['status'] != 'complete':
            raise ValueError('An incomplete measurement cannot be reported as a full result')
        total_weight = sum((F(q['weight']) for q in measurement['per_template'].values()), F())
        weighted = F(measurement['weighted_policy_seconds'])
        rows.append({'budget_bytes': entry['budget_bytes'], 'method': entry['method'],
            'selection_status': 'completed', 'reason': None,
            'selected_count': len(measurement['selected']),
            'model_storage_bytes': model['storage_bytes'], 'measured_storage_bytes': measurement['storage_bytes'],
            'weighted_total_seconds': str(weighted), 'history_executions': str(total_weight),
            'mean_query_ms': str(weighted * 1000 / total_weight),
            'speedup': measurement['full_workload_speedup'],
            'estimated_weighted_query_cost': model['complete_plan_cost'],
            'complete_plan_gain': model.get('complete_plan_gain'),
            'gain_ratio_to_complete_plan_optimum': (None if entry['budget_bytes'] in unproved_budgets
                                                  else model.get('gain_ratio_to_complete_plan_optimum'))})
        for name, q in measurement['per_template'].items():
            per_query.append({'budget_bytes': entry['budget_bytes'], 'method': entry['method'],
                'query': name, 'count': q['weight'],
                'median_seconds': str(F(q['policy_seconds']) / F(q['weight'])),
                'weighted_seconds': q['policy_seconds']})
    for model in incomplete:
        rows.append({'budget_bytes': model['budget_bytes'], 'method': model['method'],
            'selection_status': model['selection_status'], 'reason': model.get('reason'),
            'selected_count': None, 'model_storage_bytes': None, 'measured_storage_bytes': None,
            'weighted_total_seconds': None, 'history_executions': None, 'mean_query_ms': None,
            'speedup': None, 'estimated_weighted_query_cost': None, 'complete_plan_gain': None,
            'gain_ratio_to_complete_plan_optimum': None})
    if not rows:
        raise ValueError('No completed benchmarks')
    save(root / 'summary.json', {'interpretation': 'Sum of query execution counts times measured median latency', 'results': rows})
    for filename, values in [('summary.csv', rows), ('per-query.csv', per_query)]:
        with (root / filename).open('w') as stream:
            fields = list(values[0]) if values else [
                'budget_bytes', 'method', 'query', 'count', 'median_seconds', 'weighted_seconds']
            writer = csv.DictWriter(stream, fieldnames=fields)
            writer.writeheader(); writer.writerows(values)
    return rows


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--root', type=Path, required=True)
    report(parser.parse_args(argv).root.resolve())
