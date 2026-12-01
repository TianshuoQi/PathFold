"""Check manual-to-automatic definition, storage and query-plan inclusion.

This audit does not generate candidates, change selection inputs, execute graph
queries, or infer query equivalence from similar costs. A missing optimistic
cost bound disproves cost-preserving plan inclusion; equality cannot prove it.
"""
from collections import Counter
from fractions import Fraction as F
import json
import re
from pathlib import Path

from .history import read, save, sha, write_csv
from myscripts.audit_manual_candidate_coverage import digest as coverage_digest


def query_embedding_checks(automatic, manual):
    if automatic.get('cost_unit') != manual.get('cost_unit'):
        raise ValueError('Candidate pools use different cost units')
    aq = {q['id']: q for q in automatic['queries']}
    mq = {q['id']: q for q in manual['queries']}
    if set(aq) != set(mq):
        raise ValueError('Candidate pools cover different queries')
    rows = []
    for qid, q in sorted(mq.items()):
        other = aq[qid]
        if any(F(q[k]) != F(other[k]) for k in ('baseline_cost', 'frequency')):
            raise ValueError('Candidate pools have different baselines or frequencies: ' + qid)
        baseline = F(q['baseline_cost'])
        manual_cost = min([baseline] + [F(p['cost']) for p in q['plans']])
        auto_cost = min([baseline] + [F(p['cost']) for p in other['plans']])
        rows.append({'query_id': qid, 'baseline_cost': str(baseline),
            'manual_best_cost': str(manual_cost), 'automatic_optimistic_cost': str(auto_cost),
            'automatic_plan_count': len(other['plans']),
            'manual_improves_baseline': manual_cost < baseline,
            'cost_embedding_gap': auto_cost > manual_cost,
            'automatic_best_plan_ids': [p['id'] for p in other['plans'] if F(p['cost']) == auto_cost],
            'manual_best_plan_ids': [p['id'] for p in q['plans'] if F(p['cost']) == manual_cost],
            'interpretation': 'Optimistic automatic minimum over every supplied plan, ignoring space and conflicts; equality is not a semantic proof'})
    return rows


