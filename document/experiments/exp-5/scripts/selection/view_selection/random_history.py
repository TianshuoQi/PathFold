"""Exp-5 under a random-weight request history.

Usage:
  random_history.py history <dataset> <seed>
  random_history.py cases <dataset> <seed> <budgets_mb,...> <methods,...>

history: every query variant draws one hidden weight from Dirichlet(1), so all
variants have the same prior; 100,000 requests are then sampled independently
from those weights and written as a request log. The selection and the
measured averages read only the counts observed in the log (history.json);
the weights stay in generator.json for audit.

cases: per budget, the on-demand model priced at that budget (cold run) gets
the observed frequencies and is solved; nothing else of the model changes.
A configuration measured before (the same physical selection, with a measured
allocation within the budget) is reused by re-weighting its per-query medians
with the observed counts, and so is the no-index baseline. Every other
configuration is left for measure.py, run with VIEW_SELECTION_CASE_ROOT=<root>
and VIEW_SELECTION_WEIGHTS=<root>/history/history.json.
"""
from collections import Counter
from fractions import Fraction
import os
import hashlib
import json
import math
from pathlib import Path
import random
import sys

from selection.select import ALL_METHODS, digest, solve_budgets

REQUESTS = 100_000
campaign = Path(os.environ.get('VIEW_SELECTION_RUNS', 'selection/runs')).resolve() / 'view-selection-campaign'


def read(path):
    return json.loads(Path(path).read_text())


