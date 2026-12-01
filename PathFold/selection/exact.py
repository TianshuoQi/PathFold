#!/usr/bin/env python3
"""Exact integer oracle for the supplied physical-view selection problem.

Unlike the production approximation this uses CP-SAT, with zero gap tolerances.
Rational input coefficients are scaled exactly, never rounded. OPTIMAL is
required, and a separate feasibility solve must prove that a strictly better
integer objective is impossible. This proves the finite cost model, not unseen
query runtimes or unenumerated rewrites. Install ortools in a separate environment.
"""
import argparse
import copy
from fractions import Fraction
import hashlib
import json
import math
from pathlib import Path
import time

from .optimizer import _Problem, _result, require_rewrite_model


PLAN_CHOICE_REDUCTION_VERSION = 'exact_plan_choice_reduction_v1'


def _reduce_plan_choices(data):
    """Reduce only internal y choices, preserving the objective for every x.

    All requirements in _Problem are already dependency-closed. Their storage,
    nonnegative resources and conflicts are monotone under adding candidates,
    so an infeasible closure cannot occur in any feasible deployment. For the
    other reduction, an equal-cost subset choice can replace a superset choice
    without changing x, candidate penalties or that query's objective. The
    original _Problem remains responsible for reporting stable chosen plan IDs.
    """
    def identifiers(mask):
        return [cid for i, cid in enumerate(data.ids) if mask & (1 << i)]

    normalized = dict(mode=data.mode, ids=data.ids, budget=str(data.budget),
        sizes=list(map(str, data.sizes)), gains=list(map(str, data.gains)),
        maintenance=list(map(str, data.maintenance)), build=list(map(str, data.build)),
        prerequisites=data.prerequisites, conflicts=data.conflicts,
        resource_limits=data.resource_limits, resources=data.resources,
        queries=[dict(id=qid, frequency=str(frequency), baseline=str(baseline),
                      plans=[(str(cost), pid, str(required)) for cost, pid, required in plans])
                 for qid, frequency, baseline, plans in data.queries])
    fingerprint = hashlib.sha256(json.dumps(normalized, sort_keys=True,
        separators=(',', ':')).encode()).hexdigest()
    reduced, removed, query_counts = [], [], []
    counts = dict(input_positive_plan_choices=0, retained_positive_plan_choices=0,
                  removed_infeasible=0, removed_equal_cost_subset=0)
    if data.mode == 'plans':
        for qid, frequency, baseline, plans in data.queries:
            positive = [plan for plan in plans if frequency and plan[0] < baseline]
            feasible = []
            for cost, pid, required in positive:
                if data.closure(required) != required:
                    raise AssertionError('Exact plan requirements must include their full dependency closure')
                errors = data.violations(required)
                if errors:
                    removed.append(dict(query=qid, plan=pid, cost=str(cost),
                        required=identifiers(required), reason='infeasible_dependency_closure',
                        violations=errors))
                    counts['removed_infeasible'] += 1
                else:
                    feasible.append((cost, pid, required))
            # Smaller closures first ensure every replacement is retained, not
            # itself another deleted plan. Compare exact costs, never floats.
            by_cost, retained = {}, set()
            for cost, pid, required in sorted(feasible,
                    key=lambda plan: (plan[0], plan[2].bit_count(), plan[1])):
                choices = by_cost.setdefault(cost, [])
                replacement = next((plan for plan in choices
                                    if plan[2] & required == plan[2]), None)
                if replacement is None:
                    choices.append((cost, pid, required))
                    retained.add(pid)
                else:
                    removed.append(dict(query=qid, plan=pid, cost=str(cost),
                        required=identifiers(required), reason='equal_cost_subset',
                        replacement_plan=replacement[1],
                        replacement_required=identifiers(replacement[2])))
                    counts['removed_equal_cost_subset'] += 1
            kept = [plan for plan in feasible if plan[1] in retained]
            reduced.append((qid, frequency, baseline, kept))
            counts['input_positive_plan_choices'] += len(positive)
            counts['retained_positive_plan_choices'] += len(kept)
            query_counts.append(dict(query=qid, input_positive_plan_choices=len(positive),
                                     retained_positive_plan_choices=len(kept)))
    report = dict(version=PLAN_CHOICE_REDUCTION_VERSION, mode=data.mode,
        applied=data.mode == 'plans',
        input_choice_scope='Positive-gain plans after _Problem closure and stable-ID-safe pruning',
        normalized_problem_sha256=fingerprint, candidate_variables=len(data.ids),
        candidate_variables_and_constraints_unchanged=True,
        original_problem_and_result_plan_ids_preserved=True,
        exact_rational_cost_comparisons=True, counts=counts, queries=query_counts,
        removed=removed, proof_scope=(
            'For every feasible candidate assignment, the maximum supplied plan gain is unchanged. '
            'Infeasible closed requirements cannot be enabled. Every other removed choice has a '
            'retained equal-cost subset replacement in the same query, with candidates and penalties '
            'unchanged. The independent strict-improvement solve certifies this equivalent internal '
            'model; final objective and stable plan IDs are reevaluated with the original _Problem.'))
    return reduced, report


