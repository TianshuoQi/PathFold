"""Reference floors and storage pruning retain the complete-plan objective."""
import copy
from fractions import Fraction as F
import itertools
import random
import unittest

from selection.optimizer import _Problem, _general, _prune_redundant, evaluate, optimize
from selection.ranked_baselines import select_ranked


class RedundantSelectionTests(unittest.TestCase):
    def test_largest_dependent_closed_deletion_preserves_objective(self):
        problem = dict(mode='plans', budget_bytes=30, candidates=[
            dict(id='parent', size_bytes=7),
            dict(id='dependent', size_bytes=3, requires=['parent']),
            dict(id='replacement', size_bytes=5)],
            queries=[dict(id='q', frequency='3/7', baseline_cost=10, plans=[
                dict(id='original', requires=['dependent'], cost=1),
                dict(id='replacement', requires=['replacement'], cost=1)])])
        model = _Problem(problem)
        selected, proof = _prune_redundant(model, model.all)
        self.assertEqual(model.details(selected)['selected'], ['replacement'])
        self.assertEqual(model.objective(selected), F(27, 7))
        self.assertEqual(proof['steps'][0]['root_candidate'], 'parent')
        self.assertEqual(proof['steps'][0]['removed'], ['dependent', 'parent'])
        self.assertEqual(proof['freed_bytes'], '10')
        self.assertFalse(proof['globally_minimum_storage_proven'])

    def test_required_dependency_and_tiny_rational_gain_cannot_be_removed(self):
        problem = dict(mode='plans', budget_bytes=10,
            candidates=[dict(id='parent', size_bytes=2), dict(id='view', size_bytes=3, requires=['parent']),
                        dict(id='redundant', size_bytes=4)],
            queries=[dict(id='q', frequency='1/1000000000000000000000000000000', baseline_cost=2,
                          plans=[dict(id='p', requires=['view'], cost=1)])])
        model = _Problem(problem)
        selected, proof = _prune_redundant(model, model.all)
        self.assertEqual(model.details(selected)['selected'], ['parent', 'view'])
        self.assertEqual(proof['removed_candidates'], ['redundant'])
        self.assertFalse(model.violations(selected))

    def test_zero_net_objective_can_release_all_storage_without_float_tolerance(self):
        problem = dict(mode='plans', budget_bytes=2,
            candidates=[dict(id='a', size_bytes=1, build_cost='1/3')],
            queries=[dict(id='q', baseline_cost=1, frequency='1/3',
                          plans=[dict(id='p', requires=['a'], cost=0)])])
        model = _Problem(problem)
        selected, proof = _prune_redundant(model, model.all)
        self.assertEqual(selected, 0)
        self.assertEqual(proof['preserved_objective'], '0')

    def test_deletion_tie_uses_stable_candidate_id(self):
        problem = dict(mode='plans', budget_bytes=2,
            candidates=[dict(id='b', size_bytes=1), dict(id='a', size_bytes=1)],
            queries=[dict(id='q', baseline_cost=10, plans=[
                dict(id='a', requires=['a'], cost=0), dict(id='b', requires=['b'], cost=0)])])
        model = _Problem(problem)
        selected, proof = _prune_redundant(model, model.all)
        self.assertEqual(proof['steps'][0]['root_candidate'], 'a')
        self.assertEqual(model.details(selected)['selected'], ['b'])

    def test_exhausted_pruning_keeps_exact_deletions_without_claiming_fixed_point(self):
        problem = dict(mode='plans', budget_bytes=5,
            candidates=[dict(id='unused', size_bytes=3), dict(id='needed', size_bytes=2)],
            queries=[dict(id='q', baseline_cost=1,
                          plans=[dict(id='p', requires=['needed'], cost=0)])])
        model = _Problem(problem)
        calls = []

        def limited(mask):
            calls.append(mask)
            return model.objective(mask) if len(calls) == 1 else None

        selected, proof = _prune_redundant(model, model.all,
            evaluate_mask=limited, objective=model.objective(model.all))
        self.assertEqual(model.details(selected)['selected'], ['needed'])
        self.assertEqual(model.objective(selected), model.objective(model.all))
        self.assertEqual(proof['objective_evaluations'], 1)
        self.assertTrue(proof['evaluation_allowance_exhausted'])
        self.assertFalse(proof['dependent_closed_deletion_fixed_point'])


