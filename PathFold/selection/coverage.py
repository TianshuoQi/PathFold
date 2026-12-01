"""Coverage audit for declared candidates and costed query rewrites.

Generator coverage and successful pricing are independent claims.  The helpers
here never promote missing upstream metadata to a complete search.
"""
import copy
from fractions import Fraction
import hashlib
import json


MODEL_METADATA = ('cost_unit', 'cost_model_version', 'statistics_schema_version',
                  'statistics_fingerprint', 'plan_fingerprint', 'model_provenance',
                  'execution_policy', 'candidate_generation', 'cost_coverage',
                  'coverage_summary', 'model_context')


def fingerprint(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(',', ':'),
                                    default=str).encode()).hexdigest()


def model_metadata(value):
    """Preserve model identity through direct solvers and frozen deployments."""
    result = {key: copy.deepcopy(value[key]) for key in MODEL_METADATA if key in value}
    if 'context' in value:
        result.setdefault('model_context', copy.deepcopy(value['context']))
        for key in MODEL_METADATA:
            if key in value['context']:
                result.setdefault(key, copy.deepcopy(value['context'][key]))
    return result


def _combine(values):
    if any(value is False for value in values):
        return False
    return True if values and all(value is True for value in values) else None


def _any_truncated(value):
    if isinstance(value, dict):
        return value.get('truncated') is True or any(_any_truncated(child) for key, child in value.items()
            if key not in ('limits', 'input_limits', 'scope', 'exploration', 'counts', 'rejections'))
    return isinstance(value, list) and any(_any_truncated(child) for child in value)


def _generation(records, upstream, scope, expected=()):
    complete, truncated, reasons = [], [], []
    for label, record in records:
        if not isinstance(record, dict):
            complete.append(None)
            reasons.append({'source': label, 'reason': 'missing_generation_metadata'})
            continue
        flag = record.get('generation_complete', record.get('complete'))
        cut = record.get('truncated')
        if cut is True:
            flag = False
        # A finished enumerator search explicitly reports truncated:false.
        # A bare object with no flags, however, establishes nothing.
        if flag is None and cut is False and 'complete' not in record and 'generation_complete' not in record:
            flag = True
        if record.get('invalid_input_uses') or record.get('unsupported'):
            flag = False
        complete.append(flag if isinstance(flag, bool) else None)
        truncated.append(cut if isinstance(cut, bool) else None)
        for reason in record.get('truncation_reasons', []):
            reasons.append({'source': label, 'reason': reason})
        if cut is True and not record.get('truncation_reasons'):
            reasons.append({'source': label, 'reason': 'upstream_search_truncated'})
        if flag is None:
            reasons.append({'source': label, 'reason': 'missing_generation_metadata'})
    present = {label for label, _ in records}
    for missing in sorted(set(expected) - present):
        complete.append(None)
        reasons.append({'source': missing, 'reason': 'missing_generation_metadata'})
    return {'complete': _combine(complete),
            'truncated': True if True in truncated else False if truncated and all(v is False for v in truncated) else None,
            'scope': scope, 'reasons': reasons, 'upstream': copy.deepcopy(upstream)}


def _count_reuse_generation(report, expected):
    """A second applicability search cannot inherit the enumerator's flags.

    Ineligible consumers are explicitly outside this pass's declared grammar;
    only completed eligibility checks or completed supported searches establish
    completeness within that restricted scope. Missing and bounded searches
    remain unknown and incomplete, respectively.
    """
    rows = []
    for row in report.get('queries', []):
        record = copy.deepcopy(row)
        if row.get('status') in ('complete_for_supported_grammar', 'outside_supported_consumer_grammar'):
            record.update(generation_complete=True, truncated=False)
        elif row.get('status') == 'bounded':
            record.update(generation_complete=False, truncated=True,
                          truncation_reasons=['cross_query_count_reuse_work_budget'])
        # A contradictory raw truncation flag remains authoritative.
        if row.get('truncated') is True:
            record.update(generation_complete=False, truncated=True)
        rows.append((row.get('query_id', ''), record))
    result = _generation(rows, report,
        'cross_query_COUNT_applicability_within_supported_grammar_and_declared_read_limits', expected)
    result['excluded_queries'] = [{key: row[key] for key in ('query_id', 'reason') if key in row}
                                  for row in report.get('queries', [])
                                  if row.get('status') == 'outside_supported_consumer_grammar']
    return result


