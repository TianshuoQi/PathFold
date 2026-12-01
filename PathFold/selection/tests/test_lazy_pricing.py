import copy
import random
import tempfile
import unittest

from selection.lazy_pricing import CostEntries, demanded_plans, strip_prices
from selection.optimizer import evaluate, optimize
from selection.ranked_baselines import select_ranked


def synthetic(seed):
    rng = random.Random(seed)
    candidates = [{'id': f'c{i}', 'size_bytes': rng.choice([1, 2, 3, 5, 8, 13]),
                   'build_cost': 0, 'maintenance_cost': 0} for i in range(10)]
    candidates[7]['requires'] = ['c2']
    queries = []
    for q in range(6):
        plans = []
        for p in range(8):
            requires = sorted(rng.sample([c['id'] for c in candidates], rng.choice([1, 1, 2, 3])))
            plans.append({'id': f'q{q}p{p}', 'requires': requires, 'explicit_views': requires,
                          'cost': rng.randint(1, 90)})
        queries.append({'id': f'q{q}', 'frequency': rng.randint(1, 5), 'baseline_cost': 100, 'plans': plans})
    return {'mode': 'plans', 'budget_bytes': 0, 'candidates': candidates, 'queries': queries,
            'conflicts': [['c0', 'c1']], 'cost_coverage': {'complete': True}}


def on_demand(full, budget):
    """What lazy_pricing.price produces, with prices taken from the full model."""
    skeleton = strip_prices(full)
    demand = demanded_plans(skeleton, budget)
    prices = {(q['id'], p['id']): p['cost'] for q in full['queries'] for p in q['plans']}
    model = copy.deepcopy(skeleton)
    model.pop('pricing_state')
    for query, original in zip(model['queries'], full['queries']):
        query['baseline_cost'] = original['baseline_cost']
        query['unpriced_plans'] = [p for p in query['plans'] if (query['id'], p['id']) not in demand]
        query['plans'] = [dict(p, cost=prices[query['id'], p['id']]) for p in query['plans']
                          if (query['id'], p['id']) in demand]
    model['cost_coverage'] = {'complete': True}
    return model, len(demand)


class OnDemandPricingTest(unittest.TestCase):
    def test_selections_match_full_pricing(self):
        skipped = 0
        for seed in range(25):
            full = synthetic(seed)
            for budget in (0, 3, 6, 10, 20):
                full['budget_bytes'] = budget
                lazy, demanded = on_demand(full, budget)
                lazy['budget_bytes'] = budget
                skipped += sum(len(q['plans']) for q in full['queries']) - demanded
                expected, actual = optimize(full), optimize(lazy)
                self.assertEqual(expected['selected'], actual['selected'])
                self.assertEqual(expected['objective'], actual['objective'])
                self.assertEqual(expected['query_plans'], actual['query_plans'])
                for method in ('frequency', 'density'):
                    self.assertEqual(select_ranked(full, method=method)['selected'],
                                     select_ranked(lazy, method=method)['selected'])
                # A smaller budget can reuse the model demanded at a larger one.
                lazy['budget_bytes'] = budget // 2
                full['budget_bytes'] = budget // 2
                self.assertEqual(optimize(full)['selected'], optimize(lazy)['selected'])
        self.assertGreater(skipped, 0)

    def test_larger_budget_requires_more_prices(self):
        full = synthetic(3)
        lazy, _ = on_demand(full, 3)
        self.assertTrue(any(q.get('unpriced_plans') for q in lazy['queries']))
        lazy['budget_bytes'] = 100
        with self.assertRaisesRegex(ValueError, 'price it on demand first'):
            evaluate(lazy, [])

    def test_cost_entries_are_content_addressed(self):
        with tempfile.TemporaryDirectory() as folder:
            store = CostEntries(folder)
            context = {'engine': 'e', 'schema_sha256': 's'}
            key = CostEntries.key(context, {'id': 'a', 'cypher': 'MATCH (n) RETURN n'})
            self.assertEqual(key, CostEntries.key(context, {'id': 'b', 'cypher': 'MATCH (n) RETURN n'}))
            self.assertNotEqual(key, CostEntries.key({**context, 'schema_sha256': 't'},
                                                     {'id': 'a', 'cypher': 'MATCH (n) RETURN n'}))
            self.assertIsNone(store.get(key))
            store.put(key, {'work': 7}, {})
            self.assertEqual(CostEntries(folder).get(key), {'work': 7})
            with self.assertRaisesRegex(ValueError, 'changed a stored cost'):
                store.put(key, {'work': 8}, {})


if __name__ == '__main__':
    unittest.main()
