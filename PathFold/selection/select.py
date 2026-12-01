"""Compare bundle greedy, exact selection and two static ranking baselines."""
import argparse
import copy
from fractions import Fraction as F
import hashlib
import json
from pathlib import Path
import time

from .coverage import candidate_coverage
from .exact import solve_exact
from .optimizer import evaluate, optimize, require_rewrite_model
from .ranked_baselines import select_frequency_coverage, select_ranked


# The four methods of the established campaigns, which solve and check all of
# them; methods added later are requested by name.
METHODS = {'greedy': 'plan-approx', 'exact': 'plan-exact',
           'frequency': 'frequency-first', 'density': 'single-gain-density'}
EXTRA_METHODS = {'coverage': 'frequency-coverage',
                 'paper_greedy': 'plan-paper-greedy'}
ALL_METHODS = {**METHODS, **EXTRA_METHODS}


def _proved_exact(result):
    return (result.get('optimal_for_supplied_plans') is True and
            result.get('optimal') is True and
            result.get('statistics', {}).get('status') == 'OPTIMAL' and
            result.get('certificate', {}).get('strict_improvement_status') == 'INFEASIBLE')


def read(path):
    return json.loads(Path(path).read_text(), parse_float=str)


# Indentation disables CPython's C JSON encoder. Large artifacts are written
# compactly; small ones stay indented for reading. Parsed content is identical.
READABLE_JSON_LIMIT = 1 << 20


def save(path, value):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    text = json.dumps(value, ensure_ascii=False)
    if len(text) < READABLE_JSON_LIMIT:
        text = json.dumps(value, ensure_ascii=False, indent=2)
    path.write_text(text + '\n')


def digest(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True).encode()).hexdigest()


