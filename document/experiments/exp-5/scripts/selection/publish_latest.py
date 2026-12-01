"""Publish four-dataset measurements without turning failed observations into timings."""
import argparse
from collections import Counter
import csv
import json
from fractions import Fraction
from pathlib import Path

from .history import sha

ROOT = Path(__file__).resolve().parents[1]
DATE = '2026-11-02'


def read(path):
    return json.loads(path.read_text())


def normalize(dataset, record, count):
    okay = record['status'] in ('complete', 'measured')
    baseline = record.get('baseline_weighted_mean_ms')
    if baseline is None:
        baseline = record['weighted_baseline_ms'] / count
    selected = record.get('weighted_mean_ms')
    if selected is None and record.get('weighted_selected_ms') is not None:
        selected = record['weighted_selected_ms'] / count
    selected = selected if okay else None
    budget = record['budget_bytes']
    return {'dataset': dataset, 'pool': record.get('pool', 'automatic'),
        'method': record['method'], 'budget_bytes': None if budget is None else int(Fraction(str(budget))),
        'status': record['status'], 'selected_count': record['selected_count'],
        'storage_bytes': record.get('storage_bytes', record.get('actual_storage_bytes')),
        'request_count': record.get('requests', record.get('measured_instances')),
        'qualified_requests': record.get('qualified_requests', record.get('qualified_instances',
            record.get('requests', 0) - len(record.get('mismatches', [])))),
        'history_count': count, 'baseline_mean_ms': baseline, 'selected_mean_ms': selected,
        'speedup': baseline / selected if selected and okay else None,
        'failure_requests': record.get('mismatches', record.get('unknown_instances', [])),
        'execution_failures': record.get('execution_failures', {}),
        'source_directory': record.get('directory', record.get('policy'))}


