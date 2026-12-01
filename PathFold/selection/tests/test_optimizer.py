from fractions import Fraction as F
import importlib.util
import itertools
import copy
from pathlib import Path
import random
import tempfile
import unittest

from selection.optimizer import evaluate, optimize
from selection.exact import solve_exact
from selection.select import solve_budgets


def problem():
    return {'mode': 'plans', 'budget_bytes': 6,
        'candidates': [{'id': 'a', 'size_bytes': 3}, {'id': 'b', 'size_bytes': 3},
                       {'id': 'c', 'size_bytes': 4}],
        'queries': [{'id': 'hot', 'frequency': 10, 'baseline_cost': 10,
                     'plans': [{'id': 'ab', 'requires': ['a', 'b'], 'cost': 1}]},
                    {'id': 'cold', 'frequency': 1, 'baseline_cost': 10,
                     'plans': [{'id': 'c', 'requires': ['c'], 'cost': 2}]}]}


class QueryRewriteSelectionTests(unittest.TestCase):
    def test_objective_bitsets_preserve_high_arity_and_cross_word_query_order(self):
        from selection.optimizer import _Problem
        candidates = [dict(id=f'c{i:02}', size_bytes=1) for i in range(80)]
        candidates.append(dict(id='parent', size_bytes=1))
        candidates[79]['requires'] = ['parent']
        plans = [dict(id=f'single-{i:02}', requires=[f'c{i:02}'], cost=i+10)
                 for i in range(80)]
        plans.append(dict(id='seventy-required', requires=[f'c{i:02}' for i in range(70)], cost='1/3'))
        queries = [dict(id='many', frequency='2/7', baseline_cost=100, plans=plans),
                   dict(id='later-bit-segment', baseline_cost=10, plans=[
                       dict(id='a-tie', requires=['c79'], cost=2),
                       dict(id='b-tie', requires=['c78'], cost=2)])]
        model = _Problem(dict(mode='plans', budget_bytes=81,
                              candidates=candidates, queries=queries))
        selections = [[], ['c00'], ['parent', 'c79'], ['parent', 'c78', 'c79'],
                      [f'c{i:02}' for i in range(70)], [row['id'] for row in candidates]]
        for chosen in selections:
            selected = set(chosen)
            mask = model.mask(chosen)
            self.assertEqual(model.violations(mask), [])
            expected = F()
            detail = model.details(mask)
            for query, actual in zip(queries, detail['query_plans']):
                available = [(F(plan['cost']), plan['id']) for plan in query['plans']
                             if set(plan['requires']) <= selected]
                cost, identifier = min(available) if available else (F(query['baseline_cost']), None)
                expected += F(query.get('frequency', 1)) * (F(query['baseline_cost']) - cost)
                self.assertEqual((F(actual['cost']), actual['plan']), (cost, identifier))
            self.assertEqual(model.objective(mask), expected)
        # The source plan mentions c79, but its closed requirement also needs
        # parent. Even the pure objective must not enable that incomplete set.
        self.assertEqual(model.objective(model.mask(['c79'])), 0)

    def test_objective_preserves_raw_plan_rationals_and_zero_frequency_details(self):
        from selection.optimizer import _Problem
        tiny = F(1, 10**40)
        data = dict(mode='plans', budget_bytes=4, candidates=[
            dict(id='parent', size_bytes=1, maintenance_cost='1/7'),
            dict(id='a', size_bytes=1, requires=['parent'], build_cost='1/11'),
            dict(id='b', size_bytes=1), dict(id='c', size_bytes=1)], queries=[
            dict(id='weighted', frequency='7/13', baseline_cost='10', plans=[
                dict(id='a-tie', requires=['a'], cost='2/3'),
                dict(id='b-tie', requires=['b'], cost='2/3'),
                dict(id='tiny', requires=['c'], cost=str(F(10) - tiny)),
                dict(id='no-benefit', requires=['parent'], cost=10),
                dict(id='worse', requires=['parent', 'c'], cost=11)]),
            dict(id='zero-weight', frequency=0, baseline_cost=1, plans=[
                dict(id='still-record-the-plan', requires=['b'], cost=0)])])
        model = _Problem(data)
        for flags in itertools.product((False, True), repeat=len(data['candidates'])):
            selected = {row['id'] for row, flag in zip(data['candidates'], flags) if flag}
            if 'a' in selected and 'parent' not in selected:
                continue
            expected = F()
            actual = model.details(model.mask(selected))
            for query, chosen in zip(data['queries'], actual['query_plans']):
                alternatives = [(F(plan['cost']), plan['id']) for plan in query['plans']
                    if set(plan['requires']) <= selected and F(plan['cost']) < F(query['baseline_cost'])]
                cost, plan_id = min(alternatives) if alternatives else (F(query['baseline_cost']), None)
                expected += F(query['frequency']) * (F(query['baseline_cost']) - cost)
                self.assertEqual((chosen['plan'], F(chosen['cost'])), (plan_id, cost))
            expected -= sum((F(row.get('maintenance_cost', 0)) + F(row.get('build_cost', 0))
                             for row in data['candidates'] if row['id'] in selected), F())
            self.assertEqual(F(actual['objective']), expected)
        self.assertEqual(model.objective(model.mask(['c'])), F(7, 13) * tiny)

    def test_prepared_objective_is_rebuilt_only_for_a_new_validated_input(self):
        from selection.optimizer import _Problem
        data = problem()
        model = _Problem(data)
        chosen = model.mask(['a', 'b'])
        self.assertEqual(model.objective(chosen), 90)
        # Changing only the budget changes feasibility, not the exact objective
        # of this fixed set. A new model must read changed query inputs afresh.
        another_budget = copy.copy(model)
        another_budget.budget = F(0)
        self.assertEqual(another_budget.objective(chosen), 90)
        self.assertIn('storage budget exceeded', another_budget.violations(chosen))
        data['queries'][0]['frequency'] = '1/3'
        data['queries'][0]['plans'][0]['cost'] = 4
        self.assertEqual(model.objective(chosen), 90)
        self.assertEqual(_Problem(data).objective(chosen), 2)

    def test_subset_dominance_preserves_cost_and_stable_plan_for_every_deployment(self):
        data = problem()
        data['budget_bytes'] = 10
        data['candidates'][1]['requires'] = ['a']
        data['queries'][0]['plans'] = [
            {'id': 'a-tied-superset', 'requires': ['b', 'c'], 'cost': 1},
            {'id': 'b-tied-subset', 'requires': ['b'], 'cost': 1},
            {'id': 'dominated', 'requires': ['a', 'b', 'c'], 'cost': 4},
            {'id': 'independent', 'requires': ['c'], 'cost': 3}]
        from selection.optimizer import _Problem
        model = _Problem(data)
        self.assertEqual([p[1] for p in model.queries[0][3]],
                         ['a-tied-superset', 'b-tied-subset', 'independent'])
        for size in range(4):
            for selected in itertools.combinations('abc', size):
                result = evaluate(data, list(selected))
                if not result['feasible']:
                    continue
                objective = F(0)
                for query, chosen in zip(data['queries'], result['query_plans']):
                    feasible = [(F(p['cost']), p['id']) for p in query['plans']
                                if set(p['requires']) <= set(selected)
                                and F(p['cost']) < F(query['baseline_cost'])]
                    cost, plan = min(feasible) if feasible else (F(query['baseline_cost']), None)
                    self.assertEqual((F(chosen['cost']), chosen['plan']), (cost, plan))
                    objective += F(query['frequency']) * (F(query['baseline_cost']) - cost)
                self.assertEqual(F(result['objective']), objective)

    def test_repeated_plans_with_same_dependency_closure_preserve_every_deployment(self):
        data = problem()
        data['candidates'][1]['requires'] = ['a']
        data['queries'][0]['plans'] += [
            {'id': 'expensive-repeat', 'requires': ['b'], 'cost': 4},
            {'id': 'z-equal-repeat', 'requires': ['b'], 'cost': 1}]
        for size in range(4):
            for selected in itertools.combinations('abc', size):
                value = evaluate(data, list(selected))
                if value['feasible']:
                    self.assertEqual(F(value['objective']),
                        (F(90) if 'b' in selected else F(0)) + (F(8) if 'c' in selected else F(0)))
        self.assertEqual(optimize(data)['objective'], '90')
        result = solve_exact(data, time_limit=20)
        self.assertEqual(result['selected'], ['a', 'b'])
        self.assertEqual(result['objective'], '90')

    def test_complementarity_and_frequency_drive_selection(self):
        data = problem()
        self.assertEqual(evaluate(data, ['a'])['objective'], '0')
        self.assertEqual(evaluate(data, ['b'])['objective'], '0')
        result = optimize(data)
        self.assertEqual(result['selected'], ['a', 'b'])
        self.assertEqual(result['objective'], '90')
        self.assertEqual(result['statistics']['expanded_nodes'], 0)
        data['queries'][1]['frequency'] = 100
        self.assertEqual(optimize(data)['selected'], ['c'])

    def test_additive_model_is_rejected_by_both_public_solvers(self):
        data = problem(); data['mode'] = 'independent'
        for call in (optimize, solve_exact):
            with self.assertRaisesRegex(ValueError, 'query-rewrite cost model'):
                call(data)

    def test_partial_scan_does_not_claim_structural_guarantee(self):
        result = optimize(problem(), max_heuristic_evaluations=1)
        self.assertFalse(result['certificate']['bundle_coverage']['complete'])
        self.assertIsNone(result['certificate']['structural_ratio'])
        self.assertLessEqual(F(result['objective']), F(result['upper_bound']))

    def test_paper_greedy_omits_extra_initializers_and_exchange(self):
        result = optimize(problem(), paper_only=True)
        self.assertEqual(result['algorithm'], 'paper_view_bundle_greedy')
        self.assertEqual(result['statistics']['heuristic_exchange_checks'], 0)
        self.assertEqual(result['statistics']['heuristic_exchange_improving_rounds'], 0)
        self.assertEqual(result['statistics']['ranked_reference_selection_seconds'], {})
        self.assertNotIn('redundancy_pruning', result['certificate'])

    def test_bounds_against_exhaustive_subsets(self):
        rng = random.Random(1126)
        for _ in range(12):
            data = {'mode': 'plans', 'budget_bytes': 8,
                'candidates': [{'id': str(i), 'size_bytes': rng.randint(1, 5)} for i in range(6)],
                'queries': [{'id': str(q), 'baseline_cost': 20, 'frequency': rng.randint(1, 9),
                    'plans': [{'id': str(p), 'cost': rng.randint(0, 25),
                               'requires': rng.sample([str(i) for i in range(6)], rng.randint(1, 3))}
                              for p in range(5)]} for q in range(3)]}
            values = [evaluate(data, [str(i) for i, bit in enumerate(bits) if bit])
                      for bits in itertools.product((False, True), repeat=6)]
            optimum = max(F(v['objective']) for v in values if v['feasible'])
            actual = optimize(data)
            self.assertLessEqual(F(actual['objective']), optimum)
            self.assertGreaterEqual(F(actual['upper_bound']), optimum)
            self.assertGreaterEqual(F(actual['objective']), optimum / 3)

    def test_sweep_outputs_only_query_rewrite_selection_and_guards_input_changes(self):
        with tempfile.TemporaryDirectory() as directory:
            folder = Path(directory)
            rows = solve_budgets(problem(), [6], folder, methods=('greedy',), time_limit=30.0)
            self.assertEqual([r['method'] for r in rows], ['plan-approx'])
            solve_budgets(problem(), [6], folder, methods=('greedy',), time_limit=30.0)
            data = problem(); data['queries'][0]['frequency'] = 2
            with self.assertRaisesRegex(ValueError, 'inputs changed'):
                solve_budgets(data, [6], folder, methods=('greedy',), time_limit=30.0)
            self.assertFalse(list(folder.rglob('*wiki*')))

    @unittest.skipUnless(importlib.util.find_spec('ortools'), 'Optional exact solver dependency')
    def test_exact_reference_proves_same_model_optimum(self):
        result = solve_exact(problem(), time_limit=15)
        self.assertEqual(result['objective'], '90')
        self.assertTrue(result['optimal'])
        self.assertEqual(result['certificate']['strict_improvement_status'], 'INFEASIBLE')

    @unittest.skipUnless(importlib.util.find_spec('ortools'), 'Optional exact solver dependency')
    def test_exact_large_integer_objective_preserves_tiny_differences(self):
        # The benefit difference of one must survive a 10^30 common scale.
        data = {'mode': 'plans', 'budget_bytes': 1,
            'candidates': [{'id': 'a', 'size_bytes': 1}, {'id': 'b', 'size_bytes': 1}],
            'queries': [{'id': 'q', 'frequency': 1, 'baseline_cost': str(10**30+10),
                        'plans': [{'id': 'a', 'requires': ['a'], 'cost': 2},
                                  {'id': 'b', 'requires': ['b'], 'cost': 1}]}]}
        result = solve_exact(data, time_limit=15)
        self.assertEqual(result['selected'], ['b'])
        self.assertEqual(F(result['objective']), 10**30+9)
        self.assertEqual(result['certificate']['integer_objective_encoding'], 'exact_radix_lexicographic')
        self.assertEqual(result['certificate']['strict_improvement_status'], 'INFEASIBLE')