class RankedIncumbentTests(unittest.TestCase):
    def example(self):
        return dict(mode='plans', budget_bytes=6, candidates=[
            dict(id='a', size_bytes=2), dict(id='b', size_bytes=2), dict(id='c', size_bytes=4)],
            queries=[dict(id='hot', frequency=100, baseline_cost=10, plans=[
                dict(id='ab', requires=['a', 'b'], cost=0)]),
                dict(id='cold', frequency=1, baseline_cost=100, plans=[
                dict(id='c', requires=['c'], cost=0)])])

    def test_zero_optional_search_budget_keeps_best_baseline(self):
        problem = self.example()
        original = copy.deepcopy(problem)
        references = [select_ranked(problem, method=m) for m in ('frequency', 'density')]
        result = optimize(problem, max_heuristic_evaluations=0)
        self.assertEqual(result['selected'], ['a', 'b'])
        self.assertGreaterEqual(F(result['objective']), max(F(r['objective']) for r in references))
        self.assertEqual(result['statistics']['heuristic_evaluations'], 0)
        self.assertTrue(result['guarantee']['not_worse_than_ranked_baselines_in_same_model'])
        self.assertEqual(problem, original)

    def test_baselines_are_augmented_without_using_an_additive_objective(self):
        result = optimize(self.example())
        trajectories = result['certificate']['heuristic_trajectories']
        for method in ('frequency', 'density'):
            self.assertIn(method + '_absolute_gain', trajectories)
            self.assertIn(method + '_marginal_gain_per_byte', trajectories)
        self.assertEqual(evaluate(self.example(), result['selected'])['objective'], result['objective'])

    def test_release_redundant_reference_storage_before_bounded_augmentation(self):
        # The complete reference serves six queries but fills the byte budget
        # with an interchangeable view. Starting greedy paths from individual
        # plans cannot rebuild all six useful views within this small allowance.
        # Removing the redundant five-byte view first permits the seventh query.
        problem = dict(mode='plans', budget_bytes=11,
            candidates=[dict(id=f'v{i}', size_bytes=1) for i in range(6)] + [
                dict(id='duplicate', size_bytes=5), dict(id='new', size_bytes=5)],
            queries=[dict(id=f'q{i}', baseline_cost=10, plans=[
                dict(id=f'p{i}', requires=[f'v{i}'], cost=0)] + ([
                dict(id='duplicate', requires=['duplicate'], cost=0)] if i == 0 else []))
                for i in range(6)] + [dict(id='new', baseline_cost=9,
                    plans=[dict(id='new', requires=['new'], cost=0)])])
        model = _Problem(problem)
        initial = model.mask([f'v{i}' for i in range(6)] + ['duplicate'])
        result = _general(model, 0, 30, initial_incumbents=[('reference', initial)])
        self.assertEqual(model.objective(initial), 60)
        self.assertEqual(result['objective'], '69')
        self.assertEqual(result['size_bytes'], '11')
        self.assertTrue(result['feasible'])
        self.assertLessEqual(result['statistics']['heuristic_evaluations'], 30)
        self.assertGreater(result['statistics']['initial_incumbent_pruning_objective_evaluations'], 0)
        evidence = result['certificate']['initial_incumbent_pruning'][0]
        self.assertEqual(evidence['removed_candidates'], ['duplicate'])
        self.assertEqual(evidence['preserved_objective'], '60')
        self.assertEqual(result['certificate']['initial_incumbent_objective_floor'], '60')

    def test_negative_baseline_cannot_displace_empty_nonnegative_incumbent(self):
        problem = self.example()
        for candidate in problem['candidates']:
            candidate['build_cost'] = 10000
        references = [select_ranked(problem, method=m) for m in ('frequency', 'density')]
        self.assertTrue(all(F(r['objective']) < 0 for r in references))
        result = optimize(problem, max_heuristic_evaluations=0)
        self.assertEqual(result['selected'], [])
        self.assertEqual(result['objective'], '0')

    def test_random_conflicts_dependencies_penalties_and_small_search_caps(self):
        rng = random.Random(20261106)
        for example in range(12):
            ids = [str(i) for i in range(5)]
            candidates = [dict(id=i, size_bytes=rng.randint(1, 4),
                build_cost=str(F(rng.randint(0, 3), 3))) for i in ids]
            candidates[3]['requires'] = ['0']
            candidates[4]['requires'] = ['1', '3']
            problem = dict(mode='plans', budget_bytes=rng.randint(4, 12), candidates=candidates,
                conflicts=[['0', '2']], queries=[dict(id=str(q), frequency=str(F(q + 1, 5)),
                    baseline_cost=20, plans=[dict(id=str(p), requires=rng.sample(ids, rng.randint(1, 3)),
                    cost=rng.randint(0, 25)) for p in range(5)]) for q in range(3)])
            feasible = [evaluate(problem, [i for i, include in zip(ids, bits) if include])
                        for bits in itertools.product((False, True), repeat=5)]
            optimum = max(F(v['objective']) for v in feasible if v['feasible'])
            baseline = max(F(select_ranked(problem, method=m)['objective']) for m in ('frequency', 'density'))
            for cap in (0, 1, 7):
                with self.subTest(example=example, cap=cap):
                    result = optimize(problem, max_heuristic_evaluations=cap)
                    value = F(result['objective'])
                    self.assertTrue(result['feasible'])
                    self.assertLessEqual(result['statistics']['heuristic_evaluations'], cap)
                    self.assertGreaterEqual(value, max(F(0), baseline))
                    self.assertLessEqual(value, optimum)
                    self.assertGreaterEqual(F(result['upper_bound']), optimum)
                    model = _Problem(problem)
                    mask = model.mask(result['selected'])
                    for index, cid in enumerate(model.ids):
                        if cid in result['selected']:
                            self.assertNotEqual(model.objective(mask & ~model.dependents[index]), value)


if __name__ == '__main__':
    unittest.main()
