"""Audit budgeted manual-to-automatic query-cost coverage without changing either pool.

For every dependency-closed manual configuration, require an automatic plan
whose cost is no greater for EACH query, and minimize the required automatic
storage. This is a finite-model coverage test, not a semantic equivalence proof
or a runtime experiment. Full materialized-value checks are separate evidence.
"""
import argparse
from fractions import Fraction as F
from pathlib import Path

from .history import read, save, sha, write_csv
from .optimizer import _Problem, _bits


def manual_patterns(problem):
    model = _Problem(problem)
    if model.n > 20:
        raise ValueError('Exhaustive audit is limited to 20 manual units')
    groups, feasible = {}, 0
    for mask in range(1 << model.n):
        if model.closure(mask) != mask or any(model.conflicts[i] & mask for i in _bits(mask)):
            continue
        feasible += 1
        target = tuple((qid, str(min([baseline] + [cost for cost, _, required in plans
                       if required & mask == required])))
                       for qid, _, baseline, plans in model.queries)
        size = model.size(mask)
        group = groups.setdefault(target, {'configurations': 0, 'minimum_manual_bytes': size,
                                           'representative_mask': mask})
        group['configurations'] += 1
        if (size, mask) < (group['minimum_manual_bytes'], group['representative_mask']):
            group.update(minimum_manual_bytes=size, representative_mask=mask)
    return model, groups, feasible


def minimal_bundles(model, targets):
    """Threshold first, then retain an antichain of closed requirements."""
    families = {}
    for qid, _, baseline, plans in model.queries:
        limit = F(targets[qid])
        if baseline <= limit:
            continue
        masks = sorted({required for cost, _, required in plans if cost <= limit},
                       key=lambda mask: (mask.bit_count(), mask))
        kept = []
        for mask in masks:
            if not any(previous & mask == previous for previous in kept):
                kept.append(mask)
        families[qid] = kept
    return families


def minimum_cover(model, targets, *, timeout=60, evidence=None):
    from ortools.sat.python import cp_model
    if any(s.denominator != 1 for s in model.sizes):
        raise ValueError('This storage audit requires exact integer-byte estimates')
    families = minimal_bundles(model, targets)
    cp = cp_model.CpModel()
    x = [cp.new_bool_var(cid) for cid in model.ids]
    space = sum(int(s) * v for s, v in zip(model.sizes, x))
    if sum(model.sizes) >= 2**62:
        raise ValueError('Storage coefficients exceed the supported exact integer range')
    for i in range(model.n):
        for j in _bits(model.prerequisites[i]):
            cp.add(x[i] <= x[j])
        for j in _bits(model.conflicts[i]):
            cp.add(x[i] + x[j] <= 1)
    # Equal bundle families need only one constraint, even for distinct params.
    for number, family in enumerate(sorted({tuple(v) for v in families.values()})):
        choices = []
        for k, mask in enumerate(family):
            y = cp.new_bool_var(f'plan_{number}_{k}')
            for i in _bits(mask):
                cp.add(y <= x[i])
            choices.append(y)
        cp.add_bool_or(choices)
    cp.minimize(space)
    engine = cp_model.CpSolver()
    engine.parameters.num_search_workers = 1
    engine.parameters.max_time_in_seconds = timeout
    status = engine.solve(cp)
    result = {'status': engine.status_name(status), 'response': engine.response_stats(),
              'scope': 'Per-query estimated cost thresholds, dependencies/conflicts and estimated bytes only'}
    if status == cp_model.INFEASIBLE:
        return result
    if status != cp_model.OPTIMAL:
        raise RuntimeError('Minimum storage not proved: ' + engine.status_name(status))
    selected = [cid for cid, variable in zip(model.ids, x) if engine.value(variable)]
    mask = model.mask(selected)
    size = model.size(mask)
    if model.closure(mask) != mask or any(model.conflicts[i] & mask for i in _bits(mask)):
        raise AssertionError('Independent dependency/conflict check failed')
    if int(size) != engine.value(space):
        raise AssertionError('Independent storage calculation disagrees with solver')
    contradiction = cp.clone()
    contradiction.clear_objective()
    contradiction.add(space < int(size))
    checker = cp_model.CpSolver()
    checker.parameters.num_search_workers = 1
    checker.parameters.max_time_in_seconds = timeout
    check_status = checker.solve(contradiction)
    if check_status != cp_model.INFEASIBLE:
        raise RuntimeError('Strictly smaller storage was not disproved')
    witnesses = []
    for qid, _, baseline, plans in model.queries:
        candidates = [(cost, pid, required) for cost, pid, required in plans
                      if required & mask == required and cost <= F(targets[qid])]
        if baseline <= F(targets[qid]):
            witnesses.append({'query': qid, 'plan': None, 'cost': str(baseline), 'requires': []})
        elif candidates:
            cost, pid, required = min(candidates)
            witnesses.append({'query': qid, 'plan': pid, 'cost': str(cost),
                              'requires': [model.ids[i] for i in _bits(required)]})
        else:
            raise AssertionError('Solver result fails independent plan coverage check')
    result.update(minimum_automatic_bytes=str(size), selected=selected, query_witnesses=witnesses,
                  strict_smaller_storage_status=checker.status_name(check_status))
    if evidence:
        evidence = Path(evidence)
        evidence.mkdir(parents=True, exist_ok=True)
        cp.export_to_file(str(evidence / 'minimum-space.pbtxt'))
        contradiction.export_to_file(str(evidence / 'strictly-smaller.pbtxt'))
    return result


