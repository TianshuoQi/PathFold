#!/usr/bin/env python3
"""Evaluate explicit candidate costs and select indexes with a verifiable bound.

This offline command writes decisions; it does not build indexes or execute DDL.

--candidate-universe accepts a JSON list of IDs, or an enumeration object with
candidates: [{id: ...}]. IDs match exactly by default. The explicitly requested
--candidate-universe-mapping native-suffix maps every declared ID x to x-native;
it never strips suffixes or treats a rows backend as the same physical object.
Coverage of candidate IDs is not proof of coverage of every legal query plan.
"""
import argparse
from fractions import Fraction
import hashlib
import json
from pathlib import Path
import sys

if not __package__:
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

if __package__:
    from .evaluate_index_candidates import evaluate_cost_profile
    from .index_selection import evaluate, optimize
else:
    from evaluate_index_candidates import evaluate_cost_profile
    from index_selection import evaluate, optimize


def read_json(path):
    with Path(path).open(encoding='utf-8') as stream:
        # Preserve decimal text until the evaluator/selector converts it to an
        # exact rational; binary floats would silently change the input model.
        return json.load(stream, parse_float=str)


def write_json(path, value):
    with Path(path).open('w', encoding='utf-8') as stream:
        json.dump(value, stream, ensure_ascii=False, indent=2, sort_keys=True, allow_nan=False)
        stream.write('\n')


def display(value):
    if value is None:
        return '—'
    value = Fraction(value)
    if value.denominator == 1:
        return f'{value.numerator:,}'
    try:
        return f'{float(value):,.6g} ({value})'
    except OverflowError:
        return str(value)


from selection.coverage import candidate_universe_ids, candidate_coverage


