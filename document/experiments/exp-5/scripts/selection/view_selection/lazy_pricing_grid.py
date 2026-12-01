"""Time eager and on-demand pricing on the frozen grid, then re-solve and compare.

For one dataset this prices the frozen single-part model (prices stripped)
three ways: every plan with an empty store (eager reference on this host);
each budget alone with an empty store (cold on-demand); and the budgets in
ascending order sharing one store (entry reuse). Every priced cost must equal
the frozen model. The chained models are then solved with all four methods and
the selections compared with the published grid decisions.
"""
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import sys
from types import SimpleNamespace

from selection.lazy_pricing import price
from selection.select import METHODS, solve_budgets

runs = Path(os.environ.get('VIEW_SELECTION_RUNS', 'selection/runs')).resolve()
campaign = runs / 'view-selection-campaign'
dataset = sys.argv[1]
stages = sys.argv[2:] or ['eager', 'cold', 'chain', 'solve']
root = campaign / 'lazy-pricing' / dataset
engine = campaign / 'engine-skylake/estimate_index_queries'
frozen_path = campaign / 'single-part' / dataset / 'problem.json'

if dataset == 'lsqb':
    source = runs / 'generated-selection-v17-inputs-2026-11-06/lsqb'
    export = runs / 'hetionet-lsqb-materialized-selection-2026-11-20.X8cW8B'
    inputs = dict(enumeration=source / 'plans/native-enumeration.json',
        prepared=source / 'plans/prepared.json',
        builds=export / 'lsqb-compatibility/native-builds-with-direct-counts.json',
        schema=source / 'catalog/schema.yaml', statistics=source / 'catalog/statistics.json',
        materialized_statistics=export / 'lsqb/materialized-statistics-v2/statistics.json',
        pricing_base_schema=source / 'prepare/schema.yaml', catalog_scope='required_views')
    budgets = (1, 2, 4, 8, 16)
elif dataset == 'ldbc-bi':
    origin = runs / 'ldbc-bi-materialized-selection-2026-11-19.TV1KEV'
    source = origin / 'selection/source'
    inputs = dict(enumeration=source / 'plans/selection-enumeration.json',
        prepared=source / 'plans/prepared.json', builds=source / 'plans/native-builds.json',
        schema=source / 'catalog/schema.yaml', statistics=source / 'catalog/statistics.json',
        materialized_statistics=origin / 'materialized-statistics/statistics.json',
        pricing_base_schema=source / 'prepare/schema.yaml', catalog_scope='materialized')
    budgets = (8, 16, 32, 64, 128)
else:
    raise SystemExit('dataset must be lsqb or ldbc-bi')
budgets = [b * 1_000_000 for b in budgets]


def read(path):
    return json.loads(Path(path).read_text())


def save(path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
    pending = path.with_suffix('.json.tmp')
    pending.write_text(json.dumps(value, ensure_ascii=False, indent=2) + '\n')
    pending.replace(path)


def log(**data):
    print(json.dumps(dict(utc=datetime.now(timezone.utc).isoformat(), dataset=dataset, **data)), flush=True)


frozen = read(frozen_path)
frozen_costs = {q['id']: (q['baseline_cost'], {p['id']: p['cost'] for p in q['plans']})
                for q in frozen['queries']}


def check(problem):
    """Every on-demand price equals the frozen price; the plan universe is unchanged."""
    differences = 0
    for query in problem['queries']:
        baseline, plans = frozen_costs[query['id']]
        differences += query['baseline_cost'] != baseline
        differences += sum(plan['cost'] != plans[plan['id']] for plan in query['plans'])
        if ({p['id'] for p in query['plans']} | {p['id'] for p in query.get('unpriced_plans', [])}
                != set(plans)):
            raise ValueError('Plan universe changed for ' + query['id'])
    if differences:
        raise ValueError(f'{differences} on-demand prices differ from the frozen model')


ledger_path = root / 'grid.json'
ledger = read(ledger_path) if ledger_path.exists() else dict(dataset=dataset, runs={})


def run(name, budget, cache):
    if name in ledger['runs']:
        return ledger['runs'][name]
    output = root / 'runs' / name
    log(stage='pricing_start', run=name, budget=budget)
    summary = price(SimpleNamespace(skeleton=root / 'skeleton.json', engine=engine, cache=cache,
                    output=output, budget=budget, workers=4, batch_size=128, timeout=3600, **inputs))
    check(read(output / 'problem.json'))
    row = {k: summary[k] for k in ('demand_budget_bytes', 'demanded_plans', 'unpriced_undeployable_plans',
           'priced_jobs', 'cache_hits', 'cache_misses', 'engine_batches', 'engine_seconds_total',
           'demand_seconds', 'pricing_wall_seconds', 'total_wall_seconds', 'problem_sha256')}
    row.update(cache=str(cache), problem=str(output / 'problem.json'), prices_equal_frozen=True)
    ledger['runs'][name] = row
    save(ledger_path, ledger)
    log(stage='pricing_done', run=name, **{k: row[k] for k in ('demanded_plans', 'cache_hits',
        'engine_batches', 'pricing_wall_seconds', 'total_wall_seconds')})
    return row


if 'eager' in stages:
    run('eager', None, root / 'caches/eager')
if 'cold' in stages:
    for budget in budgets:
        run(f'cold-{budget}', budget, root / f'caches/cold-{budget}')
if 'chain' in stages:
    for budget in budgets:
        run(f'chain-{budget}', budget, root / 'caches/chain')

if 'solve' in stages:
    published = {}
    for path in (campaign / 'small-budgets' / dataset / 'cases.json',):
        for case in read(path)['cases']:
            published[case['budget_bytes'], case['method']] = case
    comparisons = []
    for budget in budgets:
        problem = read(ledger['runs'][f'chain-{budget}']['problem'])
        folder = root / 'decisions' / f'model-{budget}'
        rows = solve_budgets(problem, [budget], folder, workers=1, time_limit=3600,
                             methods=tuple(METHODS))
        for row in rows:
            decision = read(folder / str(budget) / row['method'] / 'deployment-selection.json')
            old = published.get((budget, row['method']))
            comparisons.append(dict(budget_bytes=budget, method=row['method'],
                selection_status=row['selection_status'], selected=decision['selected'],
                objective=decision['objective'], size_bytes=decision['size_bytes'],
                selection_wall_seconds=row['selection_wall_seconds'],
                decision=str(folder / str(budget) / row['method'] / 'deployment-selection.json'),
                published_selected=old['selected'] if old else None,
                same_as_published=(sorted(old['selected']) == sorted(decision['selected'])) if old else None))
        log(stage='solve_done', budget=budget, methods=len(rows))
    ledger['selections'] = comparisons
    save(ledger_path, ledger)
    log(stage='complete', differing=[(c['budget_bytes'], c['method']) for c in comparisons
                                     if c['same_as_published'] is False])