def summarize_coverage(enumeration=None, prepared=None, *, cost_coverage=None):
    """Keep candidate search, plan composition and pricing as separate claims.

    Raw records (including unknown fields and search limits) remain attached for
    auditing.  Completeness is restricted to each generator's supported scope;
    even three complete layers do not prove exhaustive legal rewriting.
    """
    enumeration, prepared = enumeration or {}, prepared or {}
    expected = [q['id'] for q in enumeration.get('input', {}).get('queries', [])]
    search = enumeration.get('query_search')
    if 'candidate_generation' in prepared:
        candidate = copy.deepcopy(prepared['candidate_generation'])
        if not isinstance(candidate, dict):
            candidate = _generation([], candidate, 'candidate_generation', expected)
    elif isinstance(enumeration.get('candidate_generation'), dict):
        candidate = _generation([('declared', enumeration['candidate_generation'])],
                                enumeration['candidate_generation'], 'candidate_generation')
    else:
        rows = [(row.get('query', row.get('query_id', str(i))), row)
                for i, row in enumerate(search or [])]
        candidate = _generation(rows, {**{key: enumeration[key] for key in
            ('query_search', 'coverage', 'limits') if key in enumeration},
            'input_limits': copy.deepcopy(enumeration.get('input', {}).get('limits'))},
            'candidate_generation', expected)
        for row in enumeration.get('coverage', []):
            if row.get('status') in ('error', 'bind_error', 'unsupported') or row.get('truncated') is True:
                candidate['complete'] = False
                if row.get('truncated') is True:
                    candidate['truncated'] = True
                candidate['reasons'].append({'source': row.get('source', row.get('query')),
                    'reason': row.get('status', 'truncated'), 'details': copy.deepcopy(row.get('reasons', []))})
    if isinstance(enumeration.get('cross_query_count_reuse'), dict):
        reuse = _count_reuse_generation(enumeration['cross_query_count_reuse'], expected)
        candidate['applicability_closure'] = reuse
        candidate['complete'] = _combine([candidate.get('complete'), reuse['complete']])
        candidate['truncated'] = (True if candidate.get('truncated') is True or reuse['truncated'] is True
            else False if candidate.get('truncated') is False and reuse['truncated'] is False else None)
        for reason in reuse['reasons']:
            entry = {**reason, 'stage': 'cross_query_count_reuse'}
            if entry not in candidate.setdefault('reasons', []):
                candidate['reasons'].append(entry)
    admission_scope = enumeration.get('complete_plan_admission')
    if isinstance(admission_scope, dict):
        # Prepared plans deliberately retain their original generation record.
        # Preserve it while carrying the later role-admission scope into the
        # priced problem and every solver certificate.
        candidate['complete_plan_admission'] = copy.deepcopy(admission_scope)
        if admission_scope.get('excluded_candidates'):
            candidate.setdefault('complete_before_complete_plan_admission', candidate.get('complete'))
            candidate['complete'] = False
            reason = dict(reason='generated_candidates_without_complete_plan_role',
                          candidate_count=admission_scope['excluded_candidates'])
            if reason not in candidate.setdefault('reasons', []):
                candidate['reasons'].append(reason)
    if _any_truncated(candidate):
        if candidate.get('complete') is not False:
            candidate['declared_complete'] = candidate.get('complete')
            candidate.setdefault('reasons', []).append({'reason': 'upstream_search_truncated'})
        candidate.update(complete=False, truncated=True)
    admission = enumeration.get('budget_admission')
    if admission is not None:
        candidate['budget_admission'] = copy.deepcopy({k: v for k, v in admission.items() if k != 'decisions'})
        if admission.get('excluded_candidates'):
            # Metadata estimates cannot certify completeness over all truly
            # budget-feasible views. Preserve the separate upstream search flag.
            candidate['complete_before_budget_admission'] = candidate.get('complete')
            candidate['complete'] = False
            candidate.setdefault('reasons', []).append({
                'reason': 'budget_admission_uses_estimates_and_defers_unknown_sizes',
                'budget_bytes': admission['budget_bytes']})
    queries = prepared.get('queries', {})
    plan_expected = [q['id'] for q in enumeration.get('input', {}).get('queries', [])
                     if q.get('role') != 'computation_source']
    plans = _generation(list(queries.items()), {key: prepared[key] for key in
        ('queries', 'limits', 'missing_baselines', 'plan_generation') if key in prepared},
        'plan_composition_over_supplied_candidates', plan_expected)
    pricing = copy.deepcopy(cost_coverage) if cost_coverage is not None else {
        'complete': None, 'scope': 'all_supplied_baselines_and_complete_plans',
        'reasons': ['pricing_coverage_not_declared']}
    complete = _combine([candidate.get('complete'), plans['complete'], pricing.get('complete')])
    truncated = candidate.get('truncated') is True or plans['truncated'] is True
    summary = {'complete': complete, 'truncated': truncated if truncated else
               False if candidate.get('truncated') is False and plans['truncated'] is False else None,
               'completeness': 'truncated' if truncated else 'partial' if complete is False else
                   'declared_complete_within_supported_scopes' if complete is True else 'not_declared',
               'scope': 'supplied_costed_complete_query_plans',
               'global_rewrite_coverage_proven': False}
    return {'candidate_generation': candidate, 'plan_generation': plans,
            'cost_coverage': pricing, 'coverage_summary': summary}


