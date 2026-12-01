"""Report measured complete-request speedups for frozen budgeted LDBC policies."""
import argparse
import copy
from fractions import Fraction as F
from pathlib import Path

from .history import read, save, write_csv, sha
from myscripts.measure_frozen_index_policy import report


def plot_speedups(output, rows):
    try:
        import matplotlib
        matplotlib.use('Agg')
        import matplotlib.pyplot as plt
    except ImportError:
        return
    session = read(output / 'session.json')
    budgets = sorted({r['budget_bytes'] for r in rows if r['budget_bytes'] > 0})
    positions = {b: i for i, b in enumerate(budgets)}
    fig, ax = plt.subplots(figsize=(9, 4.8), constrained_layout=True)
    for pool, color in [('automatic', '#1565c0'), ('manual', '#d65f00')]:
        for method, style, marker in [('plan-approx', '--', 'o'), ('plan-exact', '-', 's')]:
            values = [r for r in rows if r['pool'] == pool and r['method'] == method
                      and r['budget_bytes'] > 0]
            if any(r['speedup'] is not None for r in values):
                ax.plot([positions[r['budget_bytes']] for r in values],
                    [r['speedup'] if r['speedup'] is not None else float('nan') for r in values],
                    label=pool.title() + (' / greedy' if method == 'plan-approx' else ' / model optimum'),
                    color=color, linestyle=style, marker=marker, linewidth=1.8)
    ax.axhline(1, color='gray', linewidth=1, linestyle=':')
    ax.set_xticks(list(positions.values()), [
        'Unlimited' if b == session.get('nonbinding_budget_bytes') else f'{b / 2**20:g}'
        for b in budgets])
    observed = [r['speedup'] for r in rows if r['speedup'] is not None and r['speedup'] > 0]
    if observed and max(observed) / min(observed) >= 10:
        ax.set_yscale('log')
    elif observed:
        ax.set_ylim(0, max(observed) * 1.15)
    ax.set_xlabel('Space budget (MiB; discrete settings)')
    ax.set_ylabel('Measured frequency-weighted speedup')
    excluded = ', '.join(session.get('excluded_templates', []))
    ax.set_title('LDBC-BI SF1' + (f' excluding {excluded}' if excluded else '') +
                 ': one timed run, no warmup')
    ax.grid(True, alpha=.2, which='both')
    if ax.get_legend_handles_labels()[0]:
        ax.legend(fontsize=9)
    for extension in ('png', 'svg'):
        fig.savefig(output / ('speedup.' + extension), dpi=180)
    plt.close(fig)


