"""Replay frozen budget-dependent selections from the original manual pool."""
from fractions import Fraction as F
from pathlib import Path

from .history import read, save, sha, replay_total, valid_raw_timing


def available_timing(query, original, baseline, supplemental, selected):
    """Never use a timing for an unselected dependency or another query text."""
    if not set(query['requires']) <= set(selected):
        raise ValueError('Manual read requires an unselected index')
    if supplemental and supplemental['query_id'] == query['id']:
        if supplemental['cypher'] != query['explicit'] or supplemental['requires'] != query['requires']:
            raise ValueError('Supplemental timing is for a different manual read')
        return {**supplemental['timing'], 'source_kind': 'manual_supplement',
            'reuse': ('same_index_set' if set(supplemental['catalog_selected']) == set(selected)
                      else 'same_plan_other_configuration'), 'source': supplemental['evidence_path']}
    if original['input']['explicit'] != query['explicit'] or original['input']['requires'] != query['requires']:
        return None
    measured = original['measurement']
    if measured['status'] != 'measured' or measured['policy']['signature'] != baseline['signature']:
        raise ValueError('Manual timing did not pass original result validation')
    return {'seconds': measured['policy']['seconds'], 'timed_samples': 5,
        'source_kind': 'manual_deployment', 'source': original['source'],
        'reuse': 'same_index_set' if set(original['selected']) == set(selected) else 'same_plan_other_configuration'}