def integer_coefficients(values, *, check_range=True):
    values = [Fraction(v) for v in values]
    denominator = math.lcm(*(v.denominator for v in values)) if values else 1
    integers = [int(v * denominator) for v in values]
    divisor = math.gcd(*integers) if integers else 1
    divisor = divisor or 1
    integers = [v // divisor for v in integers]
    if check_range and sum(abs(v) for v in integers) >= 2 ** 62:
        raise ValueError('Exact coefficient scaling exceeds safe CP-SAT integer range')
    return integers, Fraction(denominator, divisor)


def digit_objective(model, coefficients, variables, base=1000000):
    """Exactly encode a large integer sum with bounded radix digits/carries.

    Negative terms c*x become abs(c)*(1-x), with a constant offset. Maximizing
    the nonnegative shifted sum lexicographically is exactly equivalent.
    """
    limit = sum(abs(c) for c in coefficients)
    offset = sum(-c for c in coefficients if c < 0)
    terms = [v if c >= 0 else 1-v for c, v in zip(coefficients, variables)]
    digits, carry, power = [], 0, 1
    while power <= limit or not digits:
        digit = model.new_int_var(0, base-1, 'objective_digit_' + str(len(digits)))
        next_carry = model.new_int_var(0, len(variables), 'objective_carry_' + str(len(digits)))
        model.add(sum((abs(c)//power % base)*v for c, v in zip(coefficients, terms))
                  + carry == digit + base*next_carry)
        digits.append(digit)
        carry, power = next_carry, power*base
    model.add(carry == 0)
    return digits, offset, base


def require_lexicographic_improvement(model, digits, values):
    choices = []
    for i, digit in enumerate(digits):
        better = model.new_bool_var('strict_improvement_digit_' + str(i))
        model.add(digit >= values[i]+1).only_enforce_if(better)
        for j in range(i+1, len(digits)):
            model.add(digits[j] == values[j]).only_enforce_if(better)
        choices.append(better)
    model.add(sum(choices) >= 1)


def require_integer_improvement(model, coefficients, objective, optimum):
    """Restrict an exact Boolean objective to values strictly above optimum.

    CP-SAT's objective domain constrains its encoded term sum before display
    offset/scaling. Our zero-offset maximization encodes S = -objective. A
    direct domain avoids duplicating the large objective as an LP constraint.
    Existing domains and other encodings retain the general linear fallback.
    """
    encoded = model.proto.objective
    if (encoded.offset != 0 or encoded.domain or
            (encoded.coeffs and encoded.scaling_factor != -1)):
        model.add(objective >= optimum + 1)
        return 'linear_constraint'
    # Every term variable is Boolean. This remains a safe lower bound on S
    # with negative penalties, zero coefficients and an empty objective.
    lower, upper = -sum(abs(value) for value in coefficients), -optimum - 1
    if upper < lower:
        # An empty domain means "unrestricted" to CP-SAT, so encode false.
        model.add(False)
        return 'constant_infeasible'
    encoded.domain.extend([lower, upper])
    return 'exact_integer_objective_domain'


def _solve_exact(problem, *, output=None, workers=1, time_limit=3600, hint=(),
                 storage_tiebreak_time_limit=10):
    from ortools.sat.python import cp_model
    import ortools
    started = time.monotonic()
    data = _Problem(problem)
    exact_queries, reduction = _reduce_plan_choices(data)
    reduction_text = json.dumps(reduction, indent=2) + '\n'
    reduction_evidence = dict(version=reduction['version'],
        normalized_problem_sha256=reduction['normalized_problem_sha256'],
        report_sha256=hashlib.sha256(reduction_text.encode()).hexdigest(),
        counts=reduction['counts'], proof_scope=reduction['proof_scope'])
    folder = Path(output) if output else None
    if folder:
        folder.mkdir(parents=True, exist_ok=True)
        (folder / 'plan-reduction.json').write_text(reduction_text)
        reduction_evidence['report_file'] = 'plan-reduction.json'
    else:
        reduction_evidence['report'] = reduction
    model = cp_model.CpModel()
    x = [model.new_bool_var(cid) for cid in data.ids]
    sizes, storage_scale = integer_coefficients([*data.sizes, data.budget])
    space = sum(s * v for s, v in zip(sizes[:-1], x))
    model.add(space <= sizes[-1])
    for name, capacity in data.resource_limits.items():
        coefficients, _ = integer_coefficients([*data.resources[name], capacity])
        model.add(sum(value * variable for value, variable in zip(coefficients[:-1], x))
                  <= coefficients[-1])
    for a, mask in enumerate(data.conflicts):
        for b in range(a, data.n):
            if mask & (1 << b):
                model.add(x[a] + x[b] <= 1)
    for a, mask in enumerate(data.prerequisites):
        for b in range(data.n):
            if mask & (1 << b):
                model.add(x[a] <= x[b])
    variables, gains = [], []
    if data.mode == 'independent':
        variables, gains = list(x), list(data.gains)
    else:
        for qid, frequency, baseline, plans in exact_queries:
            choices = []
            for cost, pid, required in plans:
                if cost >= baseline or frequency == 0:
                    continue
                y = model.new_bool_var(qid + ':' + pid)
                choices.append(y)
                for i in range(data.n):
                    if required & (1 << i):
                        model.add(y <= x[i])
                variables.append(y)
                gains.append(frequency * (baseline - cost))
            if choices:
                model.add(sum(choices) <= 1)
        for i, penalty in enumerate(data.costs):
            if penalty:
                variables.append(x[i])
                gains.append(-penalty)
    coefficients, objective_scale = integer_coefficients(gains, check_range=False)
    large_objective = sum(abs(c) for c in coefficients) >= 2**62
    if large_objective:
        digits, offset, radix = digit_objective(model, coefficients, variables)
        objective = None
    else:
        objective = sum(c * v for c, v in zip(coefficients, variables))
        model.maximize(objective)
    hint = set(hint)
    for cid, variable in zip(data.ids, x):
        model.add_hint(variable, int(cid in hint))

    def solver():
        engine = cp_model.CpSolver()
        engine.parameters.num_search_workers = workers
        engine.parameters.max_time_in_seconds = time_limit
        engine.parameters.relative_gap_limit = 0
        engine.parameters.absolute_gap_limit = 0
        engine.parameters.random_seed = 0
        return engine

    if folder:
        model.export_to_file(str(folder / 'model.pbtxt'))
    unoptimized = model.clone()
    phases = []
    if large_objective:
        for digit in reversed(digits):
            model.maximize(digit)
            engine = solver()
            status = engine.solve(model)
            phases.append({'status': engine.status_name(status), 'response': engine.response_stats()})
            if status != cp_model.OPTIMAL:
                break
            model.add(digit == engine.value(digit))
    else:
        engine = solver()
        status = engine.solve(model)
    stats = {'status': engine.status_name(status), 'response': engine.response_stats(),
             'ortools_version': ortools.__version__, 'workers': workers,
             'time_limit_per_phase_seconds': time_limit,
             'plan_choice_reduction': reduction_evidence,
             'objective_scale': str(objective_scale), 'storage_scale': str(storage_scale),
             'coefficient_rounding': False, 'relative_gap_limit': 0, 'absolute_gap_limit': 0}
    if large_objective:
        stats.update(integer_objective_encoding='exact_radix_lexicographic', radix=radix,
                     digit_count=len(digits), lexicographic_phases=phases, objective_offset=offset)
    if status != cp_model.OPTIMAL:
        if folder:
            (folder / 'incomplete.json').write_text(json.dumps(stats, indent=2) + '\n')
        raise RuntimeError('Exact optimum not established: ' + engine.status_name(status))
    optimum = sum(c * engine.value(v) for c, v in zip(coefficients, variables))
    optimum_value = Fraction(optimum, 1) / objective_scale

    # Independent infeasibility check uses the exact integer incumbent, not
    # double-valued ObjectiveValue/BestObjectiveBound for certificate arithmetic.
    contradiction = unoptimized.clone()
    # Keep the original direct objective so CP-SAT retains its optimization
    # relaxation and bound propagation. The added strict-improvement constraint
    # alone determines feasibility; an objective cannot remove feasible points.
    # Clearing it can turn a short independent proof into a long SAT search.
    # The radix model has no original objective, and remains unchanged here.
    if large_objective:
        require_lexicographic_improvement(contradiction, digits, [engine.value(v) for v in digits])
        stats['strict_improvement_encoding'] = 'exact_radix_lexicographic'
    else:
        stats['strict_improvement_encoding'] = require_integer_improvement(
            contradiction, coefficients, objective, optimum)
    if folder:
        contradiction.export_to_file(str(folder / 'strict-improvement.pbtxt'))
    checker = solver()
    check_status = checker.solve(contradiction)
    stats['strict_improvement_status'] = checker.status_name(check_status)
    stats['strict_improvement_response'] = checker.response_stats()
    if check_status != cp_model.INFEASIBLE:
        if folder:
            (folder / 'incomplete.json').write_text(json.dumps(stats, indent=2) + '\n')
        raise RuntimeError('Strictly-better infeasibility was not established')

    # The primary optimum is already proved. Bound the optional secondary
    # search, seed it with the proved optimum (the greedy hint can be infeasible
    # under objective == optimum), and retain any smaller feasible optimum.
    if not large_objective:
        model.add(objective == optimum)
    model.minimize(space)
    model.clear_hints()
    for index in range(len(model.proto.variables)):
        variable = model.get_int_var_from_proto_index(index)
        model.add_hint(variable, engine.value(variable))
    tie = solver()
    tie.parameters.max_time_in_seconds = min(time_limit, max(0, storage_tiebreak_time_limit))
    tie_status = tie.solve(model)
    stats['storage_tiebreak_status'] = tie.status_name(tie_status)
    stats['storage_tiebreak_time_limit_seconds'] = tie.parameters.max_time_in_seconds
    stats['minimum_storage_among_optima_proven'] = tie_status == cp_model.OPTIMAL
    if (tie_status in (cp_model.OPTIMAL, cp_model.FEASIBLE) and
            sum(s * tie.value(v) for s, v in zip(sizes[:-1], x)) <=
            sum(s * engine.value(v) for s, v in zip(sizes[:-1], x))):
        engine = tie
    selected = [cid for cid, variable in zip(data.ids, x) if engine.value(variable)]
    mask = data.mask(selected)
    if data.violations(mask) or data.objective(mask) != optimum_value:
        raise AssertionError('Independent rational evaluation disagrees with integer optimum')
    stats['wall_seconds'] = time.monotonic() - started
    result = _result(data, mask, optimum_value, 'exact_integer_cp_sat', {
        'integer_objective': optimum, 'objective_scale': str(objective_scale),
        'proof': 'OPTIMAL at zero gap plus INFEASIBLE for integer objective >= optimum + 1',
        'strict_improvement_status': 'INFEASIBLE',
        'plan_choice_reduction': reduction_evidence,
        'integer_objective_encoding': 'exact_radix_lexicographic' if large_objective else 'direct_int64',
        'scope': 'The complete supplied finite candidate/plan/cost model only'}, stats)
    if 'execution_policy' in problem:
        result['execution_policy'] = copy.deepcopy(problem['execution_policy'])
    if folder:
        (folder / 'selection.json').write_text(json.dumps(result, indent=2) + '\n')
    return result


def solve_exact(problem, **kwargs):
    require_rewrite_model(problem)
    return _solve_exact(problem, **kwargs)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--problem', type=Path, required=True)
    parser.add_argument('--output', type=Path, required=True)
    parser.add_argument('--workers', type=int, default=1)
    parser.add_argument('--time-limit', type=float, default=3600)
    args = parser.parse_args(argv)
    result = solve_exact(json.loads(args.problem.read_text(), parse_float=str),
                         output=args.output, workers=args.workers, time_limit=args.time_limit)
    print(json.dumps({k: result[k] for k in ('objective', 'size_bytes', 'selected', 'optimal')}))


if __name__ == '__main__':
    main()
