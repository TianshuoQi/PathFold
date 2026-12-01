"""Static ranking policies use one shared complete-query selection model."""
import copy
from fractions import Fraction
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from selection.optimizer import _Problem, evaluate, optimize
from selection.ranked_baselines import (_reference_incumbents,
    _select_ranked, select_frequency, select_ranked, select_single_gain_density)
from selection.select import solve_budgets


def fixture():
    return dict(mode='plans', budget_bytes=6,
        candidates=[dict(id='a', size_bytes=4), dict(id='b', size_bytes=3), dict(id='c', size_bytes=2)],
        queries=[dict(id=identifier, frequency=frequency, baseline_cost=10,
                      plans=[dict(id=identifier + '-plan', requires=[identifier], cost=cost)])
                 for identifier, frequency, cost in [('a', 100, 8), ('b', 90, 2), ('c', 80, 6)]])


def proved_exact(problem, **kwargs):
    # This fixture's tiny candidate space is exhaustively evaluated; no solver
    # or database process is needed to verify the comparison integration.
    ids = [row['id'] for row in problem['candidates']]
    feasible = [evaluate(problem, [identifier for i, identifier in enumerate(ids) if mask & (1 << i)])
                for mask in range(1 << len(ids))]
    feasible = [row for row in feasible if row['feasible']]
    result = max(feasible, key=lambda row: (Fraction(row['objective']), -Fraction(row['size_bytes'])))
    result.update(algorithm='exact_integer_cp_sat', optimal=True, optimal_for_supplied_plans=True,
                  certificate=dict(strict_improvement_status='INFEASIBLE'),
                  statistics=dict(status='OPTIMAL'), guarantee=dict(certified_ratio='1'))
    return result