def render_report(problem, result, evaluation=None):
    lines = ['# Index evaluation and selection', '',
             'These results hold for the given candidates, complete query replacement plans, estimated costs and constraints; the mathematical bounds do not prove actual speedups, and no index was built.', '']
    coverage = result.get('candidate_coverage')
    if coverage:
        lines += [f"Candidate universe check: `{coverage['status']}`; {coverage['declared_candidate_count']} declared, {coverage['model_candidate_count']} in the mathematical model.",
                  f"Only valid build prerequisites: {len(coverage['legitimate_build_prerequisite_ids'])}; per-item evidence in candidate-coverage.json.",
                  'All candidate IDs are present and take part in costed plans, which does not mean every valid use of every candidate was evaluated; no OPT or upper bound over all plans of the whole pool is claimed on this basis.', '']
    universe = result.get('plan_universe', problem.get('plan_universe', {}))
    lines += [f"Plan set: `{universe.get('scope', 'supplied_costed_complete_query_plans')}`.",
              f"Generation coverage: `{universe.get('completeness', 'not_declared')}`; report truncated: `{universe.get('truncated')}`.",
              f"Complete plans supplied: {universe.get('listed_plan_count', 0)}; plans with explicit evidence of reading several views: {universe.get('multi_view_plan_count', 0)}.",
              'The optimum, upper bound and 1/Q below are relative to the supplied, costed complete plan set only; omitted valid multi-view combinations could raise the optimum of the larger problem.',
              'Fully scanning the supported scope does not cover every valid rewrite; optimality over all rewrites is not proven, and no upper bound on the benefit of all rewrites is given.',
              'Several physical prerequisites do not count as several view reads; a usage conflict within one query does not become a global conflict that forbids co-deployment.', '']
    if universe.get('supported_scopes'):
        lines += ['Supported scope: `' + ', '.join(universe['supported_scopes']) + '`.', '']
    if universe.get('unsupported_scopes'):
        lines += ['Unsupported scope: `' + ', '.join(universe['unsupported_scopes']) + '`.', '']
    if evaluation:
        lines += [f"Per-query cost unit: `{evaluation.get('cost_unit')}`; objective: `{evaluation.get('objective_policy')}`.",
                  f"Benefit unit: `{evaluation.get('objective_unit', evaluation.get('cost_unit'))}`; query frequency unit: `{evaluation.get('frequency_unit', 'queries/horizon')}`.",
                  f"History workload executions: {evaluation.get('observed_executions')}; target executions per unit time/period: {evaluation.get('projected_executions')}.",
                  f"Cost evidence: `{json.dumps(evaluation.get('evidence_counts', {}), ensure_ascii=False)}`.", '']
        if evaluation.get('objective_policy') == 'query_only':
            lines += [f"Observation window: {evaluation.get('history_window_seconds')} s; frequency per second = history workload count / observation window.",
                      '`horizon_seconds=1` only normalizes to per-second units; it is not a service period.',
                      'This objective explicitly excludes construction cost, maintenance cost and the service period; a zero deduction in the model does not mean these actual costs are zero.',
                      f"Excluded: `{', '.join(evaluation.get('excluded_cost_components', []))}`.", '']
    certificate = result['certificate']
    if certificate.get('positive_query_count') is not None:
        coverage = certificate.get('bundle_coverage', {})
        lines += [f"Benefiting query items Q: {certificate['positive_query_count']}; counted by input query item, with parameter variants counted separately, not by BI template.",
                  f"First-round complete plan combination coverage: {coverage.get('evaluated_first_round', 0)} / {coverage.get('required_plan_closures', 0)}."]
        if certificate.get('structural_ratio') is not None:
            lines += [f"Structural guarantee: `{certificate['structural_ratio']}` (model with zero construction/maintenance deduction); for Q=0 the absence of a feasible positive-benefit plan proves that the optimal benefit is zero.",
                      'Q can grow with the input, so 1/Q is not a constant guarantee independent of the input size.', '']
        else:
            lines += ['First-round coverage is incomplete, so no 1/Q structural guarantee is claimed; the bounds of this search are still reported below.', '']
    lines += [f"Mode: `{result['mode']}`; algorithm: `{result['algorithm']}`.", '',
              '| Metric | Value |', '|---|---:|',
              f"| Candidates / selected | {len(problem['candidates'])} / {len(result['selected'])} |",
              f"| Space / budget (model bytes) | {display(result['size_bytes'])} / {display(result['budget_bytes'])} |",
              f"| Net benefit lower bound | {display(result['objective'])} |",
              f"| Upper bound on the optimal benefit within the supplied plan set | {display(result['upper_bound'])} |",
              f"| Instance guarantee LB/UB | {display(result['guarantee']['certified_ratio'])} |",
              f"| Upper bound on the absolute optimality gap | {display(result['absolute_gap'])} |",
              f"| Proven optimal for the supplied plan set | {'yes' if result.get('optimal_for_supplied_plans', result['optimal']) else 'no'} |",
              '| Proven optimal over all valid rewrites | not established |', '',
              'All exact values are stored as rational strings in selection.json; decimals are for display only.', '',
              '## Certificate', '', '```json',
              json.dumps(result['certificate'], ensure_ascii=False, indent=2), '```', '',
              '## Selected indexes', '', '| Physical candidate | Estimated space (bytes) | Prerequisite candidates |', '|---|---:|---|']
    candidates = {row['id']: row for row in problem['candidates']}
    for identifier in result['build_order']:
        row = candidates[identifier]
        lines.append(f"| `{identifier}` | {display(row['size_bytes'])} | {', '.join(row.get('requires', [])) or '—'} |")
    if not result['selected']:
        lines.append('| Empty set | 0 | — |')
    frequency_unit = evaluation.get('frequency_unit', 'queries/horizon') if evaluation else 'model frequency'
    lines += ['', '## Plan of each query', '',
              f'| Query | Selected plan | Frequency ({frequency_unit}) | Baseline cost per run | Cost per run after selection | Weighted saving |',
              '|---|---|---:|---:|---:|---:|']
    for row in result['query_plans']:
        lines.append(f"| `{row['query']}` | `{row['plan'] or 'baseline'}` | {display(row['frequency'])} | "
                     f"{display(row['baseline_cost'])} | {display(row['cost'])} | {display(row['weighted_saving'])} |")
    lines += ['', '## Scope', '', result['guarantee']['scope'], '',
              'Replacement plans are chosen per complete query, and several use sites do not add up benefit. A conflict forbids selecting both; '
              'a physical conflict cannot be inferred merely because two plans replace the same query.', '',
              'Dependencies are computed over the physical candidate closure, counting space and cost once each. A search stopped by the node limit keeps a valid upper bound '
              'and is not marked optimal while the optimality gap is open.', '']
    return '\n'.join(lines)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    group = parser.add_mutually_exclusive_group(required=True)
    group.add_argument('--problem', type=Path, help='explicit normalized mathematical problem')
    group.add_argument('--enumeration', type=Path, help='enumeration result.json')
    parser.add_argument('--cost-profile', type=Path)
    parser.add_argument('--candidate-universe', type=Path,
                        help='Required candidate ID list or enumeration/result.json; missing or unassessed IDs block optimization')
    parser.add_argument('--candidate-universe-mapping', choices=['exact', 'native-suffix'], default='exact',
                        help='exact by default; native-suffix explicitly maps every declared x to x-native, never to rows')
    parser.add_argument('--budget-bytes', type=int)
    parser.add_argument('--mode', choices=['plans', 'independent'])
    parser.add_argument('--algorithm', choices=['auto', 'wiki', 'fast', 'branch_and_bound'], default='auto')
    parser.add_argument('--epsilon', default='0.1')
    parser.add_argument('--max-nodes', type=int, default=10000)
    parser.add_argument('--max-dp-work', type=int, default=2000000)
    parser.add_argument('--max-heuristic-evaluations', type=int, default=10000)
    parser.add_argument('--output', type=Path, required=True)
    args = parser.parse_args(argv)
    if args.budget_bytes is not None and args.budget_bytes < 0:
        parser.error('--budget-bytes must be nonnegative')
    for option in ('max_nodes', 'max_dp_work', 'max_heuristic_evaluations'):
        if getattr(args, option) < 0:
            parser.error('--' + option.replace('_', '-') + ' must be nonnegative')
    try:
        epsilon = Fraction(args.epsilon)
        if not 0 < epsilon < 1:
            raise ValueError
    except (ValueError, ZeroDivisionError):
        parser.error('--epsilon must be a finite rational number strictly between zero and one')
    if args.enumeration and not args.cost_profile:
        parser.error('--enumeration requires --cost-profile; use evaluate_index_candidates.py --write-template first')
    if args.problem and args.cost_profile:
        parser.error('--problem does not consume --cost-profile')
    if args.candidate_universe_mapping != 'exact' and not args.candidate_universe:
        parser.error('--candidate-universe-mapping requires --candidate-universe')
    try:
        args.output.mkdir(parents=True, exist_ok=True)
        universe = read_json(args.candidate_universe) if args.candidate_universe else None
        if args.candidate_universe:
            candidate_universe_ids(universe, args.candidate_universe_mapping)
        def audit(problem):
            coverage = candidate_coverage(problem, universe, mapping=args.candidate_universe_mapping, evaluation=evaluation)
            coverage['source_file'] = str(args.candidate_universe.resolve())
            coverage['source_sha256'] = hashlib.sha256(args.candidate_universe.read_bytes()).hexdigest()
            write_json(args.output / 'candidate-coverage.json', coverage)
            return coverage
        evaluation = None
        if args.problem:
            problem = read_json(args.problem)
        else:
            enumeration, profile = read_json(args.enumeration), read_json(args.cost_profile)
            if args.budget_bytes is not None:
                profile['budget_bytes'] = args.budget_bytes
            if args.mode:
                profile['mode'] = args.mode
            evaluation = evaluate_cost_profile(enumeration, profile)
            write_json(args.output / 'evaluation.json', evaluation)
            if evaluation['status'] != 'ready':
                coverage = audit(evaluation.get('problem') or evaluation.get('selector_problem')) if universe is not None else None
                status = {'status': evaluation['status'], 'selected': None,
                          'reason': 'No selection made: costs or model assumptions are incomplete or refuted.',
                          'details': 'evaluation.json'}
                if coverage is not None:
                    status['candidate_coverage'] = coverage
                write_json(args.output / 'selection.json', status)
                (args.output / 'report.md').write_text(
                    '# Selection not run\n\n' + status['reason'] + '\n\nStatus: `' + status['status'] +
                    '`. Missing items or counterexamples are in evaluation.json.\n', encoding='utf-8')
                print(json.dumps(status, ensure_ascii=False))
                return 2
            problem = evaluation.get('problem') or evaluation['selector_problem']
        if args.budget_bytes is not None:
            problem['budget_bytes'] = args.budget_bytes
        if args.mode:
            problem['mode'] = args.mode
        write_json(args.output / 'problem.json', problem)
        coverage = audit(problem) if universe is not None else None
        if coverage is not None and coverage['status'] != 'passed_candidate_coverage_only':
            status = {'status': coverage['status'], 'selected': None,
                      'reason': 'No optimization: declared candidate universe is missing candidates, complete-plan roles, or storage costs.',
                      'details': 'candidate-coverage.json', 'candidate_coverage': coverage}
            write_json(args.output / 'selection.json', status)
            (args.output / 'report.md').write_text('# Selection not run\n\n' + status['reason'] +
                '\n\nStatus: `' + status['status'] + '`. Per-item gaps, unevaluated candidates and valid prerequisites are in candidate-coverage.json.\n', encoding='utf-8')
            print(json.dumps({'status': status['status'], 'selected': None, 'details': status['details']}, ensure_ascii=False))
            return 2
        result = optimize(problem, algorithm=args.algorithm, epsilon=args.epsilon,
                          max_nodes=args.max_nodes, max_dp_work=args.max_dp_work,
                          max_heuristic_evaluations=args.max_heuristic_evaluations)
        if 'execution_policy' in problem:
            result['execution_policy'] = problem['execution_policy']
        check = evaluate(problem, result['selected'])
        if not check['feasible'] or check['objective'] != result['objective']:
            raise RuntimeError('Selection failed independent feasibility/objective reevaluation')
        result['problem_sha256'] = hashlib.sha256(json.dumps(
            problem, sort_keys=True, separators=(',', ':')).encode()).hexdigest()
        if coverage is not None:
            result['candidate_coverage'] = coverage
            result['full_candidate_plan_optimization_established'] = False
            result['full_candidate_plan_upper_bound'] = None
        if evaluation:
            result['evaluation_context'] = {key: evaluation.get(key) for key in
                                           ('context', 'cost_unit', 'objective_unit', 'frequency_unit',
                                            'history_window_seconds', 'horizon_seconds', 'horizon_role',
                                            'objective_policy', 'excluded_cost_components', 'evidence_counts',
                                            'plan_universe', 'plan_generation')}
        write_json(args.output / 'selection.json', result)
        (args.output / 'report.md').write_text(render_report(problem, result, evaluation), encoding='utf-8')
        print(json.dumps({key: result[key] for key in
                          ('algorithm', 'mode', 'objective', 'upper_bound', 'optimal')}, ensure_ascii=False))
        print(args.output / 'report.md')
        return 0
    except (ValueError, KeyError, TypeError, OSError) as error:
        print(str(error), file=sys.stderr)
        return 1


if __name__ == '__main__':
    raise SystemExit(main())