def solve_budgets(problem, budgets, output, *, enumeration=None,
                  universe_mapping='native-suffix', methods=('greedy', 'exact'),
                  workers=1, time_limit=3600, max_evaluations=100000):
    require_rewrite_model(problem)
    if not methods or set(methods) - set(ALL_METHODS):
        raise ValueError('Supported methods are greedy, paper_greedy, exact, frequency, coverage and density')
    budgets = sorted(set(budgets))
    if not budgets or any(isinstance(b, bool) or not isinstance(b, int) or b < 0 for b in budgets):
        raise ValueError('Budgets must be nonnegative integer bytes')
    output = Path(output)
    session = {'problem_sha256': digest(problem), 'budgets': budgets,
        'methods': sorted(set(methods)), 'workers': workers, 'time_limit': str(F(str(time_limit))),
        'max_heuristic_evaluations': max_evaluations,
        'enumeration_sha256': digest(enumeration), 'universe_mapping': universe_mapping,
        'model': 'query_rewrite_cost', 'branch_and_bound_nodes': 0}
    session_path = output / 'selection-session.json'
    if session_path.exists() and read(session_path) != session:
        raise ValueError('Selection inputs changed; use a fresh output directory')
    save(session_path, session)
    save(output / 'shared-policy-problem.json', problem)
    if enumeration is not None:
        coverage = candidate_coverage(problem, enumeration, mapping=universe_mapping)
        save(output / 'candidate-coverage.json', coverage)
        if coverage['status'] != 'passed_candidate_coverage_only':
            raise ValueError('Incomplete declared candidate coverage: ' + coverage['status'])
    rows = []
    for budget in budgets:
        current = copy.deepcopy(problem)
        current['budget_bytes'] = budget
        folder = output / str(budget)
        save(folder / 'query-rewrite-problem.json', current)
        decisions, incomplete = {}, {}
        # Run the inexpensive baselines before the potentially long exact solve.
        for method in ('greedy', 'frequency', 'coverage', 'density', 'exact'):
            if method not in methods:
                continue
            key = ALL_METHODS[method]
            target = folder / key
            if method in ('greedy', 'paper_greedy'):
                started = time.monotonic()
                result = optimize(current, max_heuristic_evaluations=max_evaluations,
                                  paper_only=(method == 'paper_greedy'))
                result['selection_wall_seconds'] = time.monotonic() - started
            elif method in ('frequency', 'density'):
                result = select_ranked(current, method=method)
            elif method == 'coverage':
                result = select_frequency_coverage(current)
            else:
                started = time.monotonic()
                exact_evidence = {}
                incomplete_path = target / 'incomplete.json'
                incomplete_path.unlink(missing_ok=True)
                try:
                    result = solve_exact(current, output=target, workers=workers,
                        time_limit=time_limit, hint=decisions.get('plan-approx', {}).get('selected', []))
                    exact_evidence = copy.deepcopy(result.get('statistics', {}))
                    if not _proved_exact(result):
                        raise RuntimeError('Exact optimum not established: missing zero-gap proof certificate')
                except RuntimeError as error:
                    if not (str(error).startswith('Exact optimum not established:') or
                            str(error) == 'Strictly-better infeasibility was not established'):
                        raise
                    evidence = read(incomplete_path) if incomplete_path.is_file() else exact_evidence
                    result = dict(selection_status='optimum_not_established',
                        algorithm='exact_integer_cp_sat', selected=None, objective=None,
                        optimal=False, optimal_for_supplied_plans=False,
                        global_rewrite_optimality='not_established', reason=str(error),
                        statistics=evidence, selection_wall_seconds=time.monotonic() - started)
                    save(target / 'selection.json', result)
                    # A prior successful run in this same directory must not
                    # leave a deployable artifact attached to this failed run.
                    (target / 'deployment-selection.json').unlink(missing_ok=True)
                    incomplete[key] = result
                    continue
            result.setdefault('selection_status', 'completed')
            result['execution_policy'] = copy.deepcopy(current.get('execution_policy', {}))
            save(target / 'selection.json', result)
            frozen = evaluate(current, result['selected'])
            if not frozen['feasible']:
                raise AssertionError('Solver returned an infeasible deployment')
            frozen['execution_policy'] = copy.deepcopy(current.get('execution_policy', {}))
            frozen['selection_algorithm'] = result['algorithm']
            frozen['selection_certificate_path'] = 'selection.json'
            save(target / 'deployment-selection.json', frozen)
            decisions[key] = result
        optimum = (F(decisions['plan-exact']['objective'])
                   if 'plan-exact' in decisions and _proved_exact(decisions['plan-exact']) else None)
        for key, result in decisions.items():
            cost = sum((F(q['frequency']) * F(q['cost']) for q in result['query_plans']), F())
            ratio = (str(F(result['objective']) / optimum) if optimum else
                     '1' if optimum == 0 and F(result['objective']) == 0 else None)
            rows.append({'budget_bytes': budget, 'method': key,
                'selection_status': 'completed',
                'optimum_proven': optimum is not None,
                'solver_status': result.get('statistics', {}).get('status'),
                'optimal_for_supplied_plans': result.get('optimal_for_supplied_plans', False),
                'selection_model': 'query_rewrite_cost', 'selected_count': len(result['selected']),
                'storage_bytes': result['size_bytes'], 'complete_plan_gain': result['objective'],
                'complete_plan_cost': str(cost), 'gain_ratio_to_complete_plan_optimum': ratio,
                'certified_ratio': result['guarantee']['certified_ratio'],
                'selection_wall_seconds': result.get('selection_wall_seconds', result.get('statistics', {}).get('wall_seconds'))})
        for key, result in incomplete.items():
            rows.append({'budget_bytes': budget, 'method': key,
                'selection_status': result['selection_status'], 'optimum_proven': False,
                'solver_status': result.get('statistics', {}).get('status'),
                'optimal_for_supplied_plans': False, 'selection_model': 'query_rewrite_cost',
                'selected_count': None, 'storage_bytes': None, 'complete_plan_gain': None,
                'complete_plan_cost': None, 'gain_ratio_to_complete_plan_optimum': None,
                'certified_ratio': None, 'reason': result['reason'],
                'selection_wall_seconds': result['selection_wall_seconds']})
        save(output / 'selection-summary.json', rows)
        print(json.dumps({'budget': budget, 'completed_methods': list(decisions),
                          'incomplete_methods': list(incomplete)}), flush=True)
    return rows


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--problem', type=Path, required=True)
    parser.add_argument('--enumeration', type=Path)
    parser.add_argument('--universe-mapping', choices=['exact', 'native-suffix'], default='native-suffix')
    parser.add_argument('--budgets', default='1454080,32000000,128000000')
    parser.add_argument('--methods', default='greedy,exact',
                        help='Comma-separated greedy, paper_greedy, exact, frequency, coverage, density')
    parser.add_argument('--output', type=Path, required=True)
    parser.add_argument('--workers', type=int, default=1)
    parser.add_argument('--time-limit', type=float, default=3600)
    parser.add_argument('--max-evaluations', type=int, default=100000)
    args = parser.parse_args(argv)
    solve_budgets(read(args.problem), [int(x) for x in args.budgets.split(',')], args.output,
        enumeration=read(args.enumeration) if args.enumeration else None,
        universe_mapping=args.universe_mapping, methods=tuple(args.methods.split(',')),
        workers=args.workers, time_limit=args.time_limit, max_evaluations=args.max_evaluations)
