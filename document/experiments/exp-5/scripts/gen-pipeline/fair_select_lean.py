"""Greedy-1k (streamlined, optimize_lean) and OPT with fair timing, written as deployments.

usage: fair_select.py <run-root> <budget_mb,...> [repeats]

Reads <run-root>/select/selections/shared-policy-problem.json. Per budget, in
one process pinned to one CPU by the caller: Greedy (optimize, 10,000
evaluations) and OPT (CP-SAT, one worker, no hint) alternate `repeats` times;
each time is the median. OR-Tools is loaded before any timing. Writes
select-greedy-10k/<budget>/plan-approx and select-opt-1thread/<budget>/plan-exact
(selection.json, deployment-selection.json) and fair-greedy10k-vs-opt.json.
"""
import copy
from fractions import Fraction
import json
import os
from pathlib import Path
import statistics
import sys
import time

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from ortools.sat.python import cp_model  # noqa: E402,F401
from selection.exact import solve_exact  # noqa: E402
from selection.optimizer import evaluate, optimize_lean  # noqa: E402
from selection.select import save  # noqa: E402

root = Path(sys.argv[1])
budgets = [int(x) * 1_000_000 for x in sys.argv[2].split(',')]
repeats = int(sys.argv[3]) if len(sys.argv) > 3 else 3
# PROBLEMS_DIR: one priced model per budget (<budget>.json); otherwise the
# shared model under select/selections.
problems_dir = Path(os.environ['PROBLEMS_DIR']) if os.environ.get('PROBLEMS_DIR') else None
problem = None if problems_dir else json.loads((root / 'select/selections/shared-policy-problem.json').read_text())


def model_for(budget):
    if problems_dir:
        return json.loads((problems_dir / f'{budget}.json').read_text())
    return problem
for folder in ('select-greedy-1k', 'select-opt-1thread'):
    if (root / folder).exists():
        raise SystemExit(f'{root / folder} exists')


def deploy(current, result, target):
    result['execution_policy'] = copy.deepcopy(current.get('execution_policy', {}))
    save(target / 'selection.json', result)
    frozen = evaluate(current, result['selected'])
    frozen['execution_policy'] = copy.deepcopy(current.get('execution_policy', {}))
    frozen['selection_algorithm'] = result['algorithm']
    frozen['selection_certificate_path'] = 'selection.json'
    save(target / 'deployment-selection.json', frozen)


rows = []
for budget in budgets:
    greedy_times, opt_times, greedy, exact = [], [], None, None
    base = model_for(budget)
    for _ in range(repeats):
        current = copy.deepcopy(base)
        current['budget_bytes'] = budget
        started = time.monotonic()
        greedy = optimize_lean(current, max_heuristic_evaluations=1000)
        greedy_times.append(time.monotonic() - started)
        current = copy.deepcopy(base)
        current['budget_bytes'] = budget
        started = time.monotonic()
        exact = solve_exact(current, workers=1, time_limit=3600, hint=())
        opt_times.append(time.monotonic() - started)
    current = copy.deepcopy(base)
    current['budget_bytes'] = budget
    greedy['selection_wall_seconds'] = statistics.median(greedy_times)
    exact['selection_wall_seconds'] = statistics.median(opt_times)
    deploy(current, greedy, root / 'select-greedy-1k' / str(budget) / 'plan-approx')
    deploy(current, exact, root / 'select-opt-1thread' / str(budget) / 'plan-exact')
    stats = exact['statistics']
    rows.append(dict(budget_mb=budget // 1_000_000,
                     greedy1k_seconds=round(statistics.median(greedy_times), 3),
                     opt_seconds=round(statistics.median(opt_times), 3),
                     greedy1k_all=[round(t, 3) for t in greedy_times], opt_all=[round(t, 3) for t in opt_times],
                     greedy_ratio_to_opt=float(Fraction(greedy['objective']) / Fraction(exact['objective']))
                         if Fraction(exact['objective']) else 1.0,
                     greedy_selected=len(greedy['selected']), opt_selected=len(exact['selected']),
                     greedy_size_bytes=str(greedy['size_bytes']), opt_size_bytes=str(exact['size_bytes']),
                     same_objective_as_greedy10k=(str(greedy['objective']) == str(json.loads(
                         (root / 'select-greedy-10k' / str(budget) / 'plan-approx/selection.json').read_text())['objective']))
                         if (root / 'select-greedy-10k' / str(budget) / 'plan-approx/selection.json').exists() else None,
                     opt_proved=stats['status'] == 'OPTIMAL' and stats.get('strict_improvement_status') == 'INFEASIBLE',
                     repeats=repeats))
    print(json.dumps(rows[-1]), flush=True)
save(root / 'fair-greedy1k-vs-opt.json', rows)
