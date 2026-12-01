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
import json
import math
from pathlib import Path
import time

from .optimizer import _Problem, _result, require_rewrite_model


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


def _solve_exact(problem, *, output=None, workers=1, time_limit=3600, hint=(),
                 storage_tiebreak_time_limit=10):
    from ortools.sat.python import cp_model
    import ortools
    started = time.monotonic()
    data = _Problem(problem)
    model = cp_model.CpModel()
    x = [model.new_bool_var(cid) for cid in data.ids]
    sizes, storage_scale = integer_coefficients([*data.sizes, data.budget])
    space = sum(s * v for s, v in zip(sizes[:-1], x))
    model.add(space <= sizes[-1])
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
        for qid, frequency, baseline, plans in data.queries:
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

    folder = Path(output) if output else None
    if folder:
        folder.mkdir(parents=True, exist_ok=True)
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
    contradiction.clear_objective()
    if large_objective:
        require_lexicographic_improvement(contradiction, digits, [engine.value(v) for v in digits])
    else:
        contradiction.add(objective >= optimum + 1)
    checker = solver()
    check_status = checker.solve(contradiction)
    stats['strict_improvement_status'] = checker.status_name(check_status)
    stats['strict_improvement_response'] = checker.response_stats()
    if check_status != cp_model.INFEASIBLE:
        raise RuntimeError('Strictly-better infeasibility was not established')
    if folder:
        contradiction.export_to_file(str(folder / 'strict-improvement.pbtxt'))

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