def collect(root, *, lsqb_run='lsqb'):
    rows, datasets, sources = [], {}, {}

    def load(path):
        sources[str(path)] = sha(path)
        return read(path)

    for name in ('finbench', 'lsqb'):
        path = root / (lsqb_run if name == 'lsqb' else name)
        cfg = load(path / 'experiment.json')
        job = load(path / 'prepare/job.json')
        count = sum(e['count'] for q in job['queries'] for e in q['executions'])
        generation = load(path / 'plans/generation-summary.json')
        automatic = load(path / 'measurement/results.json')
        manual = load(path / 'manual/results.json')
        if len(automatic) != len(cfg['budgets']) * len(cfg['methods']) or len(manual) != 1:
            raise ValueError('Incomplete experiment case coverage: ' + name)
        datasets[name] = {'database': cfg['database'], 'scale': cfg['scale'],
            'warmup': cfg['warmup'], 'runs': cfg['runs'], 'engine_digest': cfg['engine_digest'],
            'candidate_count': generation['candidate_count'], 'complete_plans': generation['pending_plan_count'],
            'generation_limits': generation['generation_limits'], 'query_generation': generation['query_generation'],
            'history_count': count, 'cost_model_repriced': True,
            'physical_carrier_kinds': cfg.get('physical_carrier_kinds', ['vertex', 'derived_edge']),
            'cost_model_source': str(path / 'estimated/problem.json'),
            'selection_quality': load(path / 'selection/selection-summary.json')}
        load(path / 'estimated/problem.json')
        diagnostic = path / 'diagnostics/summary.json'
        if diagnostic.exists():
            datasets[name]['manual_diagnostics'] = load(diagnostic)
        rows.extend(normalize(name, r, count) for r in automatic)
        rows.extend(normalize(name, {**r, 'pool': 'fixed-manual'}, count) for r in manual)

    if lsqb_run != 'lsqb':
        full_generation = load(root / 'lsqb/plans/generation-summary.json')
        memory = load(root / 'lsqb-memory-observations.json')
        progress = load(root / 'lsqb/catalog/native-storage-progress.json')
        statuses = load(root / 'lsqb/catalog/native-build-status.json')
        datasets['lsqb']['full_pool_attempt'] = {
            'status': 'materialization_failed_at_memory_limit',
            'candidate_count': full_generation['candidate_count'],
            'complete_plans': full_generation['pending_plan_count'],
            'materialized_candidates': len(progress), 'memory_limit_bytes': memory['rss_limit_bytes'],
            'terminations': memory['terminations'],
            'failed_candidates': {k: v for k, v in statuses.items() if not v['complete']},
            'restricted_run': str(root / lsqb_run),
            'scope': 'Vertex carriers only, declared before generation; not a full-pool optimum'}

    path = root / 'ldbc-bi'
    session = load(path / 'session.json')
    model = load(Path(session['refresh_of']) / 'automatic/problem.json')
    raw = load(path / 'results.json')['rows']
    if len(raw) != len(session['budgets_bytes']) * 4:
        raise ValueError('Incomplete BI case coverage')
    datasets['ldbc-bi'] = {'database': session['database'], 'scale': 'SF1',
        'warmup': session['warmup'], 'runs': session['runs'], 'engine_digest': session['engine_fingerprint'],
        'candidate_count': len(model['candidates']), 'complete_plans': sum(len(q['plans']) for q in model['queries']),
        'history_count': session['history_arrivals'],
        'cost_model_repriced': False, 'cost_model_source': session['refresh_of'],
        'excluded_templates': session['excluded_templates'], 'nonbinding_budget_bytes': session['nonbinding_budget_bytes']}
    load(path / 'refresh-provenance.json')
    rows.extend(normalize('ldbc-bi', r, session['history_arrivals']) for r in raw)

    path = root / 'hetionet'
    session = load(path / 'session.json'); completed = load(path / 'completed.json')
    model = load(Path(session['source']) / 'estimated/problem.json')
    raw = load(path / 'results.json')
    if len(raw) != 12 or completed['cases'] != 12:
        raise ValueError('Incomplete Hetionet case coverage')
    datasets['hetionet'] = {'database': session['database'], 'scale': 'v1.0',
        'warmup': session['protocol']['warmup'], 'runs': session['protocol']['runs'],
        'engine_digest': session['protocol']['engine_digest'], 'candidate_count': len(model['candidates']),
        'complete_plans': sum(len(q['plans']) for q in model['queries']), 'history_count': raw[0]['history_count'],
        'cost_model_repriced': False, 'cost_model_source': session['source']}
    rows.extend(normalize('hetionet', r, r['history_count']) for r in raw)
    if len({d['engine_digest'] for d in datasets.values()}) != 1:
        raise ValueError('Measurements use different engines')
    return {'date': DATE, 'experiment_root': str(root), 'datasets': datasets, 'rows': rows,
        'source_sha256': sources, 'units': {'mean': 'ms/request', 'storage': 'bytes'},
        'selection_uses_latencies': False, 'failed_cases_have_no_published_latency': True,
        'history_semantics': 'frequency weighted measured per-request medians; no concurrency simulation'}


def display(value):
    return '—' if value is None else f'{value:.3f}'


def table(snapshot, name):
    rows = [r for r in snapshot['rows'] if r['dataset'] == name and r['pool'] != 'fixed-manual']
    pools = ['automatic', 'manual'] if name in ('ldbc-bi', 'hetionet') else ['automatic']
    methods = [('automatic', 'plan-approx'), ('automatic', 'plan-exact')]
    if 'manual' in pools:
        methods.append(('manual', 'plan-approx'))
    lines = ['| Budget | Automatic approximation | Automatic finite-model exact selection |' + (' Manual-pool approximation |' if len(pools) == 2 else ''),
             '| --- | ---: | ---: |' + (' ---: |' if len(pools) == 2 else '')]
    for budget in sorted({r['budget_bytes'] for r in rows}):
        if name == 'hetionet':
            label = f'{budget:,} B'
        elif budget == snapshot['datasets'][name].get('nonbinding_budget_bytes'):
            label = 'unconstrained¹'
        else:
            label = '0' if budget == 0 else f'{budget / 2**20:g} MiB'
        values = []
        for pool, method in methods:
            r = next(r for r in rows if (r['budget_bytes'], r['pool'], r['method']) == (budget, pool, method))
            values.append(display(r['selected_mean_ms']) if r['selected_mean_ms'] is not None else f'— ({r["status"]})')
        lines.append('| ' + ' | '.join([label, *values]) + ' |')
    return '\n'.join(lines)


