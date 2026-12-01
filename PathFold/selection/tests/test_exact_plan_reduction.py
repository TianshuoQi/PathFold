"""Internal y reduction preserves every feasible deployment, including stable IDs."""
import copy
from fractions import Fraction
import hashlib
import json
from pathlib import Path
import random
import tempfile
import unittest
from unittest.mock import patch

from ortools.sat.python import cp_model

from selection.exact import _reduce_plan_choices, _solve_exact, solve_exact
from selection.optimizer import _Problem


def value(queries, data, mask):
    gross = sum((max([Fraction(0)] + [frequency * (baseline - cost)
        for cost, _, required in plans if required & mask == required])
        for _, frequency, baseline, plans in queries), Fraction())
    return gross - sum((cost for i, cost in enumerate(data.costs)
                        if mask & (1 << i)), Fraction())


def stable_id_fixture():
    return dict(mode='plans', budget_bytes=2,
        candidates=[dict(id='a', size_bytes=1, maintenance_cost='1/3'),
                    dict(id='b', size_bytes=1, build_cost='1/7')],
        queries=[dict(id='q', baseline_cost=10, plans=[
            dict(id='a-superset', requires=['a', 'b'], cost=1),
            dict(id='z-subset', requires=['a'], cost=1)]),
            dict(id='other', baseline_cost=100, plans=[
                dict(id='b', requires=['b'], cost=0)])])


