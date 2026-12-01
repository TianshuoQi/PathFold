"""Project a generated catalogue onto the roles in supplied complete plans.

This is a generation capability check, before independent pricing. It neither
estimates benefit nor discards dominated plans. The original catalogue, Usage
indices, queries and prepared jobs remain the authoritative upstream evidence.
"""
import copy
from collections import Counter, defaultdict, deque
import hashlib
import json

from .coverage import summarize_coverage


VERSION = 'supplied_complete_plan_role_admission_v1'
STATUS = 'passed_cost_independent_complete_plan_admission'
SCOPE = 'dependency closure of every supplied complete prepared plan; not all legal rewrites'


def _fingerprint(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(',', ':'),
                                    allow_nan=False).encode()).hexdigest()


def _ids(values, label, *, unique=True):
    if (not isinstance(values, list) or
            any(not isinstance(value, str) or not value for value in values) or
            (unique and len(values) != len(set(values)))):
        raise ValueError(label + ' must be a list of ' + ('unique ' if unique else '') + 'nonempty IDs')
    return values


def _rows(values, label):
    if not isinstance(values, list) or any(not isinstance(row, dict) for row in values):
        raise ValueError(label + ' must be a list of objects')
    _ids([row.get('id') for row in values], label)
    return {row['id']: row for row in values}


def _closures(candidates):
    """Validate every dependency, including definitions without a plan role."""
    dependents, degrees = defaultdict(list), {}
    for cid, candidate in candidates.items():
        requires = _ids(candidate.get('requires', []), cid + '.requires')
        if set(requires) - candidates.keys():
            raise ValueError('Unknown candidate dependency: ' + cid)
        degrees[cid] = len(requires)
        for required in requires:
            dependents[required].append(cid)
    ready = deque(sorted(cid for cid, degree in degrees.items() if not degree))
    closures = {}
    while ready:
        cid = ready.popleft()
        closure = {cid}
        for required in candidates[cid].get('requires', []):
            closure.update(closures[required])
        closures[cid] = closure
        for dependent in dependents[cid]:
            degrees[dependent] -= 1
            if not degrees[dependent]:
                ready.append(dependent)
    if len(closures) != len(candidates):
        raise ValueError('Candidate dependency cycle')
    return closures


def _workload_rows(native):
    queries = _rows(native.get('input', {}).get('queries'), 'Input queries')
    ordinary = [row for row in queries.values() if row.get('role') != 'computation_source']
    _ids([row.get('shared_query_id', row['id']) for row in ordinary], 'Shared workload queries')
    return queries, {row.get('shared_query_id', row['id']): row for row in ordinary}


def _owner(use, queries):
    owner = use.get('query_id')
    if not owner:
        source = use.get('query_part_ref', use.get('source', ''))
        if isinstance(source, str):
            owner = source if source in queries else source.rsplit('/', 2)[0]
    return owner if owner in queries else None


def _project_workload(rows, candidates, retained):
    """Workload annotations can name a candidate by ID or definition key."""
    by_definition = defaultdict(set)
    for cid, candidate in candidates.items():
        if candidate.get('definition_key'):
            by_definition[candidate['definition_key']].add(cid)
    result = []
    for row in rows:
        cid = row.get('candidate_id')
        owners = ({cid} if cid is not None else by_definition.get(row.get('definition_key'), set()))
        if not owners or owners - candidates.keys():
            raise ValueError('Candidate workload annotation lacks a known definition')
        if cid is not None and row.get('definition_key') not in (None, candidates[cid].get('definition_key')):
            raise ValueError('Candidate workload ID and definition key disagree')
        if owners & retained:
            result.append(copy.deepcopy(row))
    return result