def summarize(output):
    output = Path(output).resolve()
    session = read(output / 'session.json')
    source = Path(session['source'])
    enum_path = source / 'manual-subset-v3/enumeration-final/result.json'
    prepared_path = source / 'full-pool-selection-v1/native-estimates/prepared.json'
    folder = output / 'subset-audit'
    definition_path = folder / 'definitions/audit.json'
    if not definition_path.is_file():
        definition_path = source / 'manual-subset-v3/coverage-audit-final/audit.json'
    automatic_path, manual_path = output / 'automatic/problem.json', output / 'manual/problem.json'
    automatic, manual = read(automatic_path), read(manual_path)
    # The structural checker fingerprints ordinary JSON numbers, not the
    # rational-string reader used for selection objectives.
    enumeration = json.loads(enum_path.read_text())
    prepared, definitions = read(prepared_path), read(definition_path)
    if sha(enum_path) != session['input_sha256'][str(enum_path)]:
        raise ValueError('Enumeration differs from the measured selection input')
    if sha(prepared_path) != session['input_sha256'][str(prepared_path)]:
        raise ValueError('Priced plan texts differ from the measured selection input')
    if definitions['inputs']['enumeration_sha256'] != coverage_digest(enumeration):
        raise ValueError('Definition audit belongs to another enumeration')
    catalog_path = Path(definitions['input_files']['manual_catalog'])
    catalog = json.loads(catalog_path.read_text())
    if coverage_digest(catalog) != definitions['inputs']['manual_catalog_sha256']:
        raise ValueError('Manual catalog differs from the definition audit')
    ac = {c['id']: c for c in automatic['candidates']}
    mc = {c['id']: c for c in manual['candidates']}
    if set(mc) != {c['id'] for c in catalog['candidates']}:
        raise ValueError('Manual comparison does not retain the audited original units')
    active = {cid for q in manual['queries'] for p in q['plans'] for cid in p['requires']}
    units = []
    for unit in definitions['rows']:
        mid = unit['manual_id']
        matches = [m for m in unit['matches'] if m['automatic_id'] + '-native' in ac]
        counterparts = [m['automatic_id'] + '-native' for m in matches]
        sizes = [F(ac[c]['size_bytes']) for c in counterparts]
        manual_size = F(mc[mid]['size_bytes'])
        units.append({'manual_id': mid, 'active_in_retained_workload': mid in active,
            'definition_status': unit['definition_exists'], 'automatic_ids': counterparts,
            'manual_estimated_bytes': str(manual_size),
            'minimum_counterpart_estimated_bytes': str(min(sizes)) if sizes else None,
            'counterpart_not_more_expensive': bool(sizes) and min(sizes) <= manual_size,
            'manual_dependencies': mc[mid].get('requires', []),
            'automatic_dependencies': {cid: ac[cid].get('requires', []) for cid in counterparts},
            'conditions': sorted({c for m in matches for c in m.get('conditions', [])}),
            'scope': 'Individual logical-unit counterparts only; dependencies and presence/default layout can change configuration space'})
    queries = query_embedding_checks(automatic, manual)
    stages = {}
    for stage in enumeration['coverage']:
        stages.setdefault(stage['query'], []).append({k: stage.get(k) for k in
            ('source', 'status', 'reasons', 'truncated', 'candidates')})
    for row in queries:
        row['enumeration_stages'] = stages.get(row['query_id'], [])
        generation = prepared['queries'].get(row['query_id'], {})
        row['plan_generation'] = {k: generation.get(k) for k in
            ('truncated', 'truncation_reasons', 'counts', 'limits', 'scope')}
    requests = read(output / 'requests.json')
    bi17 = next((r['shared_query_id'] for r in requests if r['template_id'] == 'bi17'), None)
    bi17_detail = None
    if bi17:
        q = next(q for q in automatic['queries'] if q['id'] == bi17)
        proposals = {p['id']: p for p in prepared['pending_plans']}
        jobs = {j['id']: j for j in prepared['jobs']}
        checks = []
        for plan in q['plans']:
            proposal = proposals[plan['id']]
            component, = proposal['evidence']['components']
            text = jobs[component['job_id']]['cypher']
            if 'WITH DISTINCT' not in text:
                raise ValueError('Unexpected BI17 projection structure')
            suffix = text.split('WITH DISTINCT', 1)[1]
            checks.append({'plan_id': plan['id'], 'job_id': component['job_id'],
                'native_access_after_first_distinct': 'IVF_' in suffix or 'iv_' in suffix,
                'recursive_replyof_after_first_distinct': any(
                    '*' in body and 'REPLYOF' in body.upper()
                    for body in re.findall(r'\[([^\]]*)\]', suffix))})
        bi17_detail = {'query_id': bi17, 'plan_count': len(checks),
            'plans_with_suffix_native_access': sum(c['native_access_after_first_distinct'] for c in checks),
            'plans_retaining_suffix_recursion': sum(c['recursive_replyof_after_first_distinct'] for c in checks),
            'plans': checks}
        save(folder / 'bi17-plan-coverage.json', bi17_detail)
    gaps = [r for r in queries if r['cost_embedding_gap']]
    paths = [enum_path, prepared_path, definition_path, catalog_path, automatic_path, manual_path]
    report = {'status': 'cost_preserving_manual_plan_embedding_disproved' if gaps else 'passed_query_cost_coverage_physical_embedding_unproved',
        'manual_candidate_count': len(units), 'automatic_candidate_count': len(ac),
        'definition_status_counts': dict(Counter(r['definition_status'] for r in units)),
        'all_manual_units_have_logical_counterparts': all(r['automatic_ids'] for r in units),
        'strict_definition_subset_proved': definitions['strict_subset_proved'],
        'physical_configuration_embedding_proved': False,
        'manual_plan_embedding_proved': False,
        'query_cost_coverage_passed': not gaps,
        'cost_embedding_gap_queries': [r['query_id'] for r in gaps],
        'truncated_query_plan_searches': [r['query_id'] for r in queries if r['plan_generation'].get('truncated')],
        'automatic_queries': len(queries), 'automatic_plans': sum(len(q['plans']) for q in automatic['queries']),
        'input_sha256': {str(p): sha(p) for p in paths},
        'units': units, 'queries': queries, 'bi17_plan_coverage': bi17_detail,
        'scope': 'Audit of these frozen experiment inputs; numeric cost coverage is separate from semantic and physical configuration embedding',
        'optimization_consequence': 'Automatic model-optimality is only over supplied plans; candidate membership alone gives no manual-plan dominance guarantee; approximate algorithms and measured latencies have no such guarantee even when semantic inclusion is proved'}
    save(folder / 'report.json', report)
    write_csv(folder / 'candidate-correspondence.csv', units)
    write_csv(folder / 'query-cost-embedding.csv', [{k: r[k] for k in
        ('query_id', 'baseline_cost', 'manual_best_cost', 'automatic_optimistic_cost',
         'automatic_plan_count', 'manual_improves_baseline', 'cost_embedding_gap')} for r in queries])
    correspondence_count = sum(bool(r['automatic_ids']) for r in units)
    conclusion = 'found a counterexample to cost-preserving containment of query plans' if gaps else 'containment of complete query plans not yet proven'
    lines = ['# Containment check of the manual pool in the automatic pool', '',
        f'Conclusion: {correspondence_count}/{len(units)} manual units have a logical counterpart; {conclusion}.', '',
        f'Strict definition proof counts: {report["definition_status_counts"]}. A conditional correspondence is not a containment proof for physical configurations or complete query plans.', '',
        f'Ignoring the space constraint and allowing all {len(ac)} automatic candidates, {len(gaps)} query classes still lack a priced automatic plan that costs no more than the manual plan. '
        'The comparison below uses numbers of the same estimated model only; model costs are not measured seconds.', '',
        '| Query | Original query estimated cost | Best manual estimated cost | Optimistic minimum cost of all automatic plans |',
        '| --- | ---: | ---: | ---: |']
    for r in (gaps if gaps else [r for r in queries if r['manual_improves_baseline']]):
        lines.append('| ' + ' | '.join(r[k] for k in
            ('query_id', 'baseline_cost', 'manual_best_cost', 'automatic_optimistic_cost')) + ' |')
    lines += ['', '## Coverage and search records', '']
    for r in gaps:
        rejected = [s['source'] + ': ' + '; '.join(s['reasons'] or [])
                    for s in r['enumeration_stages'] if s['status'] == 'unsupported']
        generation = r['plan_generation']
        lines.append(f'- {r["query_id"]}: combination search truncated={generation.get("truncated")}; '
                     f'limits={generation.get("limits")}; unsupported stages: ' + ' / '.join(rejected))
    if bi17_detail:
        lines += ['', f'BI17 has {bi17_detail["plan_count"]} priced plans; '
                  f'{bi17_detail["plans_with_suffix_native_access"]} use automatic indexes for the second half, '
                  f'and {bi17_detail["plans_retaining_suffix_recursion"]} keep the recursion.']
    more_expensive = [r['manual_id'] for r in units if r['automatic_ids'] and not r['counterpart_not_more_expensive']]
    lines += ['', f'{len(more_expensive)} automatic counterparts have a higher per-unit estimated space than their manual unit: ' + ', '.join(more_expensive) + '. '
              'The space comparison does not yet account for different build dependencies and says nothing about which full configuration is larger.', '',
        '## Reproduction and evidence', '',
        '`python3 -m selection ldbc subset-audit --output <experiment dir>`', '',
        '`report.json` keeps the input hashes and all query and definition mappings; `candidate-correspondence.csv` compares the mapping, estimated space and dependencies of each manual unit; '
        '`query-cost-embedding.csv` checks all retained structures; `bi17-plan-coverage.json` lists the second-half coverage of the BI17 plans.', '',
        'If this directory has `bi17-original-output.json` and `bi17-without-interval-diagnostic-output.json`, they are read-only metadata diagnostics of the current enumerator. '
        'The latter removes the time addition to isolate the rejection reason; it is not equivalent to the original query and is not used for selection or timing.', '',
        ('These cost counterexamples do not refute the optimality of the solver on the given model; they refute the experimental premise that the existing automatic complete plans cover the manual reads.'
         if gaps else 'The per-query estimated cost coverage passed. Semantic correspondence is still subject to the declared constraints; the physical space and dependencies of the automatic and manual pools differ, so containment at an arbitrary budget cannot be derived from the numbers.'), '']
    (folder / 'README.md').write_text('\n'.join(lines))
    print({'status': report['status'], 'logical_counterparts': len(units),
           'query_cost_embedding_gaps': report['cost_embedding_gap_queries']}, flush=True)
    return report
