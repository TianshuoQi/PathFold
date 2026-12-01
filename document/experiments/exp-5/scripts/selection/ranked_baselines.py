"""Static frequency and unweighted singleton-density selection baselines.

Both policies choose from the same complete-query plan model as the main
solvers. Scores order candidates once; adding candidates never recomputes the
ranking or substitutes an additive objective for the supplied plan objective.
"""
import copy
from fractions import Fraction
import time

from .optimizer import _Problem, _bits, evaluate, require_rewrite_model


POLICIES = {
    'frequency': 'frequency_first_fit',
    'density': 'unweighted_singleton_gain_density_first_fit',
}


def _frequency_owners(problem, model):
    """Count each directly served query once before plan-dominance pruning."""
    owners = {identifier: set() for identifier in model.ids}
    frequencies = {qid: frequency for qid, frequency, _, _ in model.queries}
    explicit_count = fallback_count = 0
    for query in problem.get('queries', []):
        # Ownership is structural: an on-demand model keeps plans that cannot
        # fit unpriced, and they still count as served reads, as if priced.
        for plan in [*query.get('plans', []), *query.get('unpriced_plans', [])]:
            if 'explicit_views' in plan:
                direct = model.mask(plan['explicit_views'])
                explicit_count += 1
            else:
                direct = model.mask(plan.get('requires', []))
                fallback_count += 1
            required = model.closure(model.mask(plan.get('requires', [])))
            if direct & ~required:
                raise ValueError('Plan explicit_views must belong to its dependency-closed requires')
            for index in _bits(direct):
                owners[model.ids[index]].add(query['id'])
    scores = {identifier: sum((frequencies[qid] for qid in queries), Fraction())
              for identifier, queries in owners.items()}
    return owners, scores, dict(plans_with_explicit_views=explicit_count,
                               plans_using_requires_fallback=fallback_count)


def _singleton_saving(model, closure):
    saving = Fraction()
    for _, _, baseline, plans in model.queries:
        best = baseline
        for cost, _, required in plans:
            if cost >= best:
                break
            if required & closure == required:
                best = cost
                break
        saving += baseline - best
    return saving


def _reference_incumbents(problem, model):
    """Selected masks of the frequency and density rankings, for optimize().

    The same scores, order, skip rules and first-fit loop as _select_ranked,
    without its per-candidate ranking records and final plan evaluation, which
    optimize() discards. Query owners are computed once for both policies, and
    the singleton savings of all candidates in one pass over the plans.
    """
    frequencies = {qid: frequency for qid, frequency, _, _ in model.queries}
    frequency_scores = {identifier: Fraction() for identifier in model.ids}
    requirements, views = {}, {}
    for query in problem.get('queries', []):
        reads = 0
        for plan in [*query.get('plans', []), *query.get('unpriced_plans', [])]:
            # The raw-owner validation of _frequency_owners; each distinct
            # requirement or view list is converted (and closed) once.
            key = tuple(plan.get('requires', []))
            if key not in requirements:
                mask = model.mask(key)
                requirements[key] = (mask, model.closure(mask))
            direct, required = requirements[key]
            if 'explicit_views' in plan:
                read = tuple(plan['explicit_views'])
                if read not in views:
                    views[read] = model.mask(read)
                direct = views[read]
            if direct & ~required:
                raise ValueError('Plan explicit_views must belong to its dependency-closed requires')
            reads |= direct
        for index in _bits(reads):
            frequency_scores[model.ids[index]] += frequencies[query['id']]
    # Candidate i gains, per query, baseline - cost of the first plan (cost
    # below baseline, model order) whose requirements lie in closure_i; such a
    # plan is enabled for the AND of dependents[j] over its required j.
    savings = [Fraction()] * model.n
    for _, _, baseline, plans in model.queries:
        assigned = 0
        for cost, _, required in plans:
            if cost >= baseline:
                break
            enabled = model.all
            for j in _bits(required):
                enabled &= model.dependents[j]
            new = enabled & ~assigned
            if new:
                gain = baseline - cost
                for i in _bits(new):
                    savings[i] += gain
                assigned |= new
                if assigned == model.all:
                    break
    density_scores = {identifier: savings[index] / model.size(model.closures[index])
                      for index, identifier in enumerate(model.ids)}
    result = []
    for method, scores in (('frequency', frequency_scores), ('density', density_scores)):
        started = time.monotonic()
        selected = 0
        for identifier in sorted(model.ids, key=lambda identifier: (-scores[identifier], identifier)):
            index = model.positions[identifier]
            if selected & (1 << index) or scores[identifier] <= 0:
                continue
            proposed = selected | model.closures[index]
            if not model.violations(proposed):
                selected = proposed
        result.append((method, selected, time.monotonic() - started))
    return result