def require_priced_input(problem):
    """Reject an explicitly incomplete price pass without rejecting finite searches."""
    coverage = problem.get('cost_coverage')
    if coverage is not None and (not isinstance(coverage, dict) or coverage.get('complete') is not True):
        raise ValueError('Incomplete cost coverage: all supplied baselines and plans must be priced')


def require_model_identity(profile, statistics, expected_version):
    """A newly calculated cost cannot be mixed with a stale model's baseline."""
    identity = model_metadata(profile)
    if identity.get('cost_model_version') != expected_version:
        raise ValueError('Cost-model version differs; reprice all baselines and alternatives together')
    if identity.get('statistics_fingerprint') != fingerprint(statistics):
        raise ValueError('Statistics fingerprint differs from the baseline cost profile')


def require_logical_batch_model(statistics):
    """Legacy batch profiles do not supply every physical request feature yet."""
    if statistics.get('selection_statistics', {}).get('cost_model_version') == 'physical-work-v1':
        raise ValueError('This batch entry point requires logical costs; physical-work-v1 needs '
                         'complete physical request pricing through estimate_plan')

def candidate_universe_ids(value, mapping):
    if isinstance(value, list):
        identifiers = value
        source_format = 'candidate_id_list'
    elif isinstance(value, dict) and isinstance(value.get('candidates'), list):
        identifiers = [row['id'] for row in value['candidates']]
        source_format = 'enumeration_candidates'
    else:
        raise ValueError('Candidate universe must be a JSON ID list or an object with candidates:[{id:...}]')
    if any(not isinstance(identifier, str) or not identifier for identifier in identifiers):
        raise ValueError('Candidate universe IDs must be nonempty strings')
    if len(set(identifiers)) != len(identifiers):
        raise ValueError('Candidate universe IDs must be unique')
    return {identifier: identifier + '-native' if mapping == 'native-suffix' else identifier
            for identifier in identifiers}, source_format