class ExactPlanReduction(unittest.TestCase):
    def assert_every_deployment(self, problem):
        original = copy.deepcopy(problem)
        data = _Problem(problem)
        old_queries = copy.deepcopy(data.queries)
        queries, report = _reduce_plan_choices(data)
        for mask in range(1 << data.n):
            if not data.violations(mask):
                self.assertEqual(value(queries, data, mask), data.objective(mask), mask)
        self.assertEqual(problem, original)
        self.assertEqual(data.queries, old_queries)
        retained = {(qid, pid): (cost, required) for qid, _, _, plans in queries
                    for cost, pid, required in plans}
        for row in report['removed']:
            required = data.mask(row['required'])
            self.assertEqual(required, data.closure(required))
            if row['reason'] == 'infeasible_dependency_closure':
                self.assertEqual(row['violations'], data.violations(required))
                self.assertTrue(row['violations'])
            else:
                cost, replacement = retained[(row['query'], row['replacement_plan'])]
                self.assertEqual(cost, Fraction(row['cost']))
                self.assertEqual(replacement, data.mask(row['replacement_required']))
                self.assertEqual(replacement & required, replacement)
                self.assertFalse(data.violations(replacement))
        counts = report['counts']
        self.assertEqual(counts['input_positive_plan_choices'],
            counts['retained_positive_plan_choices'] + counts['removed_infeasible'] +
            counts['removed_equal_cost_subset'])
        return data, queries, report

    def test_transitive_closure_budget_resources_and_conflicts_are_all_checked(self):
        problem = dict(mode='plans', budget_bytes=5,
            resource_limits={'relations': 2, 'auxiliary': 0},
            candidates=[dict(id='a', size_bytes=1, resources={'relations': 1}),
                dict(id='b', size_bytes=2, resources={'relations': 1}),
                dict(id='c', size_bytes=3, resources={'relations': 1}, requires=['a']),
                dict(id='d', size_bytes=4, resources={'relations': 2}, requires=['c']),
                dict(id='e', size_bytes=1, requires=['b']),
                dict(id='f', size_bytes=1, resources={'auxiliary': 1}),
                dict(id='g', size_bytes=1)],
            conflicts=[['b', 'e'], ['g', 'g']],
            queries=[dict(id='q', baseline_cost=20, frequency='2/3', plans=[
                dict(id='dependent', requires=['d'], cost=1),
                dict(id='conflict', requires=['e'], cost=2),
                dict(id='resource', requires=['f'], cost=3),
                dict(id='self-conflict', requires=['g'], cost=4),
                dict(id='valid-closure', requires=['c'], cost=4),
                dict(id='a-superset', requires=['a', 'b'], cost=5),
                dict(id='z-subset', requires=['a'], cost=5)])])
        _, _, report = self.assert_every_deployment(problem)
        reasons = {row['plan']: row for row in report['removed']}
        self.assertEqual(reasons['dependent']['required'], ['a', 'c', 'd'])
        self.assertEqual(reasons['dependent']['violations'],
            ['storage budget exceeded', 'resource limit exceeded: relations'])
        self.assertEqual(reasons['conflict']['required'], ['b', 'e'])
        self.assertEqual(reasons['conflict']['violations'], ['conflicting candidates selected'])
        self.assertEqual(reasons['self-conflict']['violations'], ['conflicting candidates selected'])
        self.assertEqual(reasons['resource']['violations'], ['resource limit exceeded: auxiliary'])
        self.assertEqual(reasons['a-superset']['replacement_plan'], 'z-subset')
        self.assertEqual(report['counts'], dict(input_positive_plan_choices=7,
            retained_positive_plan_choices=2, removed_infeasible=4, removed_equal_cost_subset=1))

    def test_closed_subset_uses_transitive_dependencies_and_retained_replacement(self):
        problem = dict(mode='plans', budget_bytes=4,
            candidates=[dict(id='a', size_bytes=1), dict(id='b', size_bytes=1, requires=['a']),
                        dict(id='c', size_bytes=1, requires=['b']), dict(id='d', size_bytes=1)],
            queries=[dict(id='q', baseline_cost=10, plans=[
                dict(id='a-largest', requires=['c', 'd'], cost=1),
                dict(id='b-middle', requires=['c'], cost=1),
                dict(id='z-smallest', requires=['b'], cost=1)])])
        _, _, report = self.assert_every_deployment(problem)
        self.assertEqual([row['replacement_plan'] for row in report['removed']],
                         ['z-smallest', 'z-smallest'])
        self.assertEqual(report['removed'][0]['replacement_required'], ['a', 'b'])

    def test_different_exact_costs_are_not_collapsed_after_float_conversion(self):
        problem = stable_id_fixture()
        plans = problem['queries'][0]['plans']
        plans[0]['cost'], plans[1]['cost'] = '1/3', '1000000000000000001/3000000000000000000'
        self.assertEqual(float(Fraction(plans[0]['cost'])), float(Fraction(plans[1]['cost'])))
        _, _, report = self.assert_every_deployment(problem)
        self.assertEqual(report['counts']['removed_equal_cost_subset'], 0)

    def test_zero_frequency_baseline_and_queries_without_plans_are_preserved(self):
        problem = stable_id_fixture()
        problem['queries'].extend([
            dict(id='zero-frequency', frequency=0, baseline_cost=20, plans=[
                dict(id='available', requires=['a'], cost=0)]),
            dict(id='not-beneficial', baseline_cost=20, plans=[
                dict(id='equal', requires=['a'], cost=20),
                dict(id='worse', requires=['b'], cost=21)]),
            dict(id='no-plans', baseline_cost=20, plans=[])])
        data, queries, report = self.assert_every_deployment(problem)
        self.assertEqual([q[0] for q in queries], [q[0] for q in data.queries])
        self.assertTrue(all(not q[3] for q in queries[-3:]))
        self.assertEqual(report['counts']['input_positive_plan_choices'], 3)
        self.assertEqual(len(data.details(data.all)['query_plans']), 5)

    def test_small_generated_models_preserve_every_feasible_assignment(self):
        rng = random.Random(114029)
        for case in range(40):
            candidates = [dict(id=str(i), size_bytes=rng.randint(1, 4),
                resources={'relations': rng.randint(0, 2)},
                maintenance_cost=str(Fraction(rng.randint(0, 3), 7)),
                build_cost=str(Fraction(rng.randint(0, 3), 11)),
                requires=rng.sample([str(j) for j in range(i)], min(i, rng.randint(0, 2))))
                for i in range(6)]
            problem = dict(mode='plans', budget_bytes=rng.randint(0, 15),
                resource_limits={'relations': rng.randint(0, 7)}, candidates=candidates,
                conflicts=[rng.sample([str(i) for i in range(6)], 2) for _ in range(2)],
                queries=[dict(id=str(q), baseline_cost=10, frequency=str(Fraction(q, 3)),
                    plans=[dict(id=str(p), cost=str(Fraction(rng.randint(0, 5), 3)),
                        requires=rng.sample([str(i) for i in range(6)], rng.randint(1, 4)))
                        for p in range(15)]) for q in range(4)])
            with self.subTest(case=case):
                self.assert_every_deployment(problem)

    def test_final_result_reuses_original_stable_plan_id_and_penalties(self):
        problem = stable_id_fixture()
        with tempfile.TemporaryDirectory() as directory:
            result = solve_exact(problem, output=directory, workers=1, time_limit=10)
            folder = Path(directory)
            report_bytes = (folder / 'plan-reduction.json').read_bytes()
            report = json.loads(report_bytes)
            evidence = result['certificate']['plan_choice_reduction']
            self.assertEqual(evidence['report_sha256'], hashlib.sha256(report_bytes).hexdigest())
            self.assertEqual(evidence, result['statistics']['plan_choice_reduction'])
            self.assertEqual(report['counts']['removed_equal_cost_subset'], 1)
            model = cp_model.CpModel()
            model.proto.parse_text_format((folder / 'model.pbtxt').read_text())
            names = [variable.name for variable in model.proto.variables]
            self.assertNotIn('q:a-superset', names)
            self.assertIn('q:z-subset', names)
            self.assertEqual(names[:2], ['a', 'b'])
            proof = cp_model.CpModel()
            proof.proto.parse_text_format((folder / 'strict-improvement.pbtxt').read_text())
            checker = cp_model.CpSolver()
            checker.parameters.num_search_workers = 1
            checker.parameters.max_time_in_seconds = 10
            self.assertEqual(checker.solve(proof), cp_model.INFEASIBLE)
        self.assertEqual(result['selected'], ['a', 'b'])
        self.assertEqual(Fraction(result['objective']), Fraction(2279, 21))
        self.assertEqual(result['query_plans'][0]['plan'], 'a-superset')
        self.assertEqual(result['cost_breakdown']['maintenance_cost'], '1/3')
        self.assertEqual(result['cost_breakdown']['build_cost'], '1/7')
        self.assertEqual(result['certificate']['strict_improvement_status'], 'INFEASIBLE')

    def test_all_choices_infeasible_still_proves_zero_optimum(self):
        problem = stable_id_fixture()
        problem['budget_bytes'] = 0
        result = solve_exact(problem, workers=1, time_limit=10)
        self.assertEqual(result['selected'], [])
        self.assertEqual(result['objective'], '0')
        report = result['certificate']['plan_choice_reduction']['report']
        self.assertEqual(report['counts']['retained_positive_plan_choices'], 0)
        self.assertEqual(report['counts']['removed_infeasible'], 3)
        self.assertEqual(result['certificate']['strict_improvement_status'], 'INFEASIBLE')

    def test_independent_objective_is_not_subject_to_plan_reduction(self):
        problem = dict(mode='independent', budget_bytes=1,
            candidates=[dict(id='a', size_bytes=1, gain='1/7'),
                        dict(id='b', size_bytes=1, gain='-1/3')])
        with self.assertRaisesRegex(ValueError, 'query-rewrite cost model'):
            solve_exact(problem, workers=1, time_limit=10)
        result = _solve_exact(problem, workers=1, time_limit=10)
        self.assertEqual(result['selected'], ['a'])
        self.assertEqual(result['objective'], '1/7')
        report = result['certificate']['plan_choice_reduction']['report']
        self.assertEqual(report['mode'], 'independent')
        self.assertEqual(report['removed'], [])

    def test_incomplete_solver_retains_reduction_proof_and_never_returns_selection(self):
        class InterruptSolve(cp_model.CpSolver):
            def solve(self, model, *args, **kwargs):
                self.parameters.max_time_in_seconds = 0
                return super().solve(model, *args, **kwargs)

        with tempfile.TemporaryDirectory() as directory, patch.object(cp_model, 'CpSolver', InterruptSolve):
            folder = Path(directory)
            with self.assertRaisesRegex(RuntimeError, 'Exact optimum not established'):
                solve_exact(stable_id_fixture(), output=folder, time_limit=10)
            self.assertFalse((folder / 'selection.json').exists())
            evidence = json.loads((folder / 'incomplete.json').read_text())
            self.assertEqual(evidence['status'], 'UNKNOWN')
            reduction = (folder / 'plan-reduction.json').read_bytes()
            self.assertEqual(evidence['plan_choice_reduction']['report_sha256'],
                             hashlib.sha256(reduction).hexdigest())


if __name__ == '__main__':
    unittest.main()
