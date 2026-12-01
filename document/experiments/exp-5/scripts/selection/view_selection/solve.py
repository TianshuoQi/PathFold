"""Solve only new budgets and match identical physical deployments to results."""

from collections import defaultdict
import json
from pathlib import Path
import sys

from selection.select import METHODS, digest, solve_budgets


runs = Path('selection/runs').resolve()
campaign = runs / 'view-selection-campaign'
root = campaign / 'small-budgets'
dataset = sys.argv[1]
budgets = (8, 16, 32, 64, 128) if dataset == 'ldbc-bi' else (2, 4, 6, 8, 16)
budgets = tuple(b * 1_000_000 for b in budgets)
history = {'hetionet': 'preset', 'lsqb': 'hotspot', 'ldbc-bi': 'history-covered'}[dataset]
scope = campaign / 'single-part' / dataset


def read(path):
    return json.loads(path.read_text())


def write(path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
    pending = path.with_suffix('.json.tmp')
    pending.write_text(json.dumps(value, ensure_ascii=False, indent=2) + '\n')
    pending.replace(path)


output = root / dataset
audit = read(scope / 'audit.json')
if dataset == 'ldbc-bi':
    old_decisions = scope / 'decisions'
    old_results = read(scope / 'results.json')['results']
    old_budgets = tuple(int(r['budget_mb'] * 1_000_000) for r in old_results if r['method'] == 'baseline')
    model_path = scope / 'problem.json'
else:
    previous = (campaign / 'hl-timing-v1/hetionet/hetionet' if dataset == 'hetionet'
                else scope / 'lsqb')
    old_decisions = (previous / 'selection/preset/budgets' if dataset == 'hetionet' else scope / 'decisions')
    prior = read(previous / 'results.json')
    old_results = prior['results'] if isinstance(prior, dict) else prior
    old_budgets = tuple(sorted({r['budget_bytes'] for r in old_results}))
    model_path = Path(audit['original_problem']) if dataset == 'hetionet' else scope / 'problem.json'

model = read(model_path)
allowed = {x['id'] for x in model['candidates']}
assert not allowed.intersection(audit['forbidden_candidates']) and not allowed.intersection(audit['dependent_candidates'])
source = read(Path(audit['original_enumeration']))
universe = dict(source, candidates=[x for x in source['candidates'] if x['id'] in allowed],
                uses=[x for x in source['uses'] if set(x.get('candidate_ids', ())) <= allowed],
                conflicts=[x for x in source.get('conflicts', ()) if set(x) <= allowed])
new_budgets = sorted(set(budgets) - set(old_budgets))
summary = solve_budgets(model, new_budgets, output / 'decisions', enumeration=universe,
                       universe_mapping='exact', methods=tuple(METHODS), workers=1, time_limit=3600)
assert len(summary) == len(METHODS) * len(new_budgets) and all(r['selection_status'] == 'completed' for r in summary)
existing = defaultdict(list)
for row in old_results:
    if row['status'] != 'passed':
        continue
    if dataset == 'ldbc-bi':
        if row['method'] == 'baseline':
            existing[()].append(row)
            continue
        old_budget = int(row['budget_mb'] * 1_000_000)
    else:
        old_budget = row['budget_bytes']
    path = old_decisions / str(old_budget) / row['method'] / 'deployment-selection.json'
    existing[tuple(read(path)['selected'])].append(row)

cases = []
for budget in budgets:
    source = old_decisions if budget in old_budgets else output / 'decisions'
    for method in METHODS.values():
        path = source / str(budget) / method / 'deployment-selection.json'
        certificate = read(path)
        selected = certificate['selected']
        assert set(selected) <= allowed
        reusable = [r for r in existing[tuple(selected)] if r['actual_storage_bytes'] <= budget]
        case = dict(dataset=dataset, history=history, budget_bytes=budget, method=method,
                    selected=selected, configuration_id=digest(selected)[:20], decision=str(path),
                    estimated_storage_bytes=int(certificate['size_bytes']))
        if reusable:
            result = next((r for r in reusable if r['method'] == method and
                r.get('budget_bytes', int(r.get('budget_mb', 0) * 1_000_000)) == budget), reusable[0])
            case['reused'] = result
        cases.append(case)
write(output / 'cases.json', dict(dataset=dataset, history=history, model=str(model_path),
                                  baseline=existing[()][0], cases=cases))
print(dataset, 'reused', sum('reused' in c for c in cases), 'new physical sets',
      len({c['configuration_id'] for c in cases if 'reused' not in c}), flush=True)