def admit_complete_plan_candidates(native, prepared, storage_document):
    """Return selection enumeration, unchanged-price projection, and audit.

    Eligibility uses only complete prepared-plan roles and candidate dependency
    edges. Storage values are copied without arithmetic, comparisons or benefit
    calculations. All prepared plans, including later dominated or nonbeneficial
    ones, are retained. Independent pricing and strict candidate coverage remain
    necessary after this check.

    The returned enumeration is only a pricing/selection input. Its unchanged
    Usage array can refer to excluded catalogue definitions, and prepared Usage
    indices continue to identify the original array. Do not regenerate plans
    from this projection.
    """
    if not all(isinstance(value, dict) for value in (native, prepared, storage_document)):
        raise ValueError('Complete-plan admission requires three JSON objects')
    if 'complete_plan_admission' in native:
        raise ValueError('Complete-plan admission requires the original native catalogue')
    candidates = _rows(native.get('candidates'), 'Native candidates')
    closures = _closures(candidates)
    queries, workload = _workload_rows(native)
    query_generation = prepared.get('queries')
    if not isinstance(query_generation, dict) or set(query_generation) != set(workload):
        raise ValueError('Prepared generation must retain every original workload query')
    storage = storage_document.get('storage', storage_document)
    if not isinstance(storage, dict) or set(storage) != set(candidates):
        raise ValueError('Storage must cover the exact original native catalogue')
    conflicts = native.get('conflicts', [])
    if not isinstance(conflicts, list):
        raise ValueError('Candidate conflicts must be a list')
    for pair in conflicts:
        if (not isinstance(pair, list) or len(pair) != 2 or
                any(cid not in candidates for cid in pair)):
            raise ValueError('Each conflict must name two known candidates')
    uses = native.get('uses', [])
    if not isinstance(uses, list):
        raise ValueError('Native uses must be a list')
    use_ids, use_owners = [], []
    for use in uses:
        if not isinstance(use, dict):
            raise ValueError('Native use must be an object')
        # A Usage may read one physical view more than once. This set serves
        # membership only; the original array and its read multiplicity stay intact.
        ids = set(_ids(use.get('candidate_ids'), 'Native use candidate_ids', unique=False))
        if ids - candidates.keys():
            raise ValueError('Native use references an unknown candidate')
        use_ids.append(ids)
        use_owners.append(_owner(use, queries))
    jobs = _rows(prepared.get('jobs'), 'Prepared jobs')
    original_jobs = _rows(prepared.get('online_producer_jobs', []), 'Original producer jobs')
    if set(jobs) & set(original_jobs):
        raise ValueError('Prepared and original producer job IDs must be disjoint')
    baseline_jobs = {'baseline:' + qid for qid in workload}
    if (set(jobs) | set(original_jobs)) & baseline_jobs:
        raise ValueError('Prepared jobs must not overwrite baseline jobs')
    read_jobs = set(jobs)
    available_jobs = read_jobs | set(original_jobs) | baseline_jobs
    job_records = prepared.get('job_records', {})
    if not isinstance(job_records, dict):
        raise ValueError('Prepared job records must be an object')
    plans = prepared.get('pending_plans')
    if not isinstance(plans, list):
        raise ValueError('Prepared pending_plans must be a list')
    roles = defaultdict(lambda: defaultdict(list))
    plan_ids, counts, required_plan_sets = set(), Counter(), {}
    for index, plan in enumerate(plans):
        if not isinstance(plan, dict):
            raise ValueError('Prepared plan must be an object')
        qid, pid = plan.get('query_id'), plan.get('id')
        if qid not in workload or not isinstance(pid, str) or not pid or (qid, pid) in plan_ids:
            raise ValueError('Each complete plan needs a unique ID and original workload owner')
        plan_ids.add((qid, pid))
        if (plan.get('semantic_check') != 'passed' or
                plan.get('cost_scope') not in ('whole_query', 'whole_query_pipeline')):
            raise ValueError('A supplied plan must be a checked complete-query plan')
        required = set(_ids(plan.get('requires'), 'Plan requires'))
        if not required:
            raise ValueError('Alternative complete plans require candidates; unconditional plans belong in the baseline')
        explicit = set(_ids(plan.get('explicit_views', list(plan['requires'])), 'Plan explicit_views'))
        if not explicit <= required or required - candidates.keys():
            raise ValueError('Plan explicit_views/requires do not identify known required candidates')
        closed = set().union(*(closures[cid] for cid in required))
        explicit_closed = set().union(*(closures[cid] for cid in explicit))
        components = plan.get('evidence', {}).get('components')
        if not isinstance(components, list) or not components:
            raise ValueError('Complete plan lacks its actual component jobs')
        for component in components:
            if not isinstance(component, dict) or component.get('job_id') not in available_jobs:
                raise ValueError('Complete plan references a missing component job')
            record = job_records.get(component['job_id'], {})
            component_requires = set(_ids(record.get('requires', []), 'Component requires'))
            if not component_requires <= closed:
                raise ValueError('Complete plan omitted a component candidate requirement')
        if qid in prepared.get('baseline_components', {}):
            # Reuse the same original-SET ordering/recipe checks as independent
            # pricing. This helper reads no prices and executes no query.
            from .estimate import retained_online_plan_components
            retained_online_plan_components(prepared, qid, plan)
        elif (len(components) != 1 or components[0].get('owner', qid) != qid or
              (components[0]['job_id'] not in read_jobs and components[0]['job_id'] != 'baseline:' + qid)):
            raise ValueError('A complete read plan must have its own whole-query component')
        indices = plan.get('evidence', {}).get('use_indices', [])
        if (not isinstance(indices, list) or
                any(type(i) is not int or i < 0 or i >= len(uses) for i in indices)):
            raise ValueError('Plan Usage evidence refers outside the original native array')
        if any(not use_ids[i] <= closed for i in indices):
            raise ValueError('Complete plan omitted an original Usage candidate requirement')
        counts[qid] += 1
        required_plan_sets.setdefault(frozenset(required), index)
        for cid in sorted(closed):
            role = ('explicit_read' if cid in explicit and 'explicit_views' in plan else
                    'complete_plan_requirement' if cid in explicit else
                    'legitimate_build_prerequisite' if cid in explicit_closed or cid not in required else
                    'complete_plan_requirement')
            roles[cid][role].append(index)
    retained = set(roles)
    excluded = {}
    for cid in sorted(set(candidates) - retained):
        intersection = closures[cid] & retained
        activating = [index for required, index in required_plan_sets.items()
                      if intersection and required <= closures[cid]]
        if activating:
            # An unread definition can still be a useful density seed when its
            # dependencies jointly activate a plan. Removing that root could
            # change the baseline heuristic despite preserving the finite OPT.
            # Do not invent a read role or silently narrow that policy's search.
            raise ValueError('Unsupported combination seed: candidate ' + cid +
                ' has no complete-plan role but its dependency closure activates supplied plan index ' +
                str(activating[0]))
        indices = [i for i, ids in enumerate(use_ids) if cid in ids]
        owners = sorted({use_owners[i] for i in indices if use_owners[i] is not None})
        consumers = sorted(qid for qid, query in workload.items()
            if set(query.get('computation_source_query_ids', [])) & set(owners))
        excluded[cid] = dict(reason='no_supplied_complete_plan_role',
            global_zero_benefit_claimed=False,
            dependency_closure=sorted(closures[cid]),
            eligible_dependency_intersection=sorted(intersection),
            activatable_prepared_plan_count=0,
            enumerated_candidate_id=candidates[cid].get('enumerated_candidate_id'),
            native_use_indices=indices, native_use_owners=owners,
            computation_source_only=bool(owners) and all(queries[qid].get('role') == 'computation_source'
                                                       for qid in owners),
            online_consumer_query_ids=consumers,
            generation_evidence={qid: copy.deepcopy(query_generation[qid])
                for qid in sorted((set(owners) | set(consumers)) & query_generation.keys())})
    report = dict(version=VERSION, status=STATUS, scope=SCOPE,
        input_candidates=len(candidates), retained_candidates=len(retained),
        excluded_candidates=len(excluded), retained_ids=sorted(retained), excluded=excluded,
        prepared_plan_count=len(plans), workload_query_count=len(workload),
        upstream_planning_only=prepared.get('planning_only'),
        plans_with_upstream_cost_field=sum('cost' in plan for plan in plans),
        queries_without_alternative_plans=sorted(set(workload) - counts.keys()),
        native_use_count=len(uses), uses_prices_for_eligibility=False,
        runtime_feedback_used=False, global_zero_benefit_claimed=False,
        independent_pricing_required=True, strict_candidate_coverage_required=True,
        input_sha256=dict(native=_fingerprint(native), prepared=_fingerprint(prepared),
                          storage_document=_fingerprint(storage_document)),
        fingerprint_encoding='canonical JSON objects; not on-disk file byte hashes',
        evidence=dict(prepared_plan_indices={cid: dict(sorted(roles[cid].items())) for cid in sorted(retained)},
            dependency_edges={cid: list(candidates[cid].get('requires', [])) for cid in sorted(candidates)},
            plan_reference='original prepared.pending_plans[index]; original component jobs and native use indices',
            all_original_queries_preserved=True, all_original_uses_and_indices_preserved=True,
            all_prepared_plans_and_jobs_preserved=True, storage_values_projected_without_repricing=True,
            qualification_does_not_claim_cost_coverage=True,
            upstream_price_markers_preserved_not_reclassified=True,
            excluded_closures_activate_no_supplied_plan=True,
            ranked_policy_projection='excluded candidates have zero direct-query frequency and zero singleton '
                'saving for all nonnegative supplied-plan prices; positive-score ordering is unchanged'),
        objective_scope='Finite supplied-plan objective only. With zero candidate penalties, '
            'nonnegative additive resources and dependency-closed eligibility, removing candidates '
            'without plan roles preserves every available supplied plan and the feasible optimum. '
            'This is not a global rewrite optimality or zero-benefit claim.')
    scope = {key: copy.deepcopy(report[key]) for key in ('version', 'status', 'scope',
        'input_candidates', 'retained_candidates', 'excluded_candidates', 'uses_prices_for_eligibility',
        'global_zero_benefit_claimed', 'independent_pricing_required', 'strict_candidate_coverage_required')}
    scope.update(report_sha256=_fingerprint(report),
        uses_scope='unchanged original catalogue Usage array, including nonselectable candidates',
        input_role='pricing_and_selection_only; never reuse this projection for plan generation')
    result = copy.deepcopy(native)
    result['candidates'] = [row for row in result['candidates'] if row['id'] in retained]
    if 'conflicts' in result:
        result['conflicts'] = [pair for pair in result['conflicts'] if set(pair) <= retained]
    if 'candidate_workload' in result:
        result['candidate_workload'] = _project_workload(native['candidate_workload'], candidates, retained)
    result['complete_plan_admission'] = copy.deepcopy(scope)
    generation = (copy.deepcopy(native['candidate_generation'])
        if isinstance(native.get('candidate_generation'), dict)
        else summarize_coverage(native)['candidate_generation'])
    generation['complete_plan_admission'] = copy.deepcopy(scope)
    if excluded:
        generation['complete_before_complete_plan_admission'] = generation.get('complete')
        generation['complete'] = False
        generation.setdefault('reasons', []).append(dict(reason='generated_candidates_without_complete_plan_role',
                                                        candidate_count=len(excluded)))
    result['candidate_generation'] = generation
    projected = {cid: copy.deepcopy(value) for cid, value in storage.items() if cid in retained}
    if 'storage' in storage_document:
        selection_storage = copy.deepcopy(storage_document)
        selection_storage['storage'] = projected
        selection_storage['complete_plan_admission'] = copy.deepcopy(scope)
    else:
        selection_storage = projected
    return result, selection_storage, report