def select_ranked(problem, *, method):
    """Select in a fixed score/ID order, skipping candidates that cannot fit.

Frequency is the sum of input query frequencies over distinct query owners of
direct reads. Density is the gross complete-query saving when each input query
executes once and only this candidate's dependency closure is deployed, divided
by that closure's full storage. Final evaluation keeps the original frequencies
and build/maintenance penalties, including a negative result when appropriate.
    """
    started = time.monotonic()
    require_rewrite_model(problem)
    if method not in POLICIES:
        raise ValueError('Ranked selection method must be frequency or density')
    model = _Problem(problem)
    result = _select_ranked(problem, model, method)
    # A public call reports its own validation/model-construction time too.
    result['selection_wall_seconds'] = time.monotonic() - started
    return result


def _select_ranked(problem, validated_model, method):
    """Rank with this call's validated model and its matching raw input.

    Callers validate the mode and method before entering. The raw plans remain
    necessary for frequency owners, including plans removed by dominance
    pruning. No model or selection state is retained beyond the caller.
    """
    started = time.monotonic()
    model = validated_model
    owners, frequency_scores, owner_evidence = _frequency_owners(problem, model)
    scores, records = {}, {}
    for index, identifier in enumerate(model.ids):
        closure = model.closures[index]
        closure_size = model.size(closure)
        gain = _singleton_saving(model, closure) if method == 'density' else None
        score = frequency_scores[identifier] if method == 'frequency' else gain / closure_size
        scores[identifier] = score
        records[identifier] = dict(id=identifier, score=str(score),
            serving_query_ids=sorted(owners[identifier]),
            query_frequency=str(frequency_scores[identifier]),
            dependency_closure=[model.ids[i] for i in _bits(closure)],
            closure_size_bytes=str(closure_size),
            closure_resources=model.resource_usage(closure),
            unweighted_singleton_gross_saving=str(gain) if gain is not None else None)

    order = sorted(model.ids, key=lambda identifier: (-scores[identifier], identifier))
    selected, ranking = 0, []
    for rank, identifier in enumerate(order, 1):
        index = model.positions[identifier]
        closure = model.closures[index]
        proposed = selected | closure
        added = proposed & ~selected
        record = dict(records[identifier], rank=rank, accepted=False,
                      selected_bytes_before=str(model.size(selected)),
                      incremental_size_bytes=str(model.size(added)),
                      proposed_size_bytes=str(model.size(proposed)),
                      proposed_resource_usage=model.resource_usage(proposed))
        if selected & (1 << index):
            record.update(reason='already_selected_as_dependency', violations=[])
        elif scores[identifier] <= 0:
            record.update(reason='nonpositive_score', violations=[])
        else:
            violations = model.violations(proposed)
            if violations:
                reason = ('conflicting_candidates' if 'conflicting candidates selected' in violations
                          else 'storage_budget_exceeded' if 'storage budget exceeded' in violations
                          else 'resource_limit_exceeded' if any(
                              error.startswith('resource limit exceeded: ') for error in violations)
                          else 'invalid_dependency_closure')
                record.update(reason=reason, violations=violations)
            else:
                selected = proposed
                record.update(accepted=True, reason='accepted', violations=[],
                              added_candidates=[model.ids[i] for i in _bits(added)])
        ranking.append(record)

    # Evaluate the deployed set with the exact same complete-plan objective as
    # greedy and exact. Frequency ordering does not promise nonnegative net gain.
    result = evaluate(model, [model.ids[i] for i in _bits(selected)])
    if not result['feasible']:
        raise AssertionError('Ranked baseline returned an infeasible deployment')
    result.update(mode='plans', selection_model='query_rewrite_cost',
        algorithm=POLICIES[method], selection_status='completed',
        optimal=False, optimal_for_supplied_plans=False,
        global_rewrite_optimality='not_established', global_rewrite_upper_bound=None,
        upper_bound=None, absolute_gap=None, relative_gap_to_upper_bound=None,
        bound_scope=model.plan_universe['scope'],
        guarantee=dict(certified_ratio=None, positive_ratio_certified=False,
                       uniform_constant_for_general_inputs=False,
                       scope='Static ranking baseline; no optimum or approximation ratio is claimed'),
        certificate=dict(proof='none', plan_universe_scope=model.plan_universe['scope'],
            score_formula=('sum of frequencies of distinct input queries with a direct index read'
                           if method == 'frequency' else
                           'sum of complete-query savings with each query frequency set to one, '
                           'for the singleton dependency closure, divided by closure bytes'),
            ranking_policy='static_descending_score_then_candidate_id',
            infeasible_policy='skip_and_continue_without_reordering',
            nonpositive_score_policy='skip',
            density_penalty_policy='gross_query_saving_only; final objective retains original penalties',
            frequency_owners='raw input plans before dominance pruning; explicit_views else requires',
            frequency_owner_evidence=owner_evidence),
        ranking=ranking,
        statistics=dict(scanned_candidates=len(order),
                        accepted_roots=sum(row['accepted'] for row in ranking),
                        selected_candidates=selected.bit_count(),
                        skipped_candidates=sum(not row['accepted'] for row in ranking)),
        selection_wall_seconds=time.monotonic() - started)
    if 'execution_policy' in problem:
        result['execution_policy'] = copy.deepcopy(problem['execution_policy'])
    return result