def candidate_coverage(problem, universe, *, mapping='exact', evaluation=None):
    """Audit the actual mathematical model, not a measured-input allowlist.

    A candidate needs a costed complete-plan role or a transitive build role.
    Merely retaining its ID and space estimate does not assess its query benefit.
    """
    mapped, source_format = candidate_universe_ids(universe, mapping)
    rows = problem.get('candidates', []) if problem is not None else []
    candidates = {row['id']: row for row in rows}
    if len(candidates) != len(rows):
        raise ValueError('Mathematical model has duplicate candidate IDs')
    expected, present = set(mapped.values()), set(candidates)
    roles, evidence, incomplete_plans = {}, {}, []
    def known(value, *, nonnegative=True):
        try:
            return value is not None and not isinstance(value, bool) and (not nonnegative or Fraction(str(value)) >= 0) and Fraction(str(value)).denominator > 0
        except (ValueError, ZeroDivisionError, TypeError):
            return False
    def closure(roots):
        reached, todo = set(), list(roots)
        while todo:
            cid = todo.pop()
            if cid not in candidates:
                raise ValueError('Complete plan references an unknown candidate: ' + cid)
            if cid not in reached:
                reached.add(cid)
                todo.extend(candidates[cid].get('requires', []))
        return reached
    def add_role(cid, role, query, plan):
        roles.setdefault(cid, set()).add(role)
        evidence.setdefault(cid, []).append({'query_id': query, 'plan_id': plan, 'role': role})
    plan_count, costed_count = 0, 0
    if problem is not None and problem.get('mode', 'plans') == 'independent':
        for cid, row in candidates.items():
            if 'gain' in row and known(row['gain'], nonnegative=False):
                add_role(cid, 'explicit_independent_gain', None, None)
    elif problem is not None:
        for query in problem.get('queries', []):
            for plan in query.get('plans', []):
                plan_count += 1
                reasons = []
                if not known(query.get('baseline_cost')) or not known(query.get('frequency', 1)):
                    reasons.append('unknown_query_baseline_or_frequency')
                if not known(plan.get('cost')):
                    reasons.append('unknown_complete_plan_cost')
                if plan.get('cost_scope', 'whole_query') not in ('whole_query', 'whole_query_pipeline'):
                    reasons.append('cost_is_not_for_a_complete_query')
                if reasons:
                    incomplete_plans.append({'query_id': query.get('id'), 'plan_id': plan.get('id'), 'reasons': reasons})
                    continue
                required = set(plan.get('requires', []))
                explicit = plan.get('explicit_views')
                roots = required if explicit is None else set(explicit)
                if not roots <= required:
                    incomplete_plans.append({'query_id': query.get('id'), 'plan_id': plan.get('id'),
                                             'reasons': ['explicit_views_not_in_required_candidates']})
                    continue
                try:
                    dependencies = closure(roots) - roots
                    all_required = closure(required)
                except ValueError as error:
                    incomplete_plans.append({'query_id': query.get('id'), 'plan_id': plan.get('id'),
                                             'reasons': [str(error)]})
                    continue
                for cid in all_required:
                    if cid in roots:
                        role = 'explicit_read' if explicit is not None else 'complete_plan_requirement'
                    elif cid in dependencies or cid not in required:
                        role = 'legitimate_build_prerequisite'
                    else:
                        role = 'complete_plan_requirement'
                    add_role(cid, role, query.get('id'), plan.get('id'))
                costed_count += 1
            # On-demand pricing assesses these plans as undeployable at the
            # demand budget (the solver re-checks this), so they need no price.
            for plan in query.get('unpriced_plans', []):
                plan_count += 1
                try:
                    reached = closure(set(plan.get('requires', [])))
                except ValueError as error:
                    incomplete_plans.append({'query_id': query.get('id'), 'plan_id': plan.get('id'),
                                             'reasons': [str(error)]})
                    continue
                for cid in reached:
                    add_role(cid, 'unpriced_undeployable_at_demand_budget', query.get('id'), plan.get('id'))
    missing = sorted(expected - present)
    no_plan = sorted(cid for cid in expected & present if cid not in roles)
    no_storage = sorted(cid for cid in expected & present if not known(candidates[cid].get('size_bytes')))
    prerequisites = sorted(cid for cid in expected & present
                           if roles.get(cid) == {'legitimate_build_prerequisite'})
    status = ('mathematical_problem_unavailable' if problem is None else
              'candidate_universe_incomplete' if missing else
              'candidate_universe_unassessed' if no_plan or no_storage else
              'candidate_universe_unpriced_plans' if incomplete_plans else
              'candidate_universe_unpriced_plans' if 'cost_coverage' in problem and
                  (not isinstance(problem['cost_coverage'], dict) or problem['cost_coverage'].get('complete') is not True) else
              'passed_candidate_coverage_only')
    return {'status': status, 'source_format': source_format, 'mapping': mapping,
        'mapping_contract': 'Every ID maps exactly to itself' if mapping == 'exact' else
                            'Explicit convention only: every declared x maps to x-native; no rows/backend or semantic equivalence is inferred',
        'declared_to_model_ids': mapped, 'declared_candidate_count': len(expected),
        'model_candidate_count': len(present), 'missing_model_candidate_ids': missing,
        'extra_model_candidate_ids': sorted(present - expected),
        'unresolved_no_costed_plan_candidate_ids': no_plan,
        'unknown_storage_candidate_ids': no_storage,
        'legitimate_build_prerequisite_ids': prerequisites,
        'candidate_roles': [{'candidate_id': cid, 'roles': sorted(roles.get(cid, [])),
                             'costed_plan_evidence': evidence.get(cid, [])}
                            for cid in sorted(expected & present)],
        'supplied_plan_count': plan_count, 'costed_complete_plan_count': costed_count,
        'unpriced_or_incomplete_plans': incomplete_plans,
        'upstream_evaluation_status': evaluation.get('status') if evaluation else None,
        'declared_candidate_ids_covered': problem is not None and not missing,
        'all_declared_candidates_have_costed_roles': problem is not None and not missing and not no_plan and not no_storage,
        'full_candidate_plan_optimization_established': False,
        'full_candidate_plan_upper_bound': None,
        'scope': 'At least one costed mathematical role per declared candidate is only an admission check; completeness of candidate uses, legal query plans, costs, and execution semantics remains unproved. All optimization bounds remain relative to supplied plans.',
        'upstream_plan_universe': problem.get('plan_universe') if problem is not None else None,
        'upstream_plan_generation': problem.get('plan_generation') if problem is not None else None,
        'upstream_candidate_generation': problem.get('candidate_generation') if problem is not None else None,
        'upstream_cost_coverage': problem.get('cost_coverage') if problem is not None else None}
