"""Every policy selects within the same integer resource feasible domain."""
import copy
from fractions import Fraction
import itertools
import random
import unittest

from selection.exact import solve_exact
from selection.optimizer import _Problem, _general, evaluate, optimize
from selection.ranked_baselines import select_frequency, select_single_gain_density


def fixture():
    return dict(mode='plans', budget_bytes=10, resource_limits={'relations': 2},
        candidates=[dict(id=cid, size_bytes=1, resources={'relations': slots})
                    for cid, slots in [('a', 2), ('b', 1), ('c', 1), ('z', 0)]],
        queries=[dict(id=cid, frequency=frequency, baseline_cost=cost,
                      plans=[dict(id=cid, requires=[cid], cost=0)])
                 for cid, frequency, cost in [('a', 4, 3), ('b', 1, 10), ('c', 1, 9), ('z', 1, 1)]])


class ResourceConstraints(unittest.TestCase):
    def test_resource_overflow_is_infeasible_even_with_spare_bytes(self):
        result = evaluate(fixture(), ['a', 'b'])
        self.assertFalse(result['feasible'])
        self.assertEqual(result['violations'], ['resource limit exceeded: relations'])
        self.assertEqual(result['size_bytes'], '2')
        self.assertEqual(result['resource_usage'], {'relations': 3})
        self.assertEqual(result['resource_limits'], {'relations': 2})

    def test_all_four_policies_obey_same_resource_limit(self):
        problem = fixture()
        before = copy.deepcopy(problem)
        frequency = select_frequency(problem)
        self.assertEqual(frequency['selected'], ['a', 'z'])
        self.assertEqual(frequency['ranking'][1]['reason'], 'resource_limit_exceeded')
        self.assertEqual(frequency['ranking'][1]['proposed_resource_usage'], {'relations': 3})
        for method in (select_single_gain_density, optimize, solve_exact):
            result = method(problem)
            self.assertEqual(result['selected'], ['b', 'c', 'z'])
            self.assertEqual(result['objective'], '20')
            self.assertEqual(result['resource_usage'], {'relations': 2})
            self.assertTrue(result['feasible'])
        self.assertEqual(problem, before)

    def test_zero_capacity_preserves_zero_resource_candidates_for_every_policy(self):
        problem = fixture()
        problem['resource_limits']['relations'] = 0
        for method in (select_frequency, select_single_gain_density, optimize, solve_exact):
            result = method(problem)
            self.assertEqual(result['selected'], ['z'])
            self.assertEqual(result['resource_usage'], {'relations': 0})

    def test_dependency_closure_counts_shared_resource_once(self):
        problem = fixture()
        problem['candidates'][0]['resources']['relations'] = 1
        for row in problem['candidates'][1:3]:
            row['requires'] = ['a']
        model = _Problem(problem)
        self.assertEqual(model.resource_usage(model.closure(model.mask(['b', 'c']))), {'relations': 3})
        self.assertTrue(evaluate(problem, ['a', 'b'])['feasible'])
        self.assertFalse(evaluate(problem, ['a', 'b', 'c'])['feasible'])
        for method in (select_frequency, select_single_gain_density, optimize, solve_exact):
            result = method(problem)
            self.assertTrue(result['feasible'])
            self.assertEqual(result['resource_usage'], {'relations': 2})
            self.assertIn('a', result['selected'])

    def test_absent_resource_contract_preserves_existing_domain(self):
        problem = fixture()
        del problem['resource_limits']
        for row in problem['candidates']:
            del row['resources']
        self.assertTrue(evaluate(problem, ['a', 'b', 'c', 'z'])['feasible'])
        self.assertEqual(solve_exact(problem)['objective'], '32')
        self.assertEqual(optimize(problem)['resource_usage'], {})

    def test_invalid_resource_types_and_undeclared_resources_are_rejected(self):
        for value in (-1, True, 1.0, '1', None, []):
            for where in ('limit', 'candidate'):
                with self.subTest(value=value, where=where):
                    problem = fixture()
                    target = problem['resource_limits'] if where == 'limit' else problem['candidates'][0]['resources']
                    target['relations'] = value
                    with self.assertRaisesRegex(ValueError, 'nonnegative integer'):
                        _Problem(problem)
        problem = fixture()
        problem['candidates'][0]['resources']['undeclared'] = 0
        with self.assertRaisesRegex(ValueError, 'undeclared resource'):
            _Problem(problem)
        for value in ([], None, 1):
            problem = fixture()
            problem['resource_limits'] = value
            with self.assertRaisesRegex(ValueError, 'must be an object'):
                _Problem(problem)

    def test_multiple_resource_exact_and_all_approximation_paths_match_exhaustive_domain(self):
        randomizer = random.Random(6171)
        for iteration in range(8):
            problem = dict(mode='plans', budget_bytes=9,
                resource_limits={'relations': 3, 'other': 4},
                candidates=[dict(id=str(i), size_bytes=randomizer.randint(1, 3),
                    resources={'relations': randomizer.randint(0, 2), 'other': randomizer.randint(0, 2)})
                    for i in range(6)],
                queries=[dict(id=str(q), baseline_cost=20, frequency=q + 1,
                    plans=[dict(id=str(p), requires=randomizer.sample([str(i) for i in range(6)],
                        randomizer.randint(1, 3)), cost=randomizer.randint(0, 19)) for p in range(5)])
                    for q in range(3)])
            problem['candidates'][2]['requires'] = ['0']
            problem['conflicts'] = [['1', '4']]
            feasible = [evaluate(problem, [str(i) for i, flag in enumerate(bits) if flag])
                        for bits in itertools.product((False, True), repeat=6)]
            optimum = max(Fraction(row['objective']) for row in feasible if row['feasible'])
            exact = solve_exact(problem, time_limit=20)
            self.assertEqual(Fraction(exact['objective']), optimum, iteration)
            self.assertEqual(exact['certificate']['strict_improvement_status'], 'INFEASIBLE')
            for allowance in (0, 3, 10000):
                approximation = optimize(problem, max_heuristic_evaluations=allowance)
                self.assertTrue(approximation['feasible'])
                self.assertLessEqual(Fraction(approximation['objective']), optimum)
                self.assertGreaterEqual(Fraction(approximation['upper_bound']), optimum)
            # The bounded general search also uses the same violations gate.
            searched = _general(_Problem(problem), 10000, 10000)
            self.assertEqual(Fraction(searched['objective']), optimum)


if __name__ == '__main__':
    unittest.main()