def write(path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
    pending = path.with_suffix(path.suffix + '.tmp')
    pending.write_text(json.dumps(value, ensure_ascii=False, indent=2) + '\n')
    pending.replace(path)


def history(dataset, seed, root):
    ids = sorted(q['id'] for q in read(campaign / 'lazy-pricing' / dataset / 'skeleton.json')['queries'])
    rng = random.Random(f'{dataset}:{seed}')
    raw = [rng.gammavariate(1.0, 1.0) for _ in ids]
    weights = [w / sum(raw) for w in raw]
    requests = rng.choices(ids, weights=weights, k=REQUESTS)
    log = ''.join(q + '\n' for q in requests)
    folder = root / 'history'
    folder.mkdir(parents=True, exist_ok=True)
    (folder / 'requests.txt').write_text(log)
    counts = Counter(requests)
    write(folder / 'generator.json', dict(dataset=dataset, seed=seed, prior='dirichlet(1) over query variants',
        sampling='100000 independent requests, random.Random(f"{dataset}:{seed}")',
        read_by_selection=False, weights=dict(zip(ids, weights))))
    write(folder / 'history.json', dict(dataset=dataset, seed=seed, source='requests.txt',
        source_sha256=hashlib.sha256(log.encode()).hexdigest(), total_requests=REQUESTS,
        variants=len(ids), observed_variants=len(counts),
        counts={q: counts[q] for q in ids}))
    ranked = sorted(counts.values(), reverse=True)
    print(json.dumps(dict(variants=len(ids), observed=len(counts), max=ranked[0], min=ranked[-1],
                          top3_share=sum(ranked[:3]) / REQUESTS)))


def model_id(oracle, qid):
    return oracle[qid].get('model_query_id') or qid


def weighted(queries, oracle, counts):
    """Frequency-weighted mean of per-query medians; every oracle query must be present."""
    if set(queries) != set(oracle):
        raise ValueError('Measurement does not cover the oracle queries')
    total = sum(counts[model_id(oracle, q)] for q in oracle)
    return sum(counts[model_id(oracle, q)] * float(queries[q]['median_ms']) for q in oracle) / total


def published_roots(dataset):
    """Case roots measured under the original history; random histories are excluded."""
    lazy = campaign / 'lazy-pricing' / dataset
    return [campaign / 'small-budgets' / dataset,
            *(p for p in sorted(lazy.iterdir()) if (p / 'results.json').is_file()
              and not p.name.startswith('random-') and not (p / 'STOPPED').exists())]


def measurement_files(dataset, cid):
    roots = published_roots(dataset)
    for base in roots:   # this campaign's protocol first, latest passed attempt
        for path in sorted((base / 'configurations' / cid).glob('attempt-*/queries/validated.json'), reverse=True):
            yield path
    yield campaign / 'catalogs' / dataset / cid / 'single-part-measurements/validated.json'
    if dataset == 'ldbc-bi':
        yield campaign / 'bi-v2/runtime/configurations' / cid / 'validated.json'


def cases(dataset, seed, budgets, methods, root):
    lazy = campaign / 'lazy-pricing' / dataset
    observed = read(root / 'history' / 'history.json')
    counts = observed['counts']
    total = sum(counts.values())
    assert total == REQUESTS
    oracle_dir = campaign / ('bi-v2/runtime/baseline' if dataset == 'ldbc-bi' else f'baselines/{dataset}')
    oracle = read(oracle_dir / 'validated.json')['queries']
    original = {model_id(oracle, q): int(oracle[q]['count']) for q in oracle}
    if set(original) != set(counts):
        raise ValueError('History variants differ from the measured queries')

    # Published measurements: re-weighting with the original counts must give
    # the published averages, which checks the files and the arithmetic.
    published = {}
    for source in published_roots(dataset):
        for row in read(source / 'results.json')['results']:
            if row.get('status') == 'passed':
                published.setdefault(row['configuration_id'], row)
    found = {}

    def measured(cid):
        if cid not in found:
            found[cid] = None
            for path in measurement_files(dataset, cid):
                if path.is_file() and read(path).get('status', 'passed') == 'passed':
                    found[cid] = path
                    break
        return found[cid]

    baseline_ms = weighted(oracle, oracle, counts)
    original_baseline = weighted(oracle, oracle, original)
    grid_cases = read(campaign / 'small-budgets' / dataset / 'cases.json')
    assert math.isclose(original_baseline, float(grid_cases['baseline']['weighted_average_ms']), rel_tol=1e-9)
    baseline = dict(grid_cases['baseline'], weighted_average_ms=baseline_ms, history=f'random-s{seed}',
                    weighted_total_seconds=baseline_ms * REQUESTS / 1000,
                    reweighted_from=str(oracle_dir / 'validated.json'))

    rows = []
    for budget in budgets:
        model = read(lazy / 'runs' / f'cold-{budget}' / 'problem.json')
        before = json.dumps([{k: v for k, v in q.items() if k != 'frequency'} for q in model['queries']], sort_keys=True)
        for query in model['queries']:
            query['frequency'] = str(Fraction(counts[query['id']], total))
        assert sum(Fraction(q['frequency']) for q in model['queries']) == 1
        assert before == json.dumps([{k: v for k, v in q.items() if k != 'frequency'} for q in model['queries']], sort_keys=True)
        model_path = root / 'models' / f'{budget}.json'
        write(model_path, model)
        summary = solve_budgets(model, [budget], root / 'solve' / str(budget), workers=1,
                                time_limit=3600, methods=methods)
        assert all(r['selection_status'] == 'completed' for r in summary), summary
        for method in methods:
            path = root / 'solve' / str(budget) / str(budget) / ALL_METHODS[method] / 'deployment-selection.json'
            certificate = read(path)
            selected = certificate['selected']
            cid = digest(selected)[:20]
            case = dict(dataset=dataset, history=f'random-s{seed}', budget_bytes=budget, method=ALL_METHODS[method],
                        selected=selected, configuration_id=cid, decision=str(path),
                        estimated_storage_bytes=int(certificate['size_bytes']), model=str(model_path))
            prior, source = published.get(cid), measured(cid)
            if prior and source and int(prior['actual_storage_bytes']) <= budget:
                if sorted(prior['selected']) != sorted(selected):
                    raise ValueError('Configuration ID names another selection: ' + cid)
                queries = read(source)['queries']
                check = weighted(queries, oracle, original)
                if not math.isclose(check, float(prior['weighted_average_ms']), rel_tol=1e-9):
                    raise ValueError(f'{cid}: {source} does not reproduce the published average')
                average = weighted(queries, oracle, counts)
                case['reused'] = dict(status='passed', weighted_average_ms=average,
                    validated_queries=len(queries), actual_storage_bytes=int(prior['actual_storage_bytes']),
                    speedup=baseline_ms / average, reweighted_from=str(source))
            rows.append(case)
            print(json.dumps([budget // 10**6, ALL_METHODS[method], len(selected), case['estimated_storage_bytes'],
                              'reused' in case, cid]), flush=True)
    write(root / 'cases.json', dict(dataset=dataset, history=f'random-s{seed}',
                                    weights=str(root / 'history' / 'history.json'),
                                    baseline=baseline, cases=rows))


if __name__ == '__main__':
    action, dataset, seed = sys.argv[1], sys.argv[2], int(sys.argv[3])
    root = campaign / 'lazy-pricing' / dataset / f'random-s{seed}'
    if action == 'history':
        if (root / 'history').exists():
            raise ValueError('The history exists; a new seed makes a new history')
        history(dataset, seed, root)
    elif action == 'cases':
        budgets = sorted(int(b) * 1_000_000 for b in sys.argv[4].split(','))
        cases(dataset, seed, budgets, tuple(sys.argv[5].split(',')), root)
    else:
        raise SystemExit(__doc__)