def replay_manual(source, output, counts, baseline, tracked, *, supplemental_path=None):
    root = output / 'manual'
    if not (root / 'selection/selection-summary.json').is_file():
        raise ValueError('Prepare and select the manual candidate pool before replay; fixed manual sets are reference-only')
    problem = tracked(root / 'estimated/problem.json')
    automatic = read(output / 'estimated/problem.json')
    ap = {q['id']: (q['frequency'], q['baseline_cost']) for q in automatic['queries']}
    if ap != {q['id']: (q['frequency'], q['baseline_cost']) for q in problem['queries']}:
        raise ValueError('Manual and automatic objectives do not share baselines/frequencies')
    inputs = tracked(root / 'frozen-inputs.json')
    query_by_instance = {q['id']: q for q in inputs['queries']}
    enumeration = tracked(root / 'execution-enumeration.json')
    qs = {q['shared_query_id']: q for q in enumeration['input']['queries']}
    old_inputs = {q['id']: q for q in tracked(source / 'manual/frozen-inputs.json')['queries']}
    original_report = tracked(source / 'manual/manual-report.json')
    completion = tracked(source / 'manual/manual-completed.json')
    if completion['report_sha256'] != sha(source / 'manual/manual-report.json'):
        raise ValueError('Archived manual report changed since validation')
    state = tracked(source / 'manual/build-state.json')
    supplemental = None
    if supplemental_path:
        supplemental_path = Path(supplemental_path)
        supplemental = tracked(supplemental_path)
        if (supplemental['status'] != 'complete' or not supplemental['catalog_unchanged']
                or supplemental['engine'] != state['contract']['engine']
                or supplemental['dataset'] != state['contract']['dataset']
                or supplemental['baseline_sha256'] != sha(source / 'manual/manual-report.json')):
            raise ValueError('Supplemental timing context differs from the archived experiment')
        for key in ('request', 'raw', 'checkpoint'):
            path = supplemental['raw_output' if key == 'raw' else key]
            if sha(path) != supplemental[key + '_sha256']:
                raise ValueError('Supplemental raw timing changed')
        request = tracked(supplemental['request'])
        checkpoint = tracked(supplemental['checkpoint'])
        iid = supplemental['query_id']
        checked = valid_raw_timing(checkpoint['result'], request, query_by_instance[iid]['explicit'],
                                   original_report['explicit']['queries'][iid]['baseline']['signature'])
        if checked != supplemental['timing'] or len(request['queries']) != 1 or request['runs'] != 5 or request['warmup'] != 1:
            raise ValueError('Supplemental sample protocol or summary differs')
        supplemental['evidence_path'] = str(supplemental_path.resolve())
    rows, details, certificates, chosen = [], [], [], []
    base_total = sum(counts[qs[sid]['template_id']] * F(v['seconds']) for sid, v in baseline.items())
    definitions = {c['id']: c for c in enumeration['candidates']}
    for summary in tracked(root / 'selection/selection-summary.json'):
        if summary['method'] not in ('plan-approx', 'plan-exact'):
            raise ValueError('Manual replay only accepts query-rewrite selection')
        budget, method = summary['budget_bytes'], summary['method'].replace('plan-', 'manual-')
        folder = root / 'selection' / str(budget) / summary['method']
        decision = tracked(folder / 'deployment-selection.json')
        if not decision['feasible'] or F(decision['size_bytes']) > budget:
            raise ValueError('Infeasible manual subset')
        individual, frozen = [], []
        for plan in decision['query_plans']:
            sid, pid = plan['query'], plan['plan']
            query = query_by_instance[qs[sid]['id']]
            requires = query['requires'] if pid else []
            if pid and pid != 'manual-read:' + sid:
                raise ValueError('Frozen manual plan does not belong to this query')
            previous = {'input': old_inputs[query['id']],
                'measurement': original_report['explicit']['queries'][query['id']],
                'selected': state['selected'], 'source': str(source / 'manual/manual-report.json')}
            if pid:
                timing = available_timing(query, previous, baseline[sid], supplemental, decision['selected'])
            else:
                # Prefer the same query in the same manual index catalog, even
                # when it is a baseline-only read. Never reuse an indexed read
                # as the fallback for a subset missing its dependency.
                timing = available_timing({**query, 'explicit': query['baseline'], 'requires': []},
                    previous, baseline[sid], None, decision['selected'])
                if timing is None:
                    timing = {'seconds': baseline[sid]['seconds'], 'source_kind': 'original_baseline',
                        'reuse': 'baseline', 'source': str(source / 'manual/manual-report.json')}
            name = query['name']
            individual.append({'budget_bytes': budget, 'method': method, 'query': name,
                'count': counts[name], 'plan_id': pid, 'seconds': timing['seconds'] if timing else None,
                'weighted_seconds': str(counts[name] * F(timing['seconds'])) if timing else None,
                'source_kind': timing['source_kind'] if timing else 'missing',
                'reuse': timing['reuse'] if timing else 'missing', 'estimated_work': plan['cost'],
                'requires': requires, 'timing_evidence': timing})
            frozen.append({'query': name, 'shared_query_id': sid, 'plan_id': pid,
                'cypher': query['explicit'] if pid else query['baseline'], 'parameters': {},
                'count': counts[name], 'requires': requires})
        save(folder / 'frozen-replay-policy.json', {'selected': decision['selected'], 'queries': frozen,
            'selection_uses_timings': False, 'executes_queries': False})
        stats = replay_total(individual, counts)
        rows.append({**summary, 'method': method, 'candidate_pool': 'manual', **stats,
            'speedup': str(base_total / F(stats['weighted_seconds'])) if stats['weighted_seconds'] is not None else None})
        details.extend(individual)
        for cid in decision['selected']:
            chosen.append({'budget_bytes': budget, 'method': method, 'candidate_id': cid,
                'keys': definitions[cid]['keys'], 'source_query': definitions[cid]['source_query']})
        if method == 'manual-exact':
            proof = tracked(folder / 'selection.json')
            if not proof['optimal'] or proof['certificate']['strict_improvement_status'] != 'INFEASIBLE':
                raise ValueError('Manual exact optimum lacks its certificate')
            certificates.append({'budget_bytes': budget, 'method': method,
                'objective': proof['objective'], 'certificate': proof['certificate'],
                'statistics': proof['statistics'], 'path': str(folder / 'selection.json')})
    return rows, details, certificates, chosen