def select_frequency(problem):
    return select_ranked(problem, method='frequency')


def select_frequency_coverage(problem):
    """Cover the most frequent queries first, one rewrite combination each.

Queries are taken in descending frequency (then ID). Each takes, among its
supplied rewrite combinations (complete plans), one that fits the remaining
budget without conflicts and adds the fewest bytes to the selection (then plan
ID); a query whose combinations no longer fit is skipped and never revisited.
No cost is read, so the policy maximizes covered executions greedily and is
blind to savings. The deployed set is then evaluated with the same complete-
plan objective as every other method.
    """
    started = time.monotonic()
    require_rewrite_model(problem)
    model = _Problem(problem)
    frequencies = {qid: frequency for qid, frequency, _, _ in model.queries}
    order = sorted(problem.get('queries', []), key=lambda q: (-frequencies[q['id']], q['id']))
    selected, covered, ranking = 0, Fraction(), []
    for rank, query in enumerate(order, 1):
        qid, frequency = query['id'], frequencies[query['id']]
        plans = [*query.get('plans', []), *query.get('unpriced_plans', [])]
        record = dict(query_id=qid, rank=rank, frequency=str(frequency), combinations=len(plans),
                      accepted=False, selected_bytes_before=str(model.size(selected)))
        if not frequency:
            ranking.append(dict(record, reason='zero_frequency'))
            continue
        best = None
        for plan in plans:
            proposed = selected | model.closure(model.mask(plan.get('requires', [])))
            if model.violations(proposed):
                continue
            key = (model.size(proposed & ~selected), plan['id'])
            if best is None or key < best[0]:
                best = (key, proposed, plan['id'])
        if best is None:
            ranking.append(dict(record, reason='no_fitting_combination' if plans else 'no_combination'))
            continue
        added = best[1] & ~selected
        selected = best[1]
        covered += frequency
        ranking.append(dict(record, accepted=True, reason='accepted', combination=best[2],
                            incremental_size_bytes=str(best[0][0]),
                            added_candidates=[model.ids[i] for i in _bits(added)]))
    result = evaluate(model, [model.ids[i] for i in _bits(selected)])
    if not result['feasible']:
        raise AssertionError('Coverage baseline returned an infeasible deployment')
    result.update(mode='plans', selection_model='query_rewrite_cost',
        algorithm='frequency_coverage_first_fit', selection_status='completed',
        optimal=False, optimal_for_supplied_plans=False,
        global_rewrite_optimality='not_established', global_rewrite_upper_bound=None,
        upper_bound=None, absolute_gap=None, relative_gap_to_upper_bound=None,
        bound_scope=model.plan_universe['scope'],
        guarantee=dict(certified_ratio=None, positive_ratio_certified=False,
                       uniform_constant_for_general_inputs=False,
                       scope='Static coverage baseline; no optimum or approximation ratio is claimed'),
        certificate=dict(proof='none', plan_universe_scope=model.plan_universe['scope'],
            score_formula='query frequency; one fitting rewrite combination per query, fewest added bytes',
            ranking_policy='static_descending_query_frequency_then_query_id',
            combination_policy='fewest_added_bytes_then_plan_id; costs are not read',
            infeasible_policy='skip_query_and_continue_without_reordering'),
        ranking=ranking,
        statistics=dict(scanned_queries=len(order),
                        covered_queries=sum(row['accepted'] for row in ranking),
                        covered_frequency=str(covered),
                        selected_candidates=selected.bit_count()),
        selection_wall_seconds=time.monotonic() - started)
    if 'execution_policy' in problem:
        result['execution_policy'] = copy.deepcopy(problem['execution_policy'])
    return result


def select_single_gain_density(problem):
    return select_ranked(problem, method='density')
