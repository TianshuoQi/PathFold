"""New FRQ baseline: per query, add its indexes one by one.

usage: frq_v2.py <selections-dir> <output-dir> <budget_mb,...>

Queries are visited in decreasing frequency (then ID). For a query, its
indexes (those its rewritings read) are tried in decreasing index frequency
(the total frequency of the queries reading the index), then fewer bytes,
then ID. An index is added when (1) together with the indexes this query has
taken so far, and their dependencies, it still lies inside one legal
rewriting of the query, and (2) the whole selection still fits the budget
without resource or conflict violations. After every index of the query has
been tried, the next query follows. No cost is read; the deployed set is then
evaluated with the same complete-plan objective as every other method.
"""
import copy
from fractions import Fraction
import json
from pathlib import Path
import sys
import time

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from selection.optimizer import _Problem, _bits, evaluate, require_rewrite_model  # noqa: E402
from selection.ranked_baselines import _frequency_owners  # noqa: E402
from selection.select import save  # noqa: E402

source, output = Path(sys.argv[1]), Path(sys.argv[2])
budgets = [int(x) * 1_000_000 for x in sys.argv[3].split(',')]
if output.exists():
    raise SystemExit('Use a fresh output directory')
# A directory of per-budget models (<budget>.json) or a selections directory
# holding one shared model.
per_budget = not (source / 'shared-policy-problem.json').exists()
problem = None if per_budget else json.loads((source / 'shared-policy-problem.json').read_text())


def select(current):
    started = time.monotonic()
    model = _Problem(current)
    _, scores, _ = _frequency_owners(current, model)
    frequencies = {qid: frequency for qid, frequency, _, _ in model.queries}
    order = sorted(current['queries'], key=lambda q: (-frequencies[q['id']], q['id']))
    selected, ranking = 0, []
    for rank, query in enumerate(order, 1):
        qid = query['id']
        plans = [*query.get('plans', []), *query.get('unpriced_plans', [])]
        closures = [model.closure(model.mask(p.get('requires', []))) for p in plans]
        reads = 0
        for plan in plans:
            reads |= model.mask(plan.get('explicit_views', plan.get('requires', [])))
        candidates = sorted((model.ids[i] for i in _bits(reads)),
                            key=lambda c: (-scores[c], model.size(model.mask([c])), c))
        taken, added, tried = 0, [], []
        for cid in candidates:
            proposal = taken | model.closure(model.mask([cid]))
            if not any(proposal & ~closure == 0 for closure in closures):
                tried.append(dict(candidate=cid, accepted=False, reason='no_legal_rewriting_with_previous'))
                continue
            if model.violations(selected | proposal):
                tried.append(dict(candidate=cid, accepted=False, reason='budget_or_constraint'))
                continue
            new = proposal & ~selected
            taken, selected = proposal, selected | proposal
            added += [model.ids[i] for i in _bits(new)]
            tried.append(dict(candidate=cid, accepted=True, added_bytes=str(model.size(new))))
        ranking.append(dict(query_id=qid, rank=rank, frequency=str(frequencies[qid]),
                            candidates=len(candidates), taken=[model.ids[i] for i in _bits(taken)],
                            added_candidates=added, attempts=tried))
    seconds = time.monotonic() - started
    chosen = [model.ids[i] for i in _bits(selected)]
    result = evaluate(model, chosen)
    if not result['feasible']:
        raise AssertionError('FRQ returned an infeasible deployment')
    result.update(algorithm='frequency_index_coverage_v2', selection_status='completed',
                  optimal=False, optimal_for_supplied_plans=False, ranking=ranking,
                  certificate=dict(proof='none',
                      ranking_policy='descending_query_frequency_then_query_id',
                      index_policy='descending_index_frequency_then_bytes_then_id',
                      admission='inside_one_legal_rewriting_with_previous_indexes_of_the_query_and_fits'),
                  selection_wall_seconds=seconds)
    return result


rows = []
for budget in budgets:
    current = json.loads((source / f'{budget}.json').read_text()) if per_budget else copy.deepcopy(problem)
    current['budget_bytes'] = budget
    require_rewrite_model(current)
    result = select(current)
    target = output / str(budget) / 'frequency-index-coverage'
    result['execution_policy'] = copy.deepcopy(current.get('execution_policy', {}))
    save(target / 'selection.json', result)
    frozen = evaluate(current, result['selected'])
    frozen['execution_policy'] = copy.deepcopy(current.get('execution_policy', {}))
    frozen['selection_algorithm'] = result['algorithm']
    frozen['selection_certificate_path'] = 'selection.json'
    save(target / 'deployment-selection.json', frozen)
    baseline = sum(Fraction(q['frequency']) * Fraction(str(q['baseline_cost']))
                   for q in current['queries'])
    objective = Fraction(result['objective'])
    rows.append(dict(budget_bytes=budget, selected=len(result['selected']), size_bytes=str(frozen.get('size_bytes')),
                     model_speedup=float(baseline / (baseline - objective)),
                     rewritten_queries=sum(1 for q in frozen['query_plans'] if q['plan']),
                     seconds=round(result['selection_wall_seconds'], 3)))
    print(json.dumps(rows[-1]), flush=True)
save(output / 'summary.json', rows)