class RankedBaselineTests(unittest.TestCase):
    def test_frequency_skips_large_middle_candidate_and_continues(self):
        original = fixture()
        before = copy.deepcopy(original)
        result = select_frequency(original)
        self.assertEqual(original, before)
        self.assertEqual(result['selected'], ['a', 'c'])
        self.assertEqual(result['size_bytes'], '6')
        self.assertEqual([row['id'] for row in result['ranking']], ['a', 'b', 'c'])
        self.assertEqual(result['ranking'][1]['reason'], 'storage_budget_exceeded')
        self.assertEqual(result['objective'], evaluate(original, ['a', 'c'])['objective'])
        self.assertIsNone(result['guarantee']['certified_ratio'])
        self.assertFalse(result['optimal'])

    def test_frequency_uses_distinct_query_owners_before_dominance_pruning(self):
        problem = fixture()
        problem['queries'][0]['plans'].extend([
            dict(id='a-repeat', requires=['a'], cost=9),
            dict(id='dominated-ab', requires=['a', 'b'], cost=9)])
        result = select_frequency(problem)
        rows = {row['id']: row for row in result['ranking']}
        self.assertEqual(rows['a']['query_frequency'], '100')
        self.assertEqual(rows['b']['query_frequency'], '190')
        self.assertEqual(rows['b']['serving_query_ids'], ['a', 'b'])
        self.assertEqual(result['ranking'][0]['id'], 'b')

    def test_explicit_reads_do_not_credit_build_only_dependencies(self):
        problem = dict(mode='plans', budget_bytes=9,
            candidates=[dict(id='dependency', size_bytes=3),
                        dict(id='a', size_bytes=4, requires=['dependency']),
                        dict(id='b', size_bytes=2, requires=['dependency'])],
            queries=[dict(id='qa', frequency=10, baseline_cost=100,
                          plans=[dict(id='pa', requires=['a', 'dependency'], explicit_views=['a'], cost=10)]),
                     dict(id='qb', frequency=5, baseline_cost=100,
                          plans=[dict(id='pb', requires=['b', 'dependency'], explicit_views=['b'], cost=20)])])
        result = select_frequency(problem)
        rows = {row['id']: row for row in result['ranking']}
        self.assertEqual(result['selected'], ['a', 'b', 'dependency'])
        self.assertEqual(result['size_bytes'], '9')
        self.assertEqual(rows['dependency']['query_frequency'], '0')
        self.assertEqual(rows['dependency']['reason'], 'already_selected_as_dependency')
        self.assertEqual(rows['a']['incremental_size_bytes'], '7')
        self.assertEqual(rows['b']['incremental_size_bytes'], '2')
        self.assertLess(result['build_order'].index('dependency'), result['build_order'].index('a'))
        dense = select_single_gain_density(problem)
        rows = {row['id']: row for row in dense['ranking']}
        self.assertEqual(rows['a']['score'], '90/7')
        self.assertEqual(rows['b']['score'], '16')

    def test_conflicts_and_internally_conflicting_dependency_closures_are_rejected(self):
        problem = fixture()
        problem['budget_bytes'] = 20
        problem['conflicts'] = [['a', 'b']]
        result = select_frequency(problem)
        self.assertEqual(result['selected'], ['a', 'c'])
        self.assertEqual(result['ranking'][1]['reason'], 'conflicting_candidates')
        problem['candidates'][0]['requires'] = ['b']
        result = select_frequency(problem)
        self.assertEqual(result['selected'], ['b', 'c'])
        self.assertEqual(result['ranking'][0]['reason'], 'conflicting_candidates')

    def test_density_uses_unweighted_singleton_complete_query_savings(self):
        problem = dict(mode='plans', budget_bytes=1,
            candidates=[dict(id='a', size_bytes=1), dict(id='b', size_bytes=1)],
            queries=[dict(id='hot', frequency=1000, baseline_cost=10,
                          plans=[dict(id='a', requires=['a'], cost=9)]),
                     dict(id='cold', frequency=1, baseline_cost=10,
                          plans=[dict(id='b', requires=['b'], cost=1)])])
        self.assertEqual(select_frequency(problem)['selected'], ['a'])
        result = select_single_gain_density(problem)
        self.assertEqual(result['selected'], ['b'])
        self.assertEqual(result['ranking'][0]['score'], '9')
        self.assertEqual(result['objective'], '9')
        self.assertEqual(result['query_plans'][0]['frequency'], '1000')

    def test_density_remains_static_after_redundant_candidate_is_selected(self):
        problem = dict(mode='plans', budget_bytes=2,
            candidates=[dict(id=identifier, size_bytes=1) for identifier in ['a', 'b', 'c']],
            queries=[dict(id='q', frequency=1, baseline_cost=10, plans=[
                dict(id='pa', requires=['a'], cost=1), dict(id='pb', requires=['b'], cost=2)]),
                     dict(id='r', frequency=1, baseline_cost=10, plans=[
                         dict(id='pc', requires=['c'], cost=6)])])
        result = select_single_gain_density(problem)
        self.assertEqual(result['selected'], ['a', 'b'])
        self.assertEqual([row['score'] for row in result['ranking']], ['9', '8', '4'])
        self.assertEqual(result['objective'], '9')

    def test_zero_singleton_gain_does_not_sum_complementary_plan_fragments(self):
        problem = dict(mode='plans', budget_bytes=2,
            candidates=[dict(id='a', size_bytes=1), dict(id='b', size_bytes=1)],
            queries=[dict(id='q', frequency=10, baseline_cost=10,
                          plans=[dict(id='pair', requires=['a', 'b'], cost=0)])])
        result = select_single_gain_density(problem)
        self.assertEqual(result['selected'], [])
        self.assertEqual([row['reason'] for row in result['ranking']], ['nonpositive_score'] * 2)
        self.assertEqual(select_frequency(problem)['selected'], ['a', 'b'])

    def test_ties_use_stable_id_only(self):
        problem = fixture()
        for query in problem['queries']:
            query['frequency'] = 1
        problem['budget_bytes'] = 4
        self.assertEqual(select_frequency(problem)['selected'], ['a'])
        for index, query in enumerate(problem['queries']):
            query['plans'][0]['cost'] = 10 - problem['candidates'][index]['size_bytes']
        result = select_single_gain_density(problem)
        self.assertEqual([row['id'] for row in result['ranking']], ['a', 'b', 'c'])
        self.assertEqual(result['selected'], ['a'])

    def test_zero_frequency_and_zero_budget_are_respected(self):
        problem = fixture()
        problem['queries'][0]['frequency'] = 0
        result = select_frequency(problem)
        self.assertNotIn('a', result['selected'])
        self.assertEqual(result['ranking'][-1]['reason'], 'nonpositive_score')
        problem['budget_bytes'] = 0
        for policy in (select_frequency, select_single_gain_density):
            result = policy(problem)
            self.assertEqual(result['selected'], [])
            self.assertEqual(result['size_bytes'], '0')
            self.assertEqual(result['objective'], '0')

    def test_original_penalties_are_preserved_even_if_baseline_net_gain_is_negative(self):
        problem = fixture()
        problem['candidates'][0]['build_cost'] = 10000
        result = select_frequency(problem)
        self.assertEqual(result['selected'], ['a', 'c'])
        self.assertLess(Fraction(result['objective']), 0)
        self.assertEqual(result['cost_breakdown']['build_cost'], '10000')
        self.assertEqual(result['objective'], evaluate(problem, ['a', 'c'])['objective'])

    def test_fractions_remain_exact_and_input_contracts_are_validated(self):
        problem = fixture()
        problem['queries'][0]['frequency'] = '1/3'
        result = select_frequency(problem)
        self.assertEqual(next(row['score'] for row in result['ranking'] if row['id'] == 'a'), '1/3')
        problem['queries'][0]['plans'][0]['explicit_views'] = ['b']
        with self.assertRaisesRegex(ValueError, 'explicit_views'):
            select_frequency(problem)
        with self.assertRaisesRegex(ValueError, 'method'):
            select_ranked(fixture(), method='unknown')
        problem = fixture()
        problem['mode'] = 'independent'
        with self.assertRaisesRegex(ValueError, 'query-rewrite cost model'):
            select_frequency(problem)


