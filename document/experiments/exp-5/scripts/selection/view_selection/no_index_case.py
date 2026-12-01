"""Write a measure case for the empty selection: the no-index baseline under the grid protocol.

Usage: no_index_case.py <dataset> <case_root>

measure.py then builds nothing, runs every logged query through the same
runner, rewrite mode, CPU pinning and repetitions as the grid configurations,
and reports its weighted average. The published baseline (a separate earlier
session) stays in cases.json as `baseline` for reference only.
"""
import os
import json
from pathlib import Path
import sys

from selection.optimizer import evaluate
from selection.select import digest

dataset, root = sys.argv[1], Path(sys.argv[2])
campaign = Path(os.environ.get('VIEW_SELECTION_RUNS', 'selection/runs')).resolve() / 'view-selection-campaign'
history = {'lsqb': 'hotspot', 'ldbc-bi': 'history-covered'}[dataset]
smallest = {'lsqb': 1_000_000, 'ldbc-bi': 8_000_000}[dataset]


def write(path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
    pending = path.with_suffix('.json.tmp')
    pending.write_text(json.dumps(value, ensure_ascii=False, indent=2) + '\n')
    pending.replace(path)


problem = json.loads((campaign / 'single-part' / dataset / 'problem.json').read_text())
problem['budget_bytes'] = smallest
decision = evaluate(problem, [])
assert decision['feasible'] and all(row['plan'] is None for row in decision['query_plans'])
path = root / 'decisions' / 'no-index' / 'deployment-selection.json'
write(path, decision)
grid = json.loads((campaign / 'small-budgets' / dataset / 'cases.json').read_text())
# The budget only guards the measured allocation; an empty catalog must stay below it.
write(root / 'cases.json', dict(dataset=dataset, history=history, model='empty selection',
    baseline=grid['baseline'], cases=[dict(dataset=dataset, history=history, budget_bytes=smallest,
        method='no-index', selected=[], configuration_id=digest([])[:20], decision=str(path),
        estimated_storage_bytes=0)]))
print('wrote', root / 'cases.json')
