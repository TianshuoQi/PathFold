import copy
import unittest

from selection.ranked_baselines import select_frequency_coverage
from selection.select import ALL_METHODS, METHODS
from selection.tests.test_lazy_pricing import on_demand, synthetic


def problem(budget):
    return {'mode': 'plans', 'budget_bytes': budget, 'cost_coverage': {'complete': True},
        'candidates': [{'id': 'big', 'size_bytes': 6}, {'id': 'alt', 'size_bytes': 6},
                       {'id': 'key', 'size_bytes': 2}, {'id': 'tiny', 'size_bytes': 1}],
        'queries': [
            # The most frequent query: two alternative indexes of one path.
            {'id': 'hot', 'frequency': 5, 'baseline_cost': 100,
             'plans': [{'id': 'h1', 'requires': ['big'], 'cost': 90},
                       {'id': 'h2', 'requires': ['alt'], 'cost': 10}]},
            {'id': 'heavy', 'frequency': 2, 'baseline_cost': 10000,
             'plans': [{'id': 'k1', 'requires': ['key'], 'cost': 1}]},
            {'id': 'light', 'frequency': 2, 'baseline_cost': 100,
             'plans': [{'id': 'l1', 'requires': ['tiny', 'key'], 'cost': 50},
                       {'id': 'l2', 'requires': ['big'], 'cost': 40}]}]}


class FrequencyCoverageTest(unittest.TestCase):
    def test_one_combination_per_query_in_frequency_order(self):
        result = select_frequency_coverage(problem(9))
        # hot takes one of its equal-size alternatives (plan ID decides), never both;
        # heavy then takes key; light reuses big at no added bytes.
        self.assertEqual(result['selected'], ['big', 'key'])
        rows = {row['query_id']: row for row in result['ranking']}
        self.assertEqual([r['query_id'] for r in result['ranking']], ['hot', 'heavy', 'light'])
        self.assertEqual(rows['hot']['combination'], 'h1')
        self.assertEqual(rows['light']['combination'], 'l2')
        self.assertEqual(rows['light']['incremental_size_bytes'], '0')
        self.assertEqual(result['statistics']['covered_queries'], 3)

    def test_skips_queries_that_no_longer_fit(self):
        result = select_frequency_coverage(problem(7))
        self.assertEqual(result['selected'], ['big'])
        rows = {row['query_id']: row for row in result['ranking']}
        self.assertEqual(rows['heavy']['reason'], 'no_fitting_combination')

    def test_costs_are_not_read(self):
        changed = problem(9)
        for query in changed['queries']:
            for plan in query['plans']:
                plan['cost'] = 1
        self.assertEqual(select_frequency_coverage(changed)['selected'],
                         select_frequency_coverage(problem(9))['selected'])

    def test_on_demand_model_selects_the_same(self):
        for seed in range(15):
            full = synthetic(seed)
            for budget in (0, 3, 6, 10, 20):
                full['budget_bytes'] = budget
                lazy, _ = on_demand(full, budget)
                lazy['budget_bytes'] = budget
                self.assertEqual(select_frequency_coverage(copy.deepcopy(full))['selected'],
                                 select_frequency_coverage(lazy)['selected'])

    def test_registered_method(self):
        self.assertEqual(ALL_METHODS['coverage'], 'frequency-coverage')
        # Campaigns that run every method of METHODS keep their four.
        self.assertNotIn('coverage', METHODS)


if __name__ == '__main__':
    unittest.main()
