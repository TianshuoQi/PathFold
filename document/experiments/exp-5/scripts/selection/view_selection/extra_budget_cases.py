"""Solve budgets and methods on a priced model and write their measure cases.

Usage: extra_budget_cases.py <dataset> <budgets_mb,...> <methods,...> <problem.json> <case_root>

A case reuses an earlier measurement only when the whole physical selection is
identical and its measured allocation fits the budget; the measurements of the
published small-budget grid and of every case root under lazy-pricing/<dataset>
are candidates. Every other configuration is left for measure.py, run with
VIEW_SELECTION_CASE_ROOT=<case_root>.
"""
import os
import json
from pathlib import Path
import sys

from selection.select import ALL_METHODS, digest, solve_budgets

dataset, budgets, methods = sys.argv[1], sys.argv[2], sys.argv[3]
problem_path, root = Path(sys.argv[4]), Path(sys.argv[5])
budgets = sorted(int(b) * 1_000_000 for b in budgets.split(','))
methods = tuple(methods.split(','))
campaign = Path(os.environ.get('VIEW_SELECTION_RUNS', 'selection/runs')).resolve() / 'view-selection-campaign'
grid = campaign / 'small-budgets' / dataset
history = {'lsqb': 'hotspot', 'ldbc-bi': 'history-covered'}[dataset]


def read(path):
    return json.loads(Path(path).read_text())


def write(path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
    pending = path.with_suffix('.json.tmp')
    pending.write_text(json.dumps(value, ensure_ascii=False, indent=2) + '\n')
    pending.replace(path)


problem = read(problem_path)
demand = problem.get('cost_coverage', {}).get('demand_budget_bytes')
if demand is not None and demand < max(budgets):
    raise ValueError('The model was priced for a smaller demand budget')
summary = solve_budgets(problem, budgets, root / 'decisions', workers=1, time_limit=3600, methods=methods)
assert all(row['selection_status'] == 'completed' for row in summary), summary

measured = {}
sources = [grid / 'results.json', *sorted((campaign / 'lazy-pricing' / dataset).glob('*/results.json'))]
for source in sources:
    # Averages of a random history are weighted by other counts.
    if source.parent == root or source.parent.name.startswith('random-'):
        continue
    for row in read(source)['results']:
        if row.get('status') == 'passed':
            measured.setdefault(tuple(sorted(row['selected'])), []).append(dict(row, reused_from=str(source)))

cases = []
for budget in budgets:
    for method in methods:
        path = root / 'decisions' / str(budget) / ALL_METHODS[method] / 'deployment-selection.json'
        certificate = read(path)
        selected = certificate['selected']
        case = dict(dataset=dataset, history=history, budget_bytes=budget, method=ALL_METHODS[method],
                    selected=selected, configuration_id=digest(selected)[:20], decision=str(path),
                    estimated_storage_bytes=int(certificate['size_bytes']), model=str(problem_path))
        reusable = [r for r in measured.get(tuple(sorted(selected)), ()) if r['actual_storage_bytes'] <= budget]
        if reusable:
            case['reused'] = reusable[0]
        cases.append(case)
write(root / 'cases.json', dict(dataset=dataset, history=history, model=str(problem_path),
                               baseline=read(grid / 'cases.json')['baseline'], cases=cases))
for c in cases:
    print(json.dumps([c['budget_bytes'] // 10**6, c['method'], len(c['selected']),
                      c['estimated_storage_bytes'], 'reused' in c, c['configuration_id']]))
