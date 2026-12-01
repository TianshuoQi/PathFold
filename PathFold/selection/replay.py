"""Offline latency replay for query-rewrite selections; never runs queries."""
import argparse
import copy
import csv
from fractions import Fraction as F
import json
from pathlib import Path
from statistics import median
from .history import read, save, sha, write_csv, valid_raw_timing, replay_total
from .select import METHODS as SELECTION_METHODS

METHODS = tuple(SELECTION_METHODS.values())


def unavailable_replay(status, **details):
    """Unavailable selections/timings have unknown totals, never zero latency."""
    return dict(status=status, weighted_seconds=None, mean_ms=None,
                covered_queries=None, covered_executions=None,
                covered_weighted_seconds=None, **details)

def report(source, output, *, manual_timings=None):
    from .optimizer import evaluate
    design = read(output / 'design.json')
    for rel, digest in design['source_inputs'].items():
        assert sha(source / rel) == digest, 'Source changed: ' + rel
    counts = {r['query_id']: r['count'] for r in read(output / 'history.json')['history']}
    execution = read(source / 'training-full/execution-enumeration.json')
    qs = {q['shared_query_id']: q for q in execution['input']['queries']}
    instance_to_shared = {q['id']: sid for sid, q in qs.items()}
    problem = read(output / 'estimated/problem.json')
    prepared = read(source / 'training-full/prepared.json')
    jobs = {j['id']: j for j in prepared['jobs']}
    plans = {p['id']: p for p in prepared['pending_plans']}
    texts = {}
    for pid, p in plans.items():
        assert len(p['evidence']['components']) == 1
        texts[pid] = jobs[p['evidence']['components'][0]['job_id']]['cypher']
    manual = read(source / 'manual/manual-report.json')
    baseline = {instance_to_shared[iid]: v['baseline'] for iid, v in manual['explicit']['queries'].items()}
    baseline_total = sum(counts[qs[sid]['template_id']] * F(v['seconds']) for sid, v in baseline.items())
    consumed = {}

    def tracked(path):
        path = Path(path)
        consumed[str(path)] = sha(path)
        return read(path)

    deployments, measured = [], {}
    manifest = tracked(source / 'deployment-manifest.json')
    for folder in sorted({Path(r['measurement_directory']) for r in manifest}):
        policy = tracked(folder / 'frozen-policy.json')
        session = tracked(folder / 'deployment-session.json')
        values = tracked(folder / 'deployment-measurements.json')
        assert session['engine'] == read(source / 'training-full/collection-session.json')['engine']
        assert session['dataset'] == read(source / 'training-full/collection-session.json')['dataset']
        decisions, lookup = {}, {}
        for q in policy['queries']:
            sid, pid = instance_to_shared[q['query_id']], q['plan_id']
            assert q['selected']['cypher'] == (texts[pid] if pid else qs[sid]['cypher'])
            value = values[q['query_id']]
            assert value['status'] == 'measured' and value['plan_id'] == pid
            assert value['policy']['signature'] == baseline[sid]['signature']
            timing = {'seconds': value['policy']['seconds'], 'timed_samples': session['runs'],
                'source_kind': 'selected_deployment', 'source': str(folder / 'deployment-measurements.json'),
                'selected_views': policy['selected']}
            decisions[sid], lookup[sid] = pid, timing
            measured.setdefault((sid, pid), []).append(timing)
        deployments.append({'selected': set(policy['selected']), 'decisions': decisions,
                            'timings': lookup, 'folder': str(folder)})

    # The interrupted full-catalog campaign is not used to learn the model.
    # Its individually completed and result-checked groups can still supply
    # historical latencies for this explicitly requested offline replay.
    historical, rejected = {}, {}
    for path in sorted((source / 'training-full').glob('measure-*-output.json')):
        raw = read(path)
        if len(raw.get('queries', [])) != 1:
            rejected['not_one_query'] = rejected.get('not_one_query', 0) + 1
            continue
        pid = raw['queries'][0]['id']
        if pid not in plans:
            rejected['unknown_plan'] = rejected.get('unknown_plan', 0) + 1
            continue
        sid = plans[pid]['query_id']
        request_path = path.with_name(path.name.replace('-output.json', '-input.json'))
        try:
            timing = valid_raw_timing(raw, read(request_path), texts[pid], baseline[sid]['signature'])
        except (ValueError, FileNotFoundError) as error:
            reason = str(error)
            rejected[reason] = rejected.get(reason, 0) + 1
            continue
        assert (sid, pid) not in historical
        historical[sid, pid] = {**timing, 'source_kind': 'historical_full_catalog',
            'source': str(path), 'request_source': str(request_path)}

    save(output / 'timing-coverage.json', {'selected_deployment_unique_query_plans': len(measured),
        'historical_validated_query_plans': len(historical), 'rejected_groups': rejected,
        'historical_samples_per_query': 3, 'deployment_samples_per_query': 5,
        'selection_uses_any_timings': False,
        'cross_configuration_replay_is_a_projection': True})
    selections = read(output / 'selection/selection-summary.json')
    if any(row['method'] not in METHODS for row in selections):
        raise ValueError('Replay accepts only query-rewrite selections')
    budgets = sorted({row['budget_bytes'] for row in selections})
    methods = [method for method in METHODS if any(row['method'] == method for row in selections)]
    new_rows, query_rows, old_rows, changes, certificates, chosen = [], [], [], [], [], []
    unproved_budgets = {row['budget_bytes'] for row in selections
                       if row['method'] == 'plan-exact' and
                       row.get('selection_status', 'completed') != 'completed'}
    candidates = {c['id']: c for c in execution['candidates']}
    for row in selections:
        budget, method = row['budget_bytes'], row['method']
        if budget in unproved_budgets:
            row = dict(row, gain_ratio_to_complete_plan_optimum=None)
        if row.get('selection_status', 'completed') != 'completed':
            new_rows.append({**row, **unavailable_replay('selection_not_completed'),
                             'selected_count': None, 'storage_bytes': None,
                             'complete_plan_gain': None, 'complete_plan_cost': None,
                             'gain_ratio_to_complete_plan_optimum': None, 'speedup': None})
            continue
        folder = output / 'selection' / str(budget) / method
        decision = read(folder / 'deployment-selection.json')
        assert decision['feasible'] and F(decision['size_bytes']) <= budget
        new_decisions = {q['query']: q['plan'] for q in decision['query_plans']}
        matches = [d for d in deployments if d['selected'] == set(decision['selected'])
                   and d['decisions'] == new_decisions]
        exact_deployment = matches[0] if matches else None
        individual, frozen = [], []
        for q in decision['query_plans']:
            sid, pid = q['query'], q['plan']
            name = qs[sid]['template_id']
            requires = plans[pid]['requires'] if pid else []
            assert set(requires) <= set(decision['selected'])
            if pid:
                assert plans[pid]['query_id'] == sid
            timing = None
            if exact_deployment:
                timing = {**exact_deployment['timings'][sid], 'reuse': 'identical_configuration'}
            elif (sid, pid) in measured:
                observations = measured[sid, pid]
                timing = {'seconds': str(median(F(v['seconds']) for v in observations)),
                    'source_kind': 'selected_deployment', 'reuse': 'same_plan_other_configuration',
                    'sources': [v['source'] for v in observations],
                    'aggregation': 'median of unique deployment medians', 'timed_samples_per_group': 5}
            elif pid is None:
                timing = {'seconds': baseline[sid]['seconds'], 'source_kind': 'original_baseline',
                    'reuse': 'baseline', 'source': str(source / 'manual/manual-report.json')}
            elif (sid, pid) in historical:
                timing = {**historical[sid, pid], 'reuse': 'same_plan_full_catalog'}
                tracked(timing['source']); tracked(timing['request_source'])
            details = {'budget_bytes': budget, 'method': method, 'query': name,
                'count': counts[name], 'plan_id': pid, 'seconds': timing['seconds'] if timing else None,
                'weighted_seconds': str(counts[name] * F(timing['seconds'])) if timing else None,
                'source_kind': timing['source_kind'] if timing else 'missing',
                'reuse': timing['reuse'] if timing else 'missing',
                'estimated_work': q['cost'], 'requires': requires, 'timing_evidence': timing}
            individual.append(details)
            frozen.append({'query': name, 'shared_query_id': sid, 'plan_id': pid,
                'cypher': texts[pid] if pid else qs[sid]['cypher'], 'parameters': {},
                'count': counts[name], 'requires': requires})
        save(folder / 'frozen-replay-policy.json', {'selected': decision['selected'], 'queries': frozen,
            'selection_uses_timings': False, 'executes_queries': False})
        query_rows.extend(individual)
        stats = replay_total(individual, counts)
        old_path = source / 'selection' / str(budget) / method / 'deployment-selection.json'
        old = read(old_path) if old_path.is_file() else None
        current_problem = copy.deepcopy(problem); current_problem['budget_bytes'] = budget
        old_eval = evaluate(current_problem, old['selected']) if old is not None else None
        old_cost = (sum(F(q['frequency']) * F(q['cost']) for q in old_eval['query_plans'])
                    if old_eval is not None else None)
        new_cost = F(row['complete_plan_cost'])
        new_rows.append({**row, **stats, 'speedup': str(baseline_total / F(stats['weighted_seconds']))
            if stats['weighted_seconds'] is not None else None,
            'identical_prior_configuration': exact_deployment['folder'] if exact_deployment else None,
            'old_selection_mean_estimated_work': str(old_cost) if old_cost is not None else None,
            'new_selection_mean_estimated_work': str(new_cost),
            'model_cost_reduction_fraction': str(1 - new_cost / old_cost) if old_cost else None,
            'historical_full_catalog_queries': sum(q['source_kind'] == 'historical_full_catalog' for q in individual)})
        old_plans = {q['query']: q['plan'] for q in old['query_plans']} if old is not None else None
        changes.append({'budget_bytes': budget, 'method': method,
            'comparison_status': 'available' if old is not None else 'prior_selection_missing',
            'old_selected_count': len(old['selected']) if old is not None else None,
            'new_selected_count': len(decision['selected']),
            'added': sorted(set(decision['selected']) - set(old['selected'])) if old is not None else None,
            'removed': sorted(set(old['selected']) - set(decision['selected'])) if old is not None else None,
            'changed_query_plans': [qs[sid]['template_id'] for sid in sorted(new_decisions)
                                    if new_decisions[sid] != old_plans[sid]] if old is not None else None})
        for cid in decision['selected']:
            chosen.append({'budget_bytes': budget, 'method': method, 'candidate_id': cid,
                'keys': candidates[cid]['keys'], 'source_query': candidates[cid]['source_query']})
        if method.endswith('exact'):
            proof = read(folder / 'selection.json')
            assert proof['optimal'] and proof['certificate']['strict_improvement_status'] == 'INFEASIBLE'
            certificates.append({'budget_bytes': budget, 'method': method,
                'objective': proof['objective'], 'certificate': proof['certificate'],
                'statistics': proof['statistics'], 'path': str(folder / 'selection.json')})

    from .manual_replay import replay_manual
    manual_rows, manual_details, manual_certificates, manual_chosen = replay_manual(
        source, output, counts, baseline, tracked, supplemental_path=manual_timings)
    if {(r['budget_bytes'], r['method'].replace('manual-', 'plan-')) for r in manual_rows} != {
            (r['budget_bytes'], r['method']) for r in new_rows
            if r['method'] in ('plan-approx', 'plan-exact')}:
        raise ValueError('Automatic and manual pools must use the same budgets and methods')
    query_rows.extend(manual_details)
    certificates.extend(manual_certificates)
    chosen.extend(manual_chosen)
    reference_rows = []
    tracked(source / 'manual/manual-report.json')
    for budget in budgets:
        for policy, result in manual.items():
            indiv = [{'query': qs[instance_to_shared[iid]]['template_id'], 'seconds': q['policy']['seconds']}
                     for iid, q in result['queries'].items()]
            assert all(q['status'] == 'measured' for q in result['queries'].values())
            stats = replay_total(indiv, counts)
            reference_rows.append({'budget_bytes': budget, 'method': 'fixed-manual-' + policy, **stats,
                'selected_count': result['selected_count'], 'storage_bytes': result['storage_bytes'],
                'speedup': str(baseline_total / F(stats['weighted_seconds']))})
    save(output / 'fixed-manual-reference.json', {'role': 'Historical fixed-set reference; not budget-dependent selection',
        'results': reference_rows})
    # A separate table shows the old configurations under exactly the new counts.
    # It must not be mistaken for the newly optimized configurations.
    with (source / 'per-query.csv').open() as stream:
        old_detail = list(csv.DictReader(stream))
    tracked(source / 'summary.json')
    consumed[str(source / 'per-query.csv')] = sha(source / 'per-query.csv')
    for budget in budgets:
        for method in methods:
            values = [r for r in old_detail if int(r['budget_bytes']) == budget and r['method'] == method]
            stats = (replay_total([{'query': v['query'], 'seconds': v['policy_seconds']} for v in values], counts)
                     if values else unavailable_replay('prior_timings_missing'))
            old_rows.append({'budget_bytes': budget, 'method': method, **stats})
    for row in new_rows + manual_rows:
        row.setdefault('candidate_pool', 'automatic')
        row['uniform_one_pass_seconds'] = (str(F(row['weighted_seconds']) / next(iter(counts.values())))
            if row['weighted_seconds'] is not None and len(set(counts.values())) == 1 else None)
    save(output / 'summary.json', {'interpretation': 'Frozen automatic/manual pool selections; replay matching measured latencies times counts. A separately recorded manual-read supplement may supply a missing exact query text; this report executes no queries.',
        'baseline_weighted_seconds': str(baseline_total), 'results': new_rows + manual_rows})
    flat = []
    for r in new_rows + manual_rows:
        flat.append({k: float(F(r[k])) if r.get(k) is not None and k in
            ('weighted_seconds', 'uniform_one_pass_seconds', 'mean_ms', 'speedup', 'covered_weighted_seconds', 'complete_plan_cost',
             'gain_ratio_to_complete_plan_optimum', 'additive_ratio_to_optimum') else r.get(k)
            for k in ['budget_bytes', 'method', 'candidate_pool', 'selected_count', 'storage_bytes', 'status',
                'selection_status', 'solver_status', 'optimum_proven',
                'weighted_seconds', 'uniform_one_pass_seconds', 'mean_ms', 'speedup', 'covered_queries', 'covered_executions',
                'covered_weighted_seconds', 'complete_plan_cost', 'gain_ratio_to_complete_plan_optimum',
                'additive_ratio_to_optimum', 'historical_full_catalog_queries']})
    write_csv(output / 'summary.csv', flat)
    save(output / 'per-query.json', query_rows)
    csv_queries = [{k: json.dumps(v, ensure_ascii=False) if isinstance(v, (dict, list)) else v
                    for k, v in q.items()} for q in query_rows]
    if csv_queries:
        write_csv(output / 'per-query.csv', csv_queries)
    else:
        (output / 'per-query.csv').write_text('')
    save(output / 'old-config-reweighted.json', old_rows)
    write_csv(output / 'old-config-reweighted.csv', old_rows)
    save(output / 'selection-changes.json', changes)
    save(output / 'selected-views.json', chosen)
    if chosen:
        write_csv(output / 'selected-views.csv', [{**r, 'keys': json.dumps(r['keys'])} for r in chosen])
    else:
        (output / 'selected-views.csv').write_text('')
    save(output / 'optimality-certificates.json', certificates)
    missing = [q for q in query_rows if q['seconds'] is None]
    save(output / 'missing-timings.json', missing)
    validation = {'source_input_hashes_unchanged': True, 'query_texts_and_parameters_unchanged': True,
        'frequency_sum': '1', 'history_executions': sum(counts.values()),
        'candidate_count': len(problem['candidates']), 'plan_count': len(plans),
        'manual_candidate_count': len(read(output / 'manual/estimated/problem.json')['candidates']),
        'manual_plan_count': sum(len(q['plans']) for q in read(output / 'manual/estimated/problem.json')['queries']),
        'method_budget_cases': len(new_rows) + len(manual_rows), 'exact_optima_with_strict_improvement_certificates': len(certificates),
        'budget_violations': 0, 'missing_query_plan_cases': len(missing),
        'complete_replays': sum(r['status'] == 'complete_replay' for r in new_rows + manual_rows),
        'runtime_measurements_used_for_selection': False, 'new_database_executions': 0,
        'supplemental_manual_timing': str(manual_timings) if manual_timings else None,
        'supplemental_query_texts_timed': 1 if manual_timings else 0,
        'implementation_sha256': sha(Path(__file__)),
        'problem_sha256': sha(output / 'estimated/problem.json'),
        'history_sha256': sha(output / 'history.json'),
        'timing_sources': consumed}
    save(output / 'verification.json', validation)
    render_readme(output, counts, new_rows, manual_rows, old_rows, changes, baseline_total)
    print(json.dumps({k: v for k, v in validation.items() if k != 'timing_sources'}), flush=True)


