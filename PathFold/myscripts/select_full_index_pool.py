#!/usr/bin/env python3
"""Run budgeted selection without restricting candidates to a measured subset.

Missing costs remain explicit; provisional solutions and finite-model bounds
are separated from a full-workload certificate. No manual solution is an input.
"""
import argparse
import copy
from fractions import Fraction
import json
from pathlib import Path

if __package__:
    from .estimate_native_index_costs import known_problem
    from .evaluate_index_candidates import evaluate_cost_profile, inventory
    from .index_selection_frontier import analyze_frontier
    from .select_index_candidates import candidate_universe_ids, candidate_coverage
else:
    from estimate_native_index_costs import known_problem
    from evaluate_index_candidates import evaluate_cost_profile, inventory
    from index_selection_frontier import analyze_frontier
    from select_index_candidates import candidate_universe_ids, candidate_coverage


def select_budgets(enumeration, profile, universe, budgets, *, mapping='exact',
                   max_nodes=10000, max_heuristic_evaluations=10000, target_ratio='0.95'):
    if not budgets:
        raise ValueError('At least one explicit storage budget is required')
    expected, _ = candidate_universe_ids(universe, mapping)
    ids = {c['id'] for c in enumeration['candidates']}
    if ids != set(expected.values()):
        raise ValueError('Enumeration must retain exactly the full declared candidate universe')
    if profile.get('objective_policy') != 'query_only' or profile.get('mode', 'plans') != 'plans':
        raise ValueError('Full pool workflow requires complete-query plans and query_only objective')
    evaluation = evaluate_cost_profile(enumeration, profile)
    problem, unknown_baselines = known_problem(enumeration, profile, evaluation)
    if problem is None:
        return {'status': 'needs_cost_or_feasibility_contract', 'evaluation': evaluation,
                'candidate_ids': sorted(ids), 'budgets': [], 'manual_inputs': False}
    coverage = candidate_coverage(problem, universe, mapping=mapping, evaluation=evaluation)
    _, workload, _, _, _, _ = inventory(enumeration)
    unresolved = coverage['unresolved_no_costed_plan_candidate_ids']
    rows = []
    for budget in budgets:
        if isinstance(budget, bool) or not isinstance(budget, int) or budget < 0:
            raise ValueError('Budgets must be nonnegative integer bytes')
        model = copy.deepcopy(problem)
        model['budget_bytes'] = budget
        frontier = analyze_frontier(model, candidate_universe=sorted(ids),
            workload_universe=sorted(workload), cost_unit=profile['cost_unit'],
            unresolved_baseline_queries=unknown_baselines, unresolved_candidates=unresolved,
            contract={'units_consistent': True, 'costs_nonnegative': True,
                'workload_universe_complete': True, 'candidate_universe_complete': True,
                'dependencies_complete': True, 'conflicts_complete': True, 'storage_additive': True},
            max_nodes=max_nodes, max_heuristic_evaluations=max_heuristic_evaluations, target_ratio=target_ratio)
        rows.append({'budget_bytes': budget, 'frontier': frontier})
    return {'status': 'provisional_full_inventory_selection', 'candidate_coverage': coverage,
        'evaluation': evaluation, 'budgets': rows, 'manual_inputs': False,
        'measurement_membership_used_for_selection': False,
        'cost_unit': profile['cost_unit'], 'cost_context': copy.deepcopy(profile['context']),
        'full_workload_certified': all(row['frontier']['target_reached_for_declared_completion_model'] for row in rows),
        'actual_speedup_measured': False}


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--enumeration', required=True)
    parser.add_argument('--cost-profile', required=True)
    parser.add_argument('--candidate-universe', required=True)
    parser.add_argument('--candidate-universe-mapping', choices=['exact', 'native-suffix'], default='exact')
    parser.add_argument('--budgets-mib', default='0,1,4,16,64,128,256')
    parser.add_argument('--max-nodes', type=int, default=10000)
    parser.add_argument('--max-heuristic-evaluations', type=int, default=10000)
    parser.add_argument('--target-ratio', default='0.95')
    parser.add_argument('--output', required=True)
    args = parser.parse_args(argv)
    read = lambda name: json.loads(Path(name).read_text(), parse_float=str)
    budgets = [Fraction(value) * 1024 * 1024 for value in args.budgets_mib.split(',')]
    if any(value < 0 or value.denominator != 1 for value in budgets):
        parser.error('Every MiB budget must represent a nonnegative integer number of bytes')
    result = select_budgets(read(args.enumeration), read(args.cost_profile), read(args.candidate_universe),
        [int(value) for value in budgets], mapping=args.candidate_universe_mapping,
        max_nodes=args.max_nodes, max_heuristic_evaluations=args.max_heuristic_evaluations,
        target_ratio=args.target_ratio)
    out = Path(args.output)
    out.mkdir(parents=True, exist_ok=True)
    for row in result['budgets']:
        folder = out / str(row['budget_bytes'])
        folder.mkdir(exist_ok=True)
        (folder / 'frontier.json').write_text(json.dumps(row['frontier'], indent=2) + '\n')
    (out / 'result.json').write_text(json.dumps(result, indent=2) + '\n')
    summary = {'status': result['status'], 'full_workload_certified': result.get('full_workload_certified', False),
        'budgets': [{'bytes': row['budget_bytes'], 'selected': row['frontier']['incumbent']['selected'],
            'known_model_ratio': row['frontier']['known_model_bound']['ratio'],
            'global_ratio': row['frontier']['global_ratio_lower_bound']} for row in result['budgets']]}
    print(json.dumps(summary))
    return 0 if result.get('full_workload_certified') else 2


if __name__ == '__main__':
    raise SystemExit(main())