class CallLocalModelReuseTests(unittest.TestCase):
    def test_standalone_baselines_construct_once_and_keep_complete_evaluation(self):
        original_init = _Problem.__init__
        for method in ('frequency', 'density'):
            with self.subTest(method=method):
                problem = fixture()
                problem['queries'][0]['frequency'] = '1/3'
                problem['candidates'][0]['build_cost'] = '2/7'
                problem['execution_policy'] = {'source': ['caller-owned']}
                before, models = copy.deepcopy(problem), []

                def counted_init(model, data):
                    models.append(model)
                    original_init(model, data)

                with patch.object(_Problem, '__init__', counted_init):
                    result = select_ranked(problem, method=method)
                self.assertEqual(len(models), 1)
                self.assertEqual(problem, before)
                expected = evaluate(problem, result['selected'])
                for key, value in expected.items():
                    self.assertEqual(result[key], value, key)
                self.assertEqual(result['execution_policy'], problem['execution_policy'])
                self.assertIsNot(result['execution_policy'], problem['execution_policy'])

    def test_optimize_shares_one_model_but_frequency_owners_use_raw_plans(self):
        problem = fixture()
        problem['queries'][0]['frequency'] = '100/3'
        problem['queries'][0]['plans'].extend([
            dict(id='a-repeat', requires=['a'], cost=9),
            dict(id='dominated-ab', requires=['a', 'b'], cost=9)])
        before = copy.deepcopy(problem)
        original_init, models, references = _Problem.__init__, [], []

        def counted_init(model, data):
            models.append(model)
            original_init(model, data)

        def capture_references(raw, model):
            value = _reference_incumbents(raw, model)
            references.append((raw, model, value))
            return value

        with patch.object(_Problem, '__init__', counted_init), patch(
                'selection.ranked_baselines._reference_incumbents', capture_references):
            result = optimize(problem, max_heuristic_evaluations=0)
        self.assertEqual(len(models), 1)
        self.assertEqual(len(references), 1)
        raw, model, incumbents = references[0]
        self.assertTrue(raw is problem and model is models[0])
        self.assertEqual(problem, before)
        self.assertEqual(len(models[0].queries[0][3]), 1)
        self.assertEqual([row[0] for row in incumbents], ['frequency', 'density'])
        # The lean incumbents are exactly the ranked baselines' selections,
        # whose frequency owners count the raw (dominated) plans.
        for method, mask, _ in incumbents:
            ranked = _select_ranked(problem, model, method)
            self.assertEqual(sorted(ranked['selected']), [model.ids[i] for i in range(model.n) if mask >> i & 1])
            self.assertGreaterEqual(Fraction(result['objective']), Fraction(ranked['objective']))
        frequency = _select_ranked(problem, model, 'frequency')
        ranked_b = next(row for row in frequency['ranking'] if row['id'] == 'b')
        self.assertEqual(ranked_b['query_frequency'], '370/3')
        self.assertEqual(ranked_b['serving_query_ids'], ['a', 'b'])
        self.assertEqual(frequency['certificate']['frequency_owner_evidence'], {
            'plans_with_explicit_views': 0, 'plans_using_requires_fallback': 5})

    def test_shared_and_separate_reference_models_preserve_entire_certificate(self):
        problem = fixture()
        problem['budget_bytes'] = 9
        problem['candidates'][0]['requires'] = ['c']
        problem['candidates'][0]['maintenance_cost'] = '1/7'
        problem['queries'][0]['frequency'] = '100/3'
        problem['conflicts'] = [['a', 'b']]

        def separate_model(raw, unused_model, method):
            return _select_ranked(raw, _Problem(raw), method)

        for limit in (0, 20):
            with self.subTest(max_heuristic_evaluations=limit):
                actual = optimize(problem, max_heuristic_evaluations=limit)
                with patch('selection.ranked_baselines._select_ranked', separate_model):
                    expected = optimize(problem, max_heuristic_evaluations=limit)
                # Only measured durations differ; compare the entire remaining
                # decision, rational objective, search statistics and certificate.
                actual['statistics'].pop('ranked_reference_selection_seconds')
                expected['statistics'].pop('ranked_reference_selection_seconds')
                self.assertEqual(actual, expected)

    def test_public_validation_order_and_raw_owner_validation_are_preserved(self):
        with patch.object(_Problem, '__init__', side_effect=AssertionError('unexpected construction')):
            with self.assertRaisesRegex(ValueError, 'method'):
                select_ranked(fixture(), method='unknown')
            problem = fixture()
            problem['mode'] = 'independent'
            with self.assertRaisesRegex(ValueError, 'query-rewrite cost model'):
                select_ranked(problem, method='unknown')
        problem = fixture()
        problem['queries'][0]['plans'].append(dict(
            id='dominated-invalid-owner', requires=['a'], explicit_views=['b'], cost=9))
        for selector in (select_frequency, select_single_gain_density, optimize):
            with self.subTest(selector=selector.__name__):
                with self.assertRaisesRegex(ValueError, 'explicit_views'):
                    selector(problem)

    def test_a_later_call_revalidates_the_changed_input_without_cross_budget_cache(self):
        original_init, models = _Problem.__init__, []

        def counted_init(model, data):
            models.append(model)
            original_init(model, data)

        problem = fixture()
        with patch.object(_Problem, '__init__', counted_init):
            first = select_frequency(problem)
            problem['budget_bytes'] = 0
            problem['queries'][0]['frequency'] = '1/3'
            second = select_frequency(problem)
        self.assertEqual(len(models), 2)
        self.assertIsNot(models[0], models[1])
        self.assertEqual(first['selected'], ['a', 'c'])
        self.assertEqual(second['selected'], [])
        self.assertEqual(second['budget_bytes'], '0')
        self.assertEqual(next(row['score'] for row in second['ranking'] if row['id'] == 'a'), '1/3')