def audit(output, destination, *, timeout=60):
    output, destination = Path(output).resolve(), Path(destination).resolve()
    if destination.exists():
        raise ValueError('Use a new audit output directory')
    destination.mkdir(parents=True)
    auto_path, manual_path = output / 'automatic/problem.json', output / 'manual/problem.json'
    auto, manual = read(auto_path), read(manual_path)
    if auto.get('cost_unit') != manual.get('cost_unit'):
        raise ValueError('Cost units differ')
    am, (mm, patterns, feasible) = _Problem(auto), manual_patterns(manual)
    if {q[0] for q in am.queries} != {q[0] for q in mm.queries}:
        raise ValueError('Query universes differ')
    auto_queries = {q[0]: q for q in am.queries}
    for qid, frequency, baseline, _ in mm.queries:
        if auto_queries[qid][1:3] != (frequency, baseline):
            raise ValueError('Baselines or frequencies differ: ' + qid)
    report = {'status': 'running', 'input_sha256': {str(p): sha(p) for p in (auto_path, manual_path)},
              'all_manual_subsets': 1 << mm.n, 'dependency_closed_manual_configurations': feasible,
              'distinct_query_cost_patterns': len(patterns), 'patterns': [],
              'semantic_embedding_proved': False, 'actual_storage_embedding_proved': False,
              'performance_remeasured': False}
    for number, (target, group) in enumerate(sorted(patterns.items())):
        folder = destination / 'certificates' / str(number)
        result = minimum_cover(am, dict(target), timeout=timeout, evidence=folder)
        threshold = group['minimum_manual_bytes']
        result.update(pattern=number, targets=dict(target), manual_configuration_count=group['configurations'],
                      minimum_manual_bytes=str(threshold),
                      representative_manual_selected=[mm.ids[i] for i in _bits(group['representative_mask'])],
                      covers_smallest_manual_configuration=(result['status'] == 'OPTIMAL' and
                          F(result['minimum_automatic_bytes']) <= threshold))
        report['patterns'].append(result)
        if number % 32 == 0:
            save(destination / 'report.json', report)
            print({'completed_patterns': number + 1, 'total': len(patterns)}, flush=True)
    by_target = {tuple(sorted(p['targets'].items())): p for p in report['patterns']}
    selected = []
    for budget in read(output / 'session.json')['budgets_bytes']:
        s = read(output / f'manual/selection/{budget}/plan-exact/selection.json')
        key = tuple(sorted((q['query'], q['cost']) for q in s['query_plans']))
        witness = by_target[key]
        selected.append({'budget_bytes': budget, 'manual_selected_bytes': s['size_bytes'],
                         'minimum_automatic_bytes': witness.get('minimum_automatic_bytes'),
                         'all_query_cost_thresholds_fit_budget': witness['status'] == 'OPTIMAL' and
                             F(witness['minimum_automatic_bytes']) <= budget,
                         'pattern': witness['pattern'], 'selected': witness.get('selected', [])})
    failures = [p for p in report['patterns'] if not p['covers_smallest_manual_configuration']]
    report.update(status='completed', per_query_cost_preserving_embedding_for_all_estimated_budgets=not failures,
                  failed_cost_patterns=len(failures), selected_budget_configurations=selected,
                  limitation='Threshold failures disprove per-query cost-preserving embedding, not necessarily aggregate weighted-objective dominance. No universal semantic or actual-byte guarantee follows from passing numeric thresholds.')
    save(destination / 'report.json', report)
    write_csv(destination / 'selected-budget-coverage.csv', selected)
    write_csv(destination / 'pattern-summary.csv', [{k: p.get(k) for k in
        ('pattern', 'manual_configuration_count', 'minimum_manual_bytes', 'minimum_automatic_bytes',
         'covers_smallest_manual_configuration', 'representative_manual_selected')} for p in report['patterns']])
    print({'status': report['status'], 'patterns': len(patterns), 'failed': len(failures), 'budgets': selected}, flush=True)
    return report


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--experiment', type=Path, required=True)
    parser.add_argument('--output', type=Path, required=True)
    parser.add_argument('--timeout', type=int, default=60)
    args = parser.parse_args()
    audit(args.experiment, args.output, timeout=args.timeout)


if __name__ == '__main__':
    main()