def summarize(output):
    output = Path(output).resolve()
    session = read(output / 'session.json')
    manifest = read(output / 'deployment-manifest.json')
    requests = read(output / 'requests.json')
    audited = read(output / 'weight-audit/report.json') if (output / 'weight-audit/report.json').exists() else None
    if audited and not all(audited.get(k) is True for k in ('source_unchanged', 'engine_unchanged', 'baseline_unchanged')):
        raise ValueError('Weight/storage audit did not preserve its resources')
    total_weight = sum((F(r['weight']) for r in requests), F())
    duration = F(str(session['history_window_seconds']))
    if total_weight * duration != session['history_arrivals']:
        raise ValueError('Request weights do not preserve original history counts')
    rows, query_rows = [], []
    for item in manifest:
        folder = output / 'measurements' / item['policy_id']
        policy = copy.deepcopy(read(item['policy']))
        policy['budget_bytes'] = item['budget_bytes']
        qualified, qualification = [], {'status': 'missing'}
        audit_path = folder / 'post-measurement-weight-audit.json'
        audit_entry = audited['policies'].get(item['policy_id'], {}) if audited else {}
        if audit_path.exists() and audit_entry.get('audit_sha256'):
            if sha(audit_path) != audit_entry['audit_sha256']:
                raise ValueError('Policy audit changed after completed campaign verification')
            audit = read(audit_path)
            for field, filename in [('measurement_sha256', 'measurements.json'),
                                    ('completion_sha256', 'run-completed.json'),
                                    ('measurement_state_sha256', 'measurement-state.json')]:
                if sha(folder / filename) != audit[field]:
                    raise ValueError('Measured evidence changed after weight audit')
            qualified = audit['qualified_shared_queries']
            qualification = {'status': audit['status'], 'path': str(audit_path), 'sha256': sha(audit_path)}
        outcomes = read(folder / 'measurements.json') if (folder / 'measurements.json').exists() else {}
        actual = None
        if (folder / 'actual-storage.json').exists() and audit_entry.get('storage_sha256'):
            if sha(folder / 'actual-storage.json') != audit_entry['storage_sha256']:
                raise ValueError('Storage evidence changed after completed campaign verification')
            storage = read(folder / 'actual-storage.json')
            if sha(storage['baseline_allocation']) != storage['baseline_allocation_sha256']:
                raise ValueError('Common measured baseline allocation changed')
            if sha(folder / 'measurement-state.json') != storage['measurement_state_sha256']:
                raise ValueError('Selected measured allocation state changed')
            actual = storage['allocation_growth']['allocated_file_growth_bytes']
        result = report(policy, outcomes, actual if actual is not None else item['budget_bytes'] + 1,
                        qualified, qualification)
        complete = result['qualified_complete_workload']
        weighted = F(result['measured_weighted_selected_seconds'])
        base = F(result['measured_weighted_baseline_seconds'])
        row = dict(item, actual_storage_bytes=actual, measured_instances=result['measured_instances'],
            qualified_instances=result['qualified_measured_instances'],
            budget_feasible=result['budget_feasible'] if actual is not None else None,
            speedup=float(F(result['full_workload_speedup'])) if result['full_workload_speedup'] else None,
            history_seconds=float(weighted * duration) if complete else None,
            baseline_history_seconds=float(base * duration) if complete else None,
            weighted_mean_ms=float(weighted / total_weight * 1000) if complete else None,
            baseline_weighted_mean_ms=float(base / total_weight * 1000) if complete else None,
            sample_total_seconds=sum(float(F(x['selected_seconds'])) for x in outcomes.values()
                                     if x['status'] == 'measured') if complete else None,
            status='weight_mismatch' if qualification.get('status') == 'failed' else
                   'measured' if complete and result['budget_feasible'] else
                   'over_budget' if actual is not None and not result['budget_feasible'] else 'incomplete',
            unknown_instances=result['unknown_instances'], pending_instances=result['pending_instances'])
        rows.append(row)
        for request in requests:
            outcome = outcomes.get(request['id'], {})
            query_rows.append({'pool': item['pool'], 'method': item['method'], 'budget_bytes': item['budget_bytes'],
                'policy_id': item['policy_id'], 'request_id': request['id'], 'template_id': request['template_id'],
                'frequency': request['weight'], 'history_count': str(F(request['weight']) * duration),
                'status': outcome.get('status', 'pending'), 'reason': outcome.get('reason'),
                'baseline_seconds': outcome.get('baseline_seconds'), 'selected_seconds': outcome.get('selected_seconds'),
                'speedup': float(F(outcome['baseline_seconds']) / F(outcome['selected_seconds']))
                           if outcome.get('status') == 'measured' and F(outcome['selected_seconds']) > 0 else None})
    save(output / 'results.json', {'protocol': session, 'rows': rows})
    write_csv(output / 'results.csv', rows)
    write_csv(output / 'query-results.csv', query_rows)
    baseline_rows = [q for q in query_rows if q['pool'] == 'automatic' and
                     q['method'] == 'plan-exact' and q['budget_bytes'] == 0]
    if baseline_rows and all(q['status'] == 'measured' for q in baseline_rows):
        total = sum(F(q['history_count']) * F(q['baseline_seconds']) for q in baseline_rows)
        breakdown = [{'query': q['template_id'], 'request_id': q['request_id'],
            'history_count': q['history_count'], 'baseline_seconds': float(F(q['baseline_seconds'])),
            'weighted_history_seconds': float(F(q['history_count']) * F(q['baseline_seconds'])),
            'percent_of_weighted_baseline': float(F(q['history_count']) * F(q['baseline_seconds']) / total * 100)}
            for q in baseline_rows]
        write_csv(output / 'baseline-breakdown.csv', sorted(breakdown,
            key=lambda q: -q['weighted_history_seconds']))
    method_names = {('automatic', 'plan-approx'): 'automatic approximation', ('automatic', 'plan-exact'): 'automatic model-exact optimum',
                    ('manual', 'plan-approx'): 'manual-pool approximation', ('manual', 'plan-exact'): 'manual-pool model-exact optimum'}
    available = {(r['pool'], r['method']) for r in manifest}
    methods = [m for m in method_names if m in available]
    history = read(output / 'history-provenance.json') if (output / 'history-provenance.json').exists() else {}
    history_label = 'the original synthetic high-frequency history' if history.get('history_kind', '').startswith('synthetic') else 'the original query history'
    automatic = read(output / 'automatic/problem.json')
    manual = read(output / 'manual/problem.json')
    scope = ('Excluded from the selection objective, executed requests and speedup statistics: ' + ', '.join(session['excluded_templates']) +
             '; the other queries keep their original frequencies, and the candidate universe and shared index dependencies stay complete.') if session.get('excluded_templates') else ''
    text = ['# LDBC-BI SF1 view selection measured at several budgets', '',
        f'The candidate pools are {len(automatic["candidates"])} automatic candidates / '
        f'{sum(len(q["plans"]) for q in automatic["queries"]):,} complete request rewrite plans, and '
        f'{len(manual["candidates"])} manual physical indexes. '
        'The manual pool uses the complete query reads of the original repository with fallback to the original query, and is reselected at the same budgets; '
        'it is not claimed that all local rewrites of the manual indexes were exhausted.', '',
        f'{session["parameters_per_shared_structure"]} parameter sets per shared structure, {session["request_count"]} requests in total, '
        f'covering {session["query_templates"]} query classes and {session["shared_structures"]} structures. '
        'Parameters are fixed by ID, not filtered by time. Each request runs without warm-up, is timed once, and is not retried.', '',
        'Real speedup = Σ(history frequency × baseline complete request time) / Σ(history frequency × selected complete request time). '
        f'In {history_label}, {session["history_arrivals"]:,} requests are counted; single measurements are multiplied by frequency, and the requests were not actually replayed. '
        'SET prerequisite computations are included in request time; offline index construction time is not counted as query time.', '',
        'Space budgets are in binary MiB. A solution is first selected with the fixed candidate space model; then the per-file positive allocation growth of the selected deployment over the index-free deployment of the same workload is checked; '
        'properties required by the original requests and their shared growth are borne by the measured index-free baseline. All per-file allocations are saved in actual-storage.json. '
        'Configurations that exceed the budget, are incomplete or disagree in results get no overall speedup.', '',
        '| Budget | ' + ' | '.join(method_names[m] for m in methods) + ' |',
        '| --- | ' + ' | '.join('---:' for _ in methods) + ' |']
    for budget in session['budgets_bytes']:
        cells = []
        for pool, method in methods:
            row, = [r for r in rows if r['pool'] == pool and r['method'] == method and r['budget_bytes'] == budget]
            cells.append(f'{row["speedup"]:.3f}×' if row['speedup'] is not None else
                         f'over budget ({row["actual_storage_bytes"] / 2**20:.3f} MiB)'
                         if row['status'] == 'over_budget' else row['status'])
        label = 'unlimited (all candidates fit)' if budget == session.get('nonbinding_budget_bytes') else f'{budget / 2**20:.3f} MiB'
        text.append('| ' + label + ' | ' + ' | '.join(cells) + ' |')
    text += ['', '"Model-exact optimum" means the optimum of the given estimated cost model only, never the optimum of real time. '
             'The model is not calibrated against run time and has a known join cardinality estimation bias. '
             'Single measurements have no confidence interval; each structure has only a few fixed parameters and cannot represent all parameter values.', '',
             'Full data: `results.csv` (mean time, history-weighted total time, actual space and index count), '
             '`query-results.csv` (per-query time), `deployment-manifest.json` (budget to measured configuration), '
             '`requests.json` (bound parameter queries actually run and their frequencies).', '',
             'Reproduction: run `python -m selection ldbc prepare`, then `select` and `freeze`; '
             'then `python -m selection.ldbc_run --output <dir>`, '
             '`python -m selection.ldbc_audit --output <dir>`, '
             '`python -m selection.ldbc_report --output <dir>`. Existing timing attempts are not rerun automatically.', '']
    if scope:
        text[2:2] = [scope, '']
    subset_path = output / 'subset-audit/report.json'
    if subset_path.exists():
        subset = read(subset_path)
        if any(sha(path) != expected for path, expected in subset['input_sha256'].items()):
            raise ValueError('Candidate/plan inclusion audit inputs changed')
        gaps = subset['cost_embedding_gap_queries']
        text[2:2] = ([
            '**Comparison scope:** the manual-plan containment audit has not passed. '
            f'Ignoring the space constraint, {len(gaps)} retained query structures still have a best priced automatic plan that costs more than the manual plan. '
            'This table reflects the measured results of the two generated plan pools and cannot prove the ranking of the algorithms once the automatic candidates contain the manual plans. '
            'See the [containment audit](subset-audit/README.md).', ''] if gaps else [
            '**Coverage check:** every manual index has an automatic logical counterpart; every retained query structure has a priced automatic plan whose estimated cost is no higher than the best manual read. '
            'The two pools still differ in presence flags, defaults and build dependencies; this check does not prove physical containment at any byte budget, nor the order of measured times. '
            'See the [containment audit](subset-audit/README.md).', ''])
    (output / 'README.md').write_text('\n'.join(text))
    plot_speedups(output, rows)
    print('\n'.join(text[12:23]), flush=True)
    return rows


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--output', type=Path, required=True)
    summarize(parser.parse_args(argv).output)


if __name__ == '__main__':
    main()