class FourSelectorSweepTests(unittest.TestCase):
    def test_four_methods_share_one_model_and_freeze_evaluated_deployments(self):
        with tempfile.TemporaryDirectory() as directory, patch('selection.select.solve_exact', proved_exact):
            rows = solve_budgets(fixture(), [0, 6], directory,
                                 methods=('greedy', 'exact', 'frequency', 'density'))
            self.assertEqual(len(rows), 8)
            self.assertEqual({row['method'] for row in rows},
                             {'plan-approx', 'plan-exact', 'frequency-first', 'single-gain-density'})
            for row in rows:
                self.assertEqual(row['selection_status'], 'completed')
                self.assertTrue(row['optimum_proven'])
                self.assertIsNotNone(row['gain_ratio_to_complete_plan_optimum'])
                folder = Path(directory) / str(row['budget_bytes']) / row['method']
                deployment = json.loads((folder / 'deployment-selection.json').read_text())
                problem = fixture()
                problem['budget_bytes'] = row['budget_bytes']
                expected = evaluate(problem, deployment['selected'])
                self.assertEqual(deployment['query_plans'], expected['query_plans'])
                self.assertEqual(deployment['objective'], expected['objective'])

    def test_unproved_exact_status_never_produces_optimum_or_deployment(self):
        def timeout(problem, output, **kwargs):
            Path(output).mkdir(parents=True, exist_ok=True)
            (Path(output) / 'incomplete.json').write_text(json.dumps(dict(status='FEASIBLE')))
            raise RuntimeError('Exact optimum not established: FEASIBLE')

        with tempfile.TemporaryDirectory() as directory, patch('selection.select.solve_exact', timeout):
            rows = solve_budgets(fixture(), [0, 6], directory,
                                 methods=('greedy', 'exact', 'frequency', 'density'))
            self.assertEqual(len(rows), 8)
            self.assertTrue(all(row['gain_ratio_to_complete_plan_optimum'] is None for row in rows))
            for row in rows:
                if row['method'] == 'plan-exact':
                    self.assertEqual(row['selection_status'], 'optimum_not_established')
                    self.assertEqual(row['solver_status'], 'FEASIBLE')
                    self.assertIsNone(row['complete_plan_gain'])
                    self.assertFalse((Path(directory) / str(row['budget_bytes']) / row['method'] /
                                      'deployment-selection.json').exists())
                else:
                    self.assertEqual(row['selection_status'], 'completed')

    def test_returned_exact_incumbent_without_proof_is_rejected(self):
        def unproved(problem, **kwargs):
            result = proved_exact(problem)
            result['certificate']['strict_improvement_status'] = 'UNKNOWN'
            return result

        with tempfile.TemporaryDirectory() as directory, patch('selection.select.solve_exact', unproved):
            rows = solve_budgets(fixture(), [6], directory, methods=('exact', 'frequency'))
            exact = next(row for row in rows if row['method'] == 'plan-exact')
            self.assertEqual(exact['selection_status'], 'optimum_not_established')
            self.assertFalse(exact['optimal_for_supplied_plans'])
            self.assertIsNone(exact['gain_ratio_to_complete_plan_optimum'])

    def test_failed_rerun_removes_stale_deployment(self):
        with tempfile.TemporaryDirectory() as directory:
            with patch('selection.select.solve_exact', proved_exact):
                solve_budgets(fixture(), [6], directory, methods=('exact',))
            deployment = Path(directory) / '6/plan-exact/deployment-selection.json'
            self.assertTrue(deployment.is_file())
            with patch('selection.select.solve_exact', side_effect=RuntimeError(
                    'Strictly-better infeasibility was not established')):
                rows = solve_budgets(fixture(), [6], directory, methods=('exact',))
            self.assertFalse(deployment.exists())
            self.assertEqual(rows[0]['selection_status'], 'optimum_not_established')


if __name__ == '__main__':
    unittest.main()