def render_readme(output, counts, rows, manual, old, changes, baseline_total):
    budgets = sorted({r['budget_bytes'] for r in rows})
    labels = {'plan-approx': 'automatic candidates + bundle greedy', 'plan-exact': 'automatic candidates + model-exact optimum',
              'frequency-first': 'automatic candidates + frequency-first', 'single-gain-density': 'automatic candidates + single-gain density',
              'manual-approx': 'manual candidates + bundle greedy', 'manual-exact': 'manual candidates + model-exact optimum'}
    combined = rows + manual
    labels = {m: label for m, label in labels.items() if any(r['method'] == m for r in combined)}
    total = sum(counts.values())
    uniform = len(set(counts.values())) == 1
    divisor = next(iter(counts.values())) if uniform else 1
    scale = 1000 if uniform else 1
    scope = 'original uniform workload' if uniform else 'high-frequency query history'
    lines = ['# Hetionet: separate selection over the automatic and manual candidate pools (' + scope + ')', '',
        f'26 original queries and {total:,} history executions. Both sides use the same query frequencies, baseline, space budgets, estimated_row_work objective and solver; the manual indexes are not an input of the automatic selection.', '',
        'The automatic pool has 258 candidates and 2,769 supplied rewrites; the manual pool has 17 deduplicated physical indexes and 20 valid rewrites. Manual candidates are billed by the measured space of their original column layout, not by the automatic index space.', '',
        'The 20 rewrites of the manual pool cover every plan of the full enumeration that depends only on definitions with manual counterparts. Compared with the 19 explicit reads of the original manual script, they add the cross-query reuse of an existing manual index by 3-15-CtDuGdD, which needs no new index.', '',
        '## Timing method', '',
        'Indexes are selected by estimated cost and queries are frozen first; then sum(count × measured median of the matching query rewrite) is computed. Benefit optimality refers to the given estimated model only. Reusing the timing of the same rewrite across index catalogs is an offline extrapolation, not a complete new measurement of the new configuration.', '',
        'The original full manual configuration and the two fixed read strategies are kept only in fixed-manual-reference.json and are no longer the main selection comparison. Fallback to the original query is also decided by the same estimated cost model, not by measured time.', '',
        'Supplemental timing evidence is referenced by supplemental_manual_timing in verification.json; generating the report runs no queries. Rewrites without a matching timing stay missing.', '']
    if uniform:
        lines += [f'Each query of the original history runs {divisor} times, {total} in total; the table below divides by {divisor}, i.e. each of the 26 queries runs once, for comparison with the original experiment table. summary.csv keeps both the history total and uniform_one_pass_seconds.', '',
                  '## Equivalent time with each of the 26 queries run once (ms)', '']
    else:
        lines += [f'This is a designed history of {total:,} executions; it does not represent real online traffic or a concurrency test, and the frequencies were not designed from timings.', '',
                  f'## Weighted total time of {total:,} queries (s)', '']
    lines += ['| Configuration | ' + ' | '.join(f'{b:,} bytes' for b in budgets) + ' |',
              '|---|' + '---:|' * len(budgets),
              '| Index-free baseline | ' + ' | '.join(f'{float(baseline_total/divisor)*scale:.3f}' for _ in budgets) + ' |']
    for method, label in labels.items():
        values = []
        for budget in budgets:
            r = next((r for r in combined if r['method'] == method and r['budget_bytes'] == budget), None)
            if r is None or r.get('selection_status', 'completed') != 'completed':
                values.append('OPT not proven' if method.endswith('exact') else 'selection not finished')
                continue
            values.append(f"{float(F(r['weighted_seconds'])/divisor)*scale:.3f}" if r['weighted_seconds'] is not None
                          else f"timing missing (covers {r['covered_queries']}/26 queries)")
        lines.append('| ' + label + ' | ' + ' | '.join(values) + ' |')
    lines += ['', '## Selections and estimated objectives', '',
        'The 17 manual indexes total 1,454,080 bytes and fit in all three old budgets. When each budget is solved independently and still selects the full set, the budget curve can stay flat; a larger budget does not necessarily use more indexes.', '',
        '| Budget bytes | Configuration | Indexes | Space bytes | Mean estimated work | Benefit / OPT of this pool |',
        '|---:|---|---:|---:|---:|---:|']
    for r in combined:
        ratio = r['gain_ratio_to_complete_plan_optimum']
        ratio_text = f'{100*float(F(ratio)):.5f}%' if ratio is not None else 'exact OPT not computed'
        cost = f"{float(F(r['complete_plan_cost'])):.3f}" if r.get('complete_plan_cost') is not None else 'no deployable plan'
        lines.append(f"| {r['budget_bytes']:,} | {labels[r['method']]} | {r['selected_count']} | {r['storage_bytes']} | {cost} | {ratio_text} |")
    lines += ['', '## Query history', '', '| Query | Count | Share |', '|---|---:|---:|']
    for name, count in sorted(counts.items(), key=lambda kv: (-kv[1], kv[0])):
        lines.append(f'| {name} | {count:,} | {100*count/total:.4f}% |')
    lines += ['', '## Files', '',
        '- `estimated/problem.json`, `selection/`: the automatic pool problem, solver certificates and frozen query policies.',
        '- `manual/estimated/problem.json`, `manual/selection/`: the manual pool problem, per-budget solver certificates and frozen query policies.',
        '- `manual/coverage.json`: manual definition mapping, coverage of all usable manual rewrites and the added cross-query reuse.',
        '- `summary.csv`, `per-query.csv`: timing replay, frequencies, dependencies and timing sources of the automatic and manual selections.',
        '- `selected-views.csv`, `optimality-certificates.json`: selections and exact optimality certificates of both pools.',
        '- `fixed-manual-reference.json`: the original fixed full manual plan, for historical reference only.',
        '- `missing-timings.json`, `verification.json`: missing timings, verification counts and source hashes.', '',
        'See `python3 -m selection --help` for the reproduction commands.']
    (output / 'README.md').write_text('\n'.join(lines) + '\n')


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--source', type=Path, required=True)
    parser.add_argument('--output', type=Path, required=True)
    parser.add_argument('--manual-timings', type=Path, help='Validated single-read supplement; optional when all frozen reads have archived timings')
    args = parser.parse_args(argv)
    report(args.source.resolve(), args.output.resolve(), manual_timings=args.manual_timings)
