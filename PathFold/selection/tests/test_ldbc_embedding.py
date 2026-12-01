import itertools
import unittest
from fractions import Fraction as F

from selection.ldbc_embedding import manual_patterns, minimum_cover
from selection.optimizer import _Problem


class EmbeddingAuditTests(unittest.TestCase):
    def test_shared_dependencies_and_joint_plans_match_exhaustive_space(self):
        p = {'budget_bytes': 100, 'candidates': [
            {'id': 'a', 'size_bytes': 3}, {'id': 'b', 'size_bytes': 2, 'requires': ['a']},
            {'id': 'c', 'size_bytes': 6}], 'queries': [
            {'id': 'q', 'baseline_cost': 10, 'plans': [
                {'id': 'b', 'requires': ['b'], 'cost': 2},
                {'id': 'c', 'requires': ['c'], 'cost': 1}]},
            {'id': 'r', 'baseline_cost': 10, 'plans': [
                {'id': 'ab', 'requires': ['a', 'b'], 'cost': 1}]}]}
        model = _Problem(p)
        for q, r in itertools.product((1, 2, 10), repeat=2):
            targets = {'q': str(q), 'r': str(r)}
            feasible = []
            for mask in range(1 << model.n):
                d = model.details(mask)
                if d['feasible'] and all(F(x['cost']) <= F(targets[x['query']]) for x in d['query_plans']):
                    feasible.append(model.size(mask))
            actual = minimum_cover(model, targets)
            self.assertEqual(F(actual['minimum_automatic_bytes']), min(feasible))
            self.assertEqual(actual['strict_smaller_storage_status'], 'INFEASIBLE')

    def test_threshold_failure_and_manual_pattern_compression(self):
        p = {'budget_bytes': 10, 'candidates': [
            {'id': 'a', 'size_bytes': 3}, {'id': 'unused', 'size_bytes': 4}],
            'queries': [{'id': 'q', 'baseline_cost': 10,
                         'plans': [{'id': 'p', 'requires': ['a'], 'cost': 2}]}]}
        m, groups, count = manual_patterns(p)
        self.assertEqual(count, 4)
        self.assertEqual(len(groups), 2)
        self.assertEqual(sorted(g['minimum_manual_bytes'] for g in groups.values()), [0, 3])
        self.assertEqual(minimum_cover(m, {'q': '1'})['status'], 'INFEASIBLE')

    def test_conflicting_plans_cannot_jointly_cover_queries(self):
        p = {'budget_bytes': 10, 'candidates': [{'id': x, 'size_bytes': 1} for x in 'ab'],
             'conflicts': [['a', 'b']], 'queries': [
                 {'id': x, 'baseline_cost': 10,
                  'plans': [{'id': x, 'requires': [x], 'cost': 1}]} for x in 'ab']}
        self.assertEqual(minimum_cover(_Problem(p), {'a': '1', 'b': '1'})['status'], 'INFEASIBLE')
