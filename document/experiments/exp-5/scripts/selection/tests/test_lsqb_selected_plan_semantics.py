"""Reject semantic changes while adapting generated COUNT witness spelling."""
import copy
import unittest

from selection.lsqb_selected_plan_semantics import generated_count_state
from selection.verify_bound_count_semantics import Unproved
from selection.tests.test_verify_bound_count_semantics import (
    literal, make_state, match_clause, node, prop, rel, statement, verifier,
    weighted_aggregate,
)


class GeneratedCountSemanticCounterexamples(unittest.TestCase):
    def example(self):
        value = prop('g', 'degree', 'Gene')
        predicate = dict(kind='GREATER_THAN', function='GREATER_THAN', type='BOOL',
                         children=[value, literal(0)])
        expression = weighted_aggregate([value])
        bound = statement([match_clause([node('g', 'Gene')], [], predicate)], expression)
        projection = bound['single_queries'][0]['parts'][0]['projection']
        projection['aggregates'].append(copy.deepcopy(projection['aggregates'][0]))
        original = make_state([node('g', 'Gene'), node('d', 'Disease')], [rel('r', 'g', 'd', 'R')])['graph']
        return bound, original

    def prove(self, bound, original):
        state, changes = generated_count_state(bound)
        checker = verifier()
        return checker.prove_state(state, checker.canonical_graph(original)), changes

    def test_real_count_positive_filter_and_duplicate_registration(self):
        bound, original = self.example()
        before = copy.deepcopy(bound)
        proof, changes = self.prove(bound, original)
        self.assertEqual(proof['factor_counts'], {'degree': 1})
        self.assertEqual(len(changes), 2)
        self.assertEqual(bound, before)

    def test_same_uid_different_expression_is_not_duplicate(self):
        bound, original = self.example()
        duplicate = bound['single_queries'][0]['parts'][0]['projection']['aggregates'][1]
        duplicate['children'][0]['property'] = 'another_count'
        with self.assertRaisesRegex(Unproved, 'different registered expressions'):
            self.prove(bound, original)

    def test_distinct_aggregate_bindings_are_not_merged(self):
        bound, original = self.example()
        bound['single_queries'][0]['parts'][0]['projection']['aggregates'][1]['uid'] = 'different_sum'
        with self.assertRaisesRegex(Unproved, 'Expected one COUNT output'):
            self.prove(bound, original)

    def test_filter_of_other_property_is_not_nonnegative_count(self):
        bound, original = self.example()
        predicate = bound['single_queries'][0]['parts'][0]['reading_clauses'][0]['predicate']
        predicate['children'][0]['property'] = 'unrelated_signed_property'
        with self.assertRaisesRegex(Unproved, 'weighted count owner'):
            self.prove(bound, original)

    def test_negative_values_or_different_threshold_are_not_presence(self):
        for alteration in ('reverse', 'threshold'):
            bound, original = self.example()
            predicate = bound['single_queries'][0]['parts'][0]['reading_clauses'][0]['predicate']
            if alteration == 'reverse':
                predicate['children'].reverse()
            else:
                predicate['children'][1] = literal(1)
            with self.subTest(alteration=alteration), self.assertRaisesRegex(Unproved, 'count property > 0'):
                self.prove(bound, original)

    def test_case_null_guard_cannot_return_a_different_sum(self):
        bound, original = self.example()
        expression = bound['single_queries'][0]['parts'][0]['projection']['expressions'][0]
        expression['alternatives'][0]['when']['children'][0]['children'][0]['property'] = 'other_count'
        with self.assertRaisesRegex(Unproved, 'different bound expressions'):
            self.prove(bound, original)


if __name__ == '__main__':
    unittest.main()