def markdown(snapshot):
    lines = ['## Latest results on four datasets (2026-11-02)', '',
        'This round uses one engine and deploys and times each dataset serially. The table reports the **frequency-weighted mean request time (ms)**: the timing median of each fixed request, weighted by the frozen history. The 971,000 BI and 100,000 Hetionet history requests were not actually executed, and the numbers are not concurrent throughput. Construction time is not counted as query time.', '',
        'FinBench and LSQB use newly imported SF1 data, with candidates, pricing and selection regenerated and measured; the restricted scope of LSQB is described below. BI and Hetionet use the frozen models and selections, rebuilt and measured on the current engine; **the cost models of these two datasets were not repriced**. Automatic and manual plans must pass full result and actual budget checks; failed configurations publish no overall latency or speedup.', '',
        '| Dataset | Request instances | Warm-up / timed | Automatic candidates / complete rewrites | Index-free baseline ms |',
        '| --- | ---: | ---: | ---: | ---: |']
    for name in ('ldbc-bi', 'hetionet', 'finbench', 'lsqb'):
        d = snapshot['datasets'][name]; r = next(r for r in snapshot['rows'] if r['dataset'] == name)
        lines.append(f'| {name} | {r["request_count"]} | {d["warmup"]} / {d["runs"]} | {d["candidate_count"]} / {d["complete_plans"]} | {r["baseline_mean_ms"]:.3f} |')
    lines += ['', 'The optimality proven by exact selection covers only the supplied finite candidates, complete rewrites and estimated costs; it does not guarantee optimal measured latency. The manual references of FinBench and LSQB are fixed complete sets, reported separately, and not part of the per-budget manual pool. When different budgets select exactly the same indexes and query plans, the single measurement of that configuration in this round is reused.', '']
    notes = {
        'ldbc-bi': 'SF1, 21 fixed requests, 19 templates, history weight 971,000. The frozen model comes from `ldbc-bi-count-projection-2026-11-01`; all reads follow the uniform MATCH segmentation rule. To keep the comparison scope of that round, BI15 is still excluded; the BI15 fix and new semantic coverage checks of 2026-11-02 were not repriced into this table. ¹ Unconstrained corresponds to the frozen budget of 193,112,221,511 bytes.',
        'hetionet': '26 queries, history weight 100,000. The frozen model comes from `hetionet-high-frequency`; this table is a new deployment with new timing, not a replay of old timings. Budgets are in decimal bytes; the manual pool has 17 indexes.',
        'finbench': 'SF1, 10 templates and 100 parameterized requests: 60 from the SF1 parameter package and 40 TSR requests sampled from the same SF1 database. The current generator produces 0 usable candidates, so every budget selects zero indexes; small differences from the baseline are measurement noise, not index benefit. Parameter filters were not turned into constants.',
        'lsqb': 'SF1, Q1/2/3/4/6/7/8/9; the manual file of Q5 is declared a full-pattern materialization audit and excluded by default. Candidate and plan coverage are limited by the physical interface and enumeration limits of this round; coverage of arbitrary manual rewrites cannot be claimed.'}
    failed_full = snapshot['datasets']['lsqb'].get('full_pool_attempt')
    hetionet_over = [r for r in snapshot['rows'] if r['dataset'] == 'hetionet' and
                    r['pool'] == 'manual' and r['method'] == 'plan-approx' and r['status'] == 'over_budget']
    if hetionet_over:
        row = hetionet_over[0]
        notes['hetionet'] += (f' At the smallest budget the manual configuration is billed {row["storage_bytes"]:,} bytes, '
            f'{row["storage_bytes"] - row["budget_bytes"]:,} bytes over budget, so that cell publishes no latency or speedup.')
    if failed_full:
        notes['lsqb'] += (f'\n\n**The full-pool experiment failed:** it generated {failed_full["candidate_count"]} candidates and '
            f'{failed_full["complete_plans"]:,} complete rewrites; after materializing {failed_full["materialized_candidates"]} candidates, '
            'the next candidate hit the 90 GiB process memory limit, so full-pool pricing and selection did not finish. Below is the restricted-pool experiment in a separate new directory, '
            'declared with `--carriers vertex` (vertex properties only); exact selection covers only that restricted pool. '
            'The failure record is kept; the costs of unfinished candidates were not set to zero, and candidates were not chosen by measured latency.')
    slow = next((r for r in snapshot['rows'] if (r['dataset'], r['pool'], r['method'], r['budget_bytes']) ==
                 ('lsqb', 'automatic', 'plan-approx', 1048576)), None)
    if slow and slow['selected_mean_ms'] is not None and slow['selected_mean_ms'] > slow['baseline_mean_ms']:
        notes['lsqb'] += (f'\n\nThe 1 MiB configuration takes {slow["selected_mean_ms"] / slow["baseline_mean_ms"]:.3f} times the baseline time, '
            'reflecting a misjudgment of the cost model against actual execution; plans were not reselected by measured time.')
    for name in ('ldbc-bi', 'hetionet', 'finbench', 'lsqb'):
        lines += ['### ' + name, '', notes[name], '', table(snapshot, name), '']
        if name in ('finbench', 'lsqb'):
            manual = next(r for r in snapshot['rows'] if r['dataset'] == name and r['pool'] == 'fixed-manual')
            lines += [f'Fixed manual reference: {manual["selected_count"]} distinct builds, billed space {manual["storage_bytes"] / 2**20:.3f} MiB; '
                f'full result checks passed {manual["qualified_requests"]}/{manual["request_count"]}, status `{manual["status"]}`, '
                f'qualified overall mean time {display(manual["selected_mean_ms"])} ms.', '']
            if manual['failure_requests']:
                groups = Counter((request.rsplit('-', 1)[0].upper(),
                    'execution failures' if request in manual['execution_failures'] else 'result mismatches')
                    for request in manual['failure_requests'])
                lines += ['; '.join(f'{query}: {count} {reason}' for (query, reason), count in sorted(groups.items())) +
                          '. Full request IDs and errors are kept in the published JSON and the raw per-request records.', '']
            if name == 'finbench' and snapshot['datasets'][name].get('manual_diagnostics'):
                lines += ['Result export confirms: the original query of `tcr9-0` returns one row of three NaN values while the manual plan returns zero rows; '
                    'for `tsr2-0` both directional COUNTs of the original query are 9 and those of the manual plan are 3, so the SUM is also two thirds short. '
                    'The latter includes an integer count difference that floating-point tolerance cannot explain. The diagnosis only explains the failures and is not used for selection or to replace formal timings.', '']
    extra = ' --lsqb-run ' + Path(failed_full['restricted_run']).name if failed_full else ''
    lines += ['[Full JSON](docs/results/four-datasets-2026-11-02.json) and [per-configuration CSV](docs/results/four-datasets-2026-11-02.csv) of this round keep all algorithms, space, check status and source SHA-256 values. The raw artifacts are in `selection/runs/four-datasets-2026-11-02/`; the publishing command is `python -m selection.publish_latest --root selection/runs/four-datasets-2026-11-02' + extra + '`.', '',
        'The old BI bound-scan and Hetionet replay tables of 2026-11-01 are kept in the [historical data snapshot](docs/results/README.md) and are not mixed with the timings of this round.', '']
    return '\n'.join(lines)


