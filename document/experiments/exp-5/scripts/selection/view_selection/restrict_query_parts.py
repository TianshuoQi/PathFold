"""Restrict a frozen priced model to indexes from a single original query part."""

import json
from pathlib import Path

from selection.coverage import candidate_coverage
from selection.select import save


def read(path):
    return json.loads(Path(path).read_bytes())


def apply_scope(problem, enumeration):
    rows = {row['id']: row for row in problem['candidates']}
    candidates = {row['id']: row for row in enumeration['candidates']}
    if set(rows) != set(candidates):
        raise ValueError('Priced model and physical enumeration use different candidate universes')

    witnesses = {}
    local_ids = set()
    for use in enumeration['uses']:
        ids = set(use.get('candidate_ids', [])) & rows.keys()
        if use.get('scope') == 'prefix' and use.get('replaced_through_part', 0) > 0:
            for cid in ids:
                witnesses.setdefault(cid, set()).add(use['source'])
        else:
            local_ids.update(ids)

    ambiguous = witnesses.keys() & local_ids
    if ambiguous:
        raise ValueError(f'Candidate has both local and cross-part generator evidence: {sorted(ambiguous)}')

    rejected = set(witnesses)
    while True:
        dependent = {cid for cid, row in rows.items() if set(row.get('requires', ())) & rejected}
        if dependent <= rejected:
            break
        rejected.update(dependent)

    kept = set(rows) - rejected
    updated_queries = []
    discarded_plans = {}
    for query in problem['queries']:
        plans = []
        for plan in query['plans']:
            if set(plan['requires']) <= kept:
                plans.append(plan)
            else:
                discarded_plans.setdefault(query['id'], []).append(plan['id'])
        updated_queries.append(dict(query, plans=plans))

    audit = {
        'scope': 'one_original_query_part_per_index',
        'cross_query_part_plan_composition_allowed': True,
        'forbidden_candidates': {cid: sorted(sources) for cid, sources in sorted(witnesses.items())},
        'dependent_candidates': sorted(rejected - witnesses.keys()),
        'removed_plans': discarded_plans,
        'candidate_count': len(kept),
        'complete_plan_count': sum(len(q['plans']) for q in updated_queries),
        'uses_existing_prices_for_retained_plans': True,
    }
    scoped = dict(problem,
                  candidates=[row for cid, row in rows.items() if cid in kept],
                  queries=updated_queries,
                  conflicts=[pair for pair in problem.get('conflicts', []) if set(pair) <= kept],
                  execution_policy=dict(problem.get('execution_policy', {}),
                                        physical_candidate_scope='one_original_query_part',
                                        cross_query_part_plan_composition=True),
                  cost_coverage=dict(problem.get('cost_coverage', {}),
                                     priced_plan_count=audit['complete_plan_count']),
                  model_provenance=dict(problem.get('model_provenance', {}), single_query_part_scope=audit))
    scoped_universe = dict(enumeration,
                           candidates=[row for cid, row in candidates.items() if cid in kept],
                           uses=[use for use in enumeration['uses']
                                 if set(use.get('candidate_ids', [])) <= kept],
                           conflicts=[pair for pair in enumeration.get('conflicts', []) if set(pair) <= kept])
    coverage = candidate_coverage(scoped, scoped_universe)
    if coverage['status'] != 'passed_candidate_coverage_only':
        raise ValueError(f'Incomplete scoped candidate coverage: {coverage}')
    return scoped, scoped_universe, audit


def affected(rows, rejected):
    return [
        dict(budget_bytes=row['budget_bytes'], method=row['method'],
             history=row.get('history'), rejected=sorted(set(row['selected']) & rejected))
        for row in rows if set(row['selected']) & rejected
    ]


def main():
    runs = Path('selection/runs').resolve()
    campaign = runs / 'view-selection-campaign'
    hl_inputs = runs / 'generated-selection-v17-inputs-2026-11-06'
    bi_origin = runs / 'ldbc-bi-materialized-selection-2026-11-19.TV1KEV'
    bi_selection = bi_origin / 'selection'
    lab_hl = runs / 'hetionet-lsqb-materialized-selection-2026-11-20.X8cW8B'
    for dataset, history, previous in (
            ('hetionet', 'preset', lab_hl / 'hetionet-final/hetionet/selection.json'),
            ('lsqb', 'hotspot', lab_hl / 'lsqb-direct-v8/lsqb/selection.json'),
            ('ldbc-bi', None, bi_origin / 'runtime-grid.8o0joo/campaign-cases.json')):
        if history:
            fresh = campaign / 'hl-timing-v1' / dataset / dataset
            fresh_cases = read(fresh / 'selection.json')
            lab_cases = read(previous)
            problem_path = fresh / 'selection' / history / 'problem.json'
            enumeration_path = hl_inputs / dataset / 'plans/native-enumeration.json'
        else:
            fresh_cases = read(campaign / 'bi-v2/campaign-cases.json')['cases']
            lab_cases = read(previous)['cases']
            problem_path = bi_selection / 'estimated/problem.json'
            enumeration_path = bi_selection / 'source/plans/selection-enumeration.json'
        scoped, universe, audit = apply_scope(read(problem_path), read(enumeration_path))
        rejected = set(audit['forbidden_candidates']) | set(audit['dependent_candidates'])
        audit.update(dataset=dataset, original_problem=str(problem_path), original_enumeration=str(enumeration_path),
                     campaign_affected=affected(fresh_cases, rejected), labserver_affected=affected(lab_cases, rejected))
        folder = campaign / 'single-part' / dataset
        save(folder / 'audit.json', audit)
        if rejected:
            save(folder / 'problem.json', scoped)
            save(folder / 'candidate-universe.json', {'candidates': universe['candidates']})
        print(dataset, 'forbidden', len(audit['forbidden_candidates']),
              'campaign affected', len(audit['campaign_affected']),
              'labserver affected', len(audit['labserver_affected']), flush=True)


if __name__ == '__main__':
    main()
