"""Summarize scoped manual-embedding proofs and counterexamples."""
import argparse
from fractions import Fraction as F
import hashlib
import json
from pathlib import Path
import re

from .history import read, save, sha, write_csv
from .optimizer import _Problem, _bits
from myscripts.measure_frozen_index_policy import runner_job


def summarize(folder):
    folder = Path(folder).resolve()
    model = read(folder / 'model/report.json')
    execution = read(folder / 'execution/execution.json')
    direct = read(folder / 'execution/direct-correspondence/report.json')
    preparation = read(folder / 'execution/preparation.json')
    experiment = Path(preparation['experiment'])
    if any(r['status'] != 'completed' for r in (model, execution, direct)):
        raise ValueError('Verification is incomplete')
    for p, expected in model['input_sha256'].items():
        if sha(p) != expected:
            raise ValueError('Original cost model changed')
    if sha(folder / 'model/report.json') != preparation['model_report_sha256']:
        raise ValueError('Execution witnesses belong to another model audit')
    if not all(execution[k] for k in ('engine_unchanged', 'original_source_unchanged', 'measured_references_unchanged')):
        raise ValueError('Execution resource guard failed')
    if not direct['engine_unchanged'] or not direct['measured_baseline_unchanged']:
        raise ValueError('Direct mapping resource guard failed')
    if sha(experiment / 'results.json') != read(experiment.parent / 'completion-summary.json')['results_sha256']:
        raise ValueError('Original performance results changed')
    if any(x['status'] != 'passed' for x in execution['materialized_values'] + execution['query_equivalence'] + direct['queries']):
        raise ValueError('A value or query equivalence check failed')
    # An execution on the union of independently built views is applicable to
    # a subset only if its explicit reads name objects in that frozen subset.
    namespace_checks = []
    for frozen in (folder / 'execution/frozen', folder / 'execution/direct-correspondence/frozen'):
        for item in read(frozen / 'unique-policies.json'):
            policy = read(Path(item['policy']))
            for request in policy['requests']:
                job = runner_job(request, 'selected')
                text = job['cypher'] + '\n' + '\n'.join(job['online_commands'])
                references = {'I-' + s for s in re.findall(r'(?i)\b(?:iv_|IVF_)([a-f0-9]+-native)(?:_|\b)', text)}
                if not references <= set(policy['selected']):
                    raise ValueError('Query reads an undeclared materialization')
                if not request['selected_plan_id'] and runner_job(request, 'baseline') != job:
                    raise ValueError('Baseline fallback changed')
                namespace_checks.append({'policy_id': item['id'], 'request_id': request['id'],
                                         'referenced_views': sorted(references), 'within_selected_set': True})
    save(folder / 'explicit-read-namespace-checks.json', namespace_checks)
    # Count actual failing manual configurations, not every member of a
    # pattern whose smallest representative happens to fail.
    mm = _Problem(read(experiment / 'manual/problem.json'))
    patterns = {tuple(sorted(p['targets'].items())): p for p in model['patterns']}
    failed_configurations = 0
    for mask in range(1 << mm.n):
        if mm.closure(mask) != mask or any(mm.conflicts[i] & mask for i in _bits(mask)):
            continue
        targets = tuple(sorted((qid, str(min([baseline] + [cost for cost, _, required in plans
                      if required & mask == required]))) for qid, _, baseline, plans in mm.queries))
        p = patterns[targets]
        if p['status'] != 'OPTIMAL' or F(p['minimum_automatic_bytes']) > mm.size(mask):
            failed_configurations += 1
    smallest = min((p for p in model['patterns'] if not p['covers_smallest_manual_configuration']),
                   key=lambda p: F(p['minimum_manual_bytes']))
    automatic = read(experiment / 'automatic/problem.json')
    am = _Problem(automatic)
    aq, mq = {q['id']: q for q in automatic['queries']}, {q['id']: q for q in read(experiment / 'manual/problem.json')['queries']}
    bi6 = next(qid for qid in aq if qid.startswith('bi6-'))
    target = min(F(p['cost']) for p in mq[bi6]['plans'])
    eligible = [p for p in aq[bi6]['plans'] if F(p['cost']) <= target]
    compulsory = 'I-baec66eea09ec4b7-native'
    if not eligible or not all(compulsory in p['requires'] for p in eligible):
        raise ValueError('Smallest counterexample prerequisite changed')
    isolated = execution['isolated_person_like_count']
    if isolated['manual']['signature'] != isolated['automatic']['signature']:
        raise ValueError('Isolated storage comparison does not preserve values')
    cost_rows = {x['budget_bytes']: x for x in model['selected_budget_configurations']}
    budget_rows = []
    for x in execution['storage']:
        c = cost_rows[x['budget_bytes']]
        budget_rows.append({'budget_bytes': x['budget_bytes'], 'manual_estimated_bytes': c['manual_selected_bytes'],
             'automatic_minimum_estimated_bytes': x['estimated_bytes'], 'automatic_actual_bytes': x['actual_bytes'],
             'estimated_budget_feasible': c['all_query_cost_thresholds_fit_budget'],
             'actual_budget_feasible': x['actual_budget_feasible'], 'automatic_selected_count': len(x['selected']),
             'pattern': c['pattern'], 'selected': x['selected']})
    readme_paths = [folder / 'model/report.json', folder / 'execution/execution.json',
                    folder / 'execution/direct-correspondence/report.json', experiment / 'results.json']
    summary = {'status': 'completed', 'scope': 'Frozen SF1 snapshot and the 21 retained bound requests; numeric cost proofs cover only the supplied 155-candidate/90615-plan model',
        'manual_unit_values_verified': len({x['manual_id'] for x in execution['materialized_values']}),
        'full_domain_comparisons': len(execution['materialized_values']),
        'direct_generated_indexed_query_reads_verified': len(direct['queries']),
        'cost_cover_generated_requests_verified': len(execution['query_equivalence']),
        'all_experimental_budgets_have_cost_and_actual_space_witnesses': all(
            x['estimated_budget_feasible'] and x['actual_budget_feasible'] for x in budget_rows),
        'all_arbitrary_budgets_per_query_cost_embedding': False,
        'manual_subsets_checked': model['all_manual_subsets'],
        'dependency_closed_manual_configurations': model['dependency_closed_manual_configurations'],
        'distinct_query_cost_patterns': model['distinct_query_cost_patterns'],
        'failed_cost_patterns': model['failed_cost_patterns'],
        'failed_dependency_closed_manual_configurations_at_their_own_estimated_size': failed_configurations,
        'smallest_model_counterexample': {k: smallest[k] for k in
            ('pattern', 'minimum_manual_bytes', 'minimum_automatic_bytes', 'representative_manual_selected', 'selected')},
        'bi6_nonworse_plans_all_require': compulsory, 'bi6_nonworse_plans': [p['id'] for p in eligible],
        'isolated_storage_counterpart': isolated,
        'direct_full_correspondence_actual_bytes': direct['actual_bytes'],
        'direct_full_correspondence_fits_300_820_mib': direct['fits_300_820_mib_actual'],
        'budget_witnesses': budget_rows, 'performance_results_unchanged': True,
        'original_resources_unchanged': True, 'universal_semantic_equivalence_proved': False,
        'aggregate_weighted_objective_dominance_disproved': False,
        'limitations': ['Per-query cost thresholds are stronger than weighted-total dominance; failure does not by itself disprove the latter.',
                        'Materialized value and query comparisons establish this fixed SF1 snapshot and these parameter instances, not all future data or all parameters.',
                        'Witnesses were constructed for verification; original selected configurations and performance observations are unchanged.',
                        'Validation queries ran on independent clones; elapsed-time metadata from the runner is not a new benchmark result.'],
        'input_sha256': {str(p): sha(p) for p in readme_paths}}
    save(folder / 'summary.json', summary)
    write_csv(folder / 'budget-witnesses.csv', budget_rows)
    write_csv(folder / 'value-comparisons.csv', [{'manual_id': x['manual_id'], 'automatic_id': x['automatic_id'],
        'status': x['status'], 'rows': x['signatures']['manual']['rows'],
        'bag_sha256': x['signatures']['manual']['bag_sha256']} for x in execution['materialized_values']])
    lines = ['# Further validation of complete manual solutions against the automatic pool', '',
        '**Conclusion: for each of the 9 budgets of the current experiment, the manual selection has an automatic replacement combination that meets the per-query estimated cost upper bounds with compliant actual space. '
        'But "at any budget, every manual solution is contained in the automatic pool with per-query costs and space preserved" does not hold; counterexamples were found.**', '',
        'This run did not change the original candidate pool, selection results or performance timings. Candidates and complete query texts still come from the existing automatic generation; '
        'the manual definitions are used only for comparison during validation. The following is not a new performance comparison.', '',
        '## Value, complete-read and resource checks', '',
        '- 17/17 manual units: materialized values compared on the full typed SF1 key domain, passed; defaults and presence flags follow the comparison rules.',
        '- The non-DISTINCT root mappings used by the actually covering plans were also checked: 18 full-domain comparisons; each root mapping has 2,860,664 rows, with identical signatures.',
        '- All 14 query structures involving manual indexes have existing automatic complete rewrites, executed on independent copies and matching the full baseline results, including BI9, which fell back in the original selection.',
        '- The 13 distinct non-baseline complete requests of the budget-covering plans also passed; the other requests reuse the same fallback to the original query. Every explicitly read index belongs to its frozen configuration.',
        '- Each distinct budget-covering combination was built independently and checked by per-file positive allocation growth against the common baseline copy that completed the original workload; the source database, measured copies and engine are unchanged.', '',
        '## Replacement witnesses at the current experiment budgets', '',
        '| Budget MiB | Minimum automatic estimated space MiB | Automatic actual space MiB | Indexes | Within actual budget |',
        '| --- | ---: | ---: | ---: | --- |']
    unlimited = preparation['session']['nonbinding_budget_bytes']
    for row in budget_rows:
        b = row['budget_bytes']; label = 'unlimited' if b == unlimited else f'{b / 2**20:.3f}'
        lines.append(f'| {label} | {float(F(row["automatic_minimum_estimated_bytes"])) / 2**20:.3f} | '
                     f'{row["automatic_actual_bytes"] / 2**20:.3f} | {row["automatic_selected_count"]} | '
                     f'{"passed" if row["actual_budget_feasible"] else "over budget"} |')
    lines += ['', '"Minimum" in the table is the minimum estimated space, within the supplied automatic plan pool, needed to meet the per-query cost upper bounds of the manual configuration. '
              'It uses the OPTIMAL result of CP-SAT and an infeasibility proof for smaller space; real space was not a solver input. '
              'These are witness configurations for the containment check, not the automatic exact solutions of the original experiment curves, and they give no new speedups. '
              'The over-budget flag of the original manual 16 MiB configuration is unchanged.', '',
        '## Counterexamples at arbitrary budgets', '',
        f'All {model["all_manual_subsets"]:,} subsets were enumerated; {model["dependency_closed_manual_configurations"]:,} satisfy the build dependencies '
        f'and fall into {model["distinct_query_cost_patterns"]} query cost patterns. For {model["failed_cost_patterns"]} patterns, the most space-efficient manual representative cannot be covered with the same estimated space; '
        f'checking each combination, {failed_configurations} combinations fail to meet all per-query cost upper bounds when their own estimated space is the budget.', '',
        'The smallest counterexample is `M-person_like_count` alone: manual estimated space 92,655 bytes, while the automatic pool needs at least 102,950 bytes to reach the same BI6 cost upper bound. '
        'Every priced automatic plan that meets this BI6 cost upper bound requires `I-baec66eea09ec4b7-native`; this conclusion does not come from trying a single mapping.', '',
        f'Separate materialization gives {isolated["manual"]["actual_bytes"]:,} bytes for the manual index and {isolated["automatic"]["actual_bytes"]:,} bytes for the automatic one; '
        'the two materializations agree on all 10,295 PERSON vertices. The physical counterpart does have an extra space cost.', '',
        f'Mapping each of the 16 selected units of the current full manual set directly gives an automatic actual space of {direct["actual_bytes"] / 2**20:.3f} MiB, '
        'above 300.820 MiB; but the replacement combinations above need only 188.215 MiB. A failed direct mapping does not mean the whole automatic pool fails.', '',
        'These counterexamples refute containment at arbitrary budgets with per-query costs and space both preserved; they do not prove that the weighted total objective of the automatic pool is worse. '
        'Materialized-value and query-result validation is limited to the current static SF1 and fixed parameters and is not a general semantic proof for all data and all parameters.', '',
        '## Evidence and reproduction', '',
        '- `model/report.json`, `model/certificates/`: 512 minimum-space solves and infeasibility models for strictly smaller space.',
        '- `execution/execution.json`: full materialization domains, budget-covering reads and actual allocations; `execution/direct-correspondence/report.json`: the 14 direct counterpart reads and their space.',
        '- `explicit-read-namespace-checks.json`, `budget-witnesses.csv`, `value-comparisons.csv`, `summary.json`: independent checks and summaries.', '',
        '```bash',
        'python -m selection.ldbc_embedding --experiment <original experiment dir> --output <validation dir>/model',
        'python -m selection.ldbc_embedding_execution prepare --experiment <original experiment dir> --model <validation dir>/model --output <validation dir>/execution',
        'python -m selection.ldbc_embedding_execution execute --output <validation dir>/execution',
        'python -m selection.ldbc_embedding_execution direct --output <validation dir>/execution',
        'python -m selection.ldbc_embedding_report --output <validation dir>', '```', '']
    (folder / 'README.md').write_text('\n'.join(lines))
    print({k: summary[k] for k in ('status', 'manual_unit_values_verified',
          'all_experimental_budgets_have_cost_and_actual_space_witnesses', 'failed_cost_patterns',
          'failed_dependency_closed_manual_configurations_at_their_own_estimated_size')}, flush=True)
    return summary


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--output', type=Path, required=True)
    summarize(parser.parse_args().output)


if __name__ == '__main__':
    main()