def root_markdown(snapshot):
    lines = ['## View Selection Experiment Results', '',
        'Updated **2026-11-02** using the current engine. Times are frequency-weighted means of measured request medians, in **ms/request**. The table shows the automatic greedy configuration at the stated budget; all budgets, exact-model selections, manual references, validation failures, and provenance are in the [Selection README](selection/README.md).', '',
        '| Dataset | Budget | Baseline ms | Automatic greedy ms | Validated speedup |',
        '| --- | ---: | ---: | ---: | ---: |']
    for name in ('ldbc-bi', 'hetionet', 'finbench', 'lsqb'):
        budget = 128000000 if name == 'hetionet' else 128 * 2**20
        row = next(r for r in snapshot['rows'] if (r['dataset'], r['pool'], r['method'], r['budget_bytes']) ==
                   (name, 'automatic', 'plan-approx', budget))
        label = name + (' SF1' if name != 'hetionet' else '')
        if name == 'lsqb' and snapshot['datasets'][name].get('full_pool_attempt'):
            label += ' (vertex candidates only)'
        budget_label = '128,000,000 B' if name == 'hetionet' else '128 MiB'
        speedup = f'{row["speedup"]:.3f}×' if row['speedup'] is not None else '—'
        if row['selected_count'] == 0:
            speedup = '— (no indexes)'
        lines.append(f'| {label} | {budget_label} | {row["baseline_mean_ms"]:.3f} | {display(row["selected_mean_ms"])} | {speedup} |')
    fin = next(r for r in snapshot['rows'] if r['dataset'] == 'finbench' and r['pool'] == 'fixed-manual')
    lines += ['',
        f'FinBench currently generates no usable automatic candidates, so its automatic row is an index-free measurement, not an index speedup. Its fixed manual reference passed {fin["qualified_requests"]}/{fin["request_count"]} strict result checks and has no valid whole-workload speedup.', '',
        'The LSQB full pool stopped during materialization at a 90 GiB process-memory limit. Its separately declared vertex-only experiment is a restricted-pool result. BI and Hetionet use fresh deployments and timings of archived frozen selections; their cost models were not repriced. BI keeps the archived 21-request scope and excludes BI15. Model optimality is relative to the supplied finite pool and estimated costs, not measured latency.', '']
    return '\n'.join(lines)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--root', type=Path, required=True)
    parser.add_argument('--lsqb-run', default='lsqb', help='Explicit LSQB run directory within root')
    args = parser.parse_args(argv)
    snapshot = collect(args.root.resolve(), lsqb_run=args.lsqb_run)
    target = ROOT / 'selection/docs/results'
    (target / f'four-datasets-{DATE}.json').write_text(json.dumps(snapshot, ensure_ascii=False, indent=2) + '\n')
    fields = [k for k in snapshot['rows'][0] if k not in ('failure_requests', 'execution_failures')]
    with (target / f'four-datasets-{DATE}.csv').open('w') as stream:
        writer = csv.DictWriter(stream, fieldnames=fields, extrasaction='ignore')
        writer.writeheader(); writer.writerows(snapshot['rows'])
    path = ROOT / 'selection/README.md'
    text = path.read_text()
    start = text.index('## Latest results on four datasets') if '## Latest results on four datasets' in text else text.index('## Experiment results')
    end = text.index('## Code and artifacts', start)
    path.write_text(text[:start] + markdown(snapshot) + '\n' + text[end:])
    path = ROOT / 'README.md'
    text = path.read_text()
    end = text.index('## FILL Index System')
    start = text.index('## View Selection Experiment Results') if '## View Selection Experiment Results' in text else end
    path.write_text(text[:start] + root_markdown(snapshot) + '\n' + text[end:])
    print(json.dumps({'published_cases': len(snapshot['rows']), 'datasets': list(snapshot['datasets'])}))


if __name__ == '__main__':
    main()
