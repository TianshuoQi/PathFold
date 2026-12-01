"""Cross-check the integer oracle against independent exhaustive subsets."""
from fractions import Fraction as F
import importlib.util
import itertools
from pathlib import Path
import random
import sys
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / 'myscripts'))
from exact_index_selection import integer_coefficients, solve_exact


def exhaustive(problem):
    candidates = problem['candidates']
    best = F(0)
    for bits in itertools.product((False, True), repeat=len(candidates)):
        chosen = {c['id'] for c, bit in zip(candidates, bits) if bit}
        if sum(F(c['size_bytes']) for c in candidates if c['id'] in chosen) > F(problem['budget_bytes']):
            continue
        if any(a in chosen and b in chosen for a, b in problem.get('conflicts', [])):
            continue
        if any(not set(c.get('requires', [])) <= chosen for c in candidates if c['id'] in chosen):
            continue
        if problem['mode'] == 'independent':
            value = sum(F(c['gain']) for c in candidates if c['id'] in chosen)
        else:
            value = sum(F(q['frequency']) * (F(q['baseline_cost']) - min(
                [F(q['baseline_cost'])] + [F(p['cost']) for p in q['plans'] if set(p['requires']) <= chosen]))
                for q in problem['queries'])
            value -= sum(F(c.get('maintenance_cost', 0)) + F(c.get('build_cost', 0))
                         for c in candidates if c['id'] in chosen)
        best = max(best, value)
    return best


class ExactSelection(unittest.TestCase):
    @unittest.skipUnless(importlib.util.find_spec('ortools'), 'Install ortools')
    def test_unfinished_secondary_search_keeps_the_proved_primary_optimum(self):
        problem = {'mode': 'plans', 'budget_bytes': 4,
            'candidates': [{'id': 'a', 'size_bytes': 2}, {'id': 'b', 'size_bytes': 3}],
            'queries': [{'id': 'q', 'frequency': 1, 'baseline_cost': 10,
                'plans': [{'id': 'pa', 'requires': ['a'], 'cost': 1},
                          {'id': 'pb', 'requires': ['b'], 'cost': 1}]}]}
        result = solve_exact(problem, time_limit=10, storage_tiebreak_time_limit=0)
        self.assertEqual(F(result['objective']), exhaustive(problem))
        self.assertTrue(result['optimal'])
        self.assertEqual(result['certificate']['strict_improvement_status'], 'INFEASIBLE')
        self.assertFalse(result['statistics']['minimum_storage_among_optima_proven'])

    def test_scaling_is_exact_and_rejects_overflow(self):
        values = [F(1, 26 * 10**9), F(17, 26 * 10**9), F(-5, 26 * 10**9)]
        coefficients, scale = integer_coefficients(values)
        self.assertEqual([F(c) / scale for c in coefficients], values)
        with self.assertRaises(ValueError):
            integer_coefficients([F(1, 10**25), F(1)])

    @unittest.skipUnless(importlib.util.find_spec('ortools'), 'Install the optional exact-oracle ortools dependency')
    def test_random_additive_and_complementary_models(self):
        rng = random.Random(3187)
        for mode in ('independent', 'plans'):
            for iteration in range(5):
                ids = [str(i) for i in range(7)]
                candidates = [{'id': cid, 'size_bytes': rng.randint(1, 6),
                    'gain': str(F(rng.randint(-2, 20), 7))} for cid in ids]
                problem = {'mode': mode, 'budget_bytes': 12, 'candidates': candidates,
                    'conflicts': [[a, b] for a, b in itertools.combinations(ids, 2) if rng.random() < .15]}
                if mode == 'plans':
                    candidates[-1]['requires'] = ['0']
                    candidates[0]['maintenance_cost'] = '1/9'
                    problem['queries'] = [{'id': 'q' + str(q), 'frequency': '1/3', 'baseline_cost': '20',
                        'plans': [{'id': 'p' + str(p), 'cost': str(F(rng.randint(0, 60), 3)),
                                   'requires': rng.sample(ids, rng.randint(1, 3))} for p in range(7)]}
                        for q in range(3)]
                result = solve_exact(problem, time_limit=15)
                self.assertEqual(F(result['objective']), exhaustive(problem))
                self.assertTrue(result['optimal'])
                self.assertEqual(result['certificate']['strict_improvement_status'], 'INFEASIBLE')


if __name__ == '__main__':
    unittest.main()
