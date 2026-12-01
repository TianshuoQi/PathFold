"""Adversarial gates for the independently proved final COUNT normalization."""
import copy
import json
from pathlib import Path
from types import SimpleNamespace
import unittest

from selection.verify_bound_count_semantics import (
    Unproved, prove_final_count_normalization, statement_state, unwrap_zero,
    verify_logical,
)
from selection.tests.test_verify_bound_count_semantics import (
    guarded, literal, match_clause, node, prop, rel, statement, verifier, weighted_aggregate,
)


class FinalCountNormalizationTests(unittest.TestCase):
    def fixture(self, count=2, before_filtered=False, after_filtered=True, migrate_alias=False):
        nodes = [node('g', 'Gene')]
        fs = [prop('g', 'degree', 'Gene')] * count
        aggregate = weighted_aggregate(fs, outer_guard=False)
        aggregate['alias'] = 'count'
        test = dict(kind='NOT_EQUALS', type='BOOL', children=[copy.deepcopy(fs[0]), literal(0)])
        before = statement([match_clause(nodes, [], test if before_filtered else None)], aggregate)
        after_aggregate = copy.deepcopy(aggregate)
        if migrate_alias:
            after_aggregate['alias'] = ''
        output = guarded(after_aggregate)
        output['alias'] = 'count'
        after = statement([match_clause(nodes, [], test if after_filtered else None)], output)
        for query in (before, after):
            query['single_queries'][0]['parts'][0]['projection']['names'] = ['count']
        original_nodes = nodes + [node(f'd{i}', 'Disease') for i in range(count)]
        original_rels = [rel(f'r{i}', 'g', f'd{i}', 'R') for i in range(count)]
        original_count = dict(kind='AGGREGATE_FUNCTION', uid='original_count', type='INT64',
                              function='COUNT_STAR', distinct=False, children=[])
        original = statement_state(statement([match_clause(original_nodes, original_rels)], original_count))['graph']
        return before, after, original

    def prove(self, fixture):
        before, after, original = fixture
        v = verifier()
        return prove_final_count_normalization(statement_state(before), statement_state(after), v,
                                                v.canonical_graph(original))

    def test_only_proved_factor_presence_and_zero_guard_changes_are_accepted(self):
        for count in (1, 2):
            for old in (False, True):
                for new in (False, True):
                    for migrate in (False, True):
                        with self.subTest(count=count, old=old, new=new, migrate=migrate):
                            proof = self.prove(self.fixture(count, old, new, migrate))
                            self.assertEqual(proof['status'], 'proved')
                            self.assertEqual(proof['provenance'], 'independent_final_state_equivalence_not_observer_event')
                            self.assertEqual(proof['after']['factor_counts'], {'degree': count})
                            self.assertEqual(proof['after']['empty_input_contract'], 'explicit_zero_guard')

    def test_three_factor_guard_only_preserves_predicates_and_expression_tree(self):
        for filtered in (False, True):
            for migrate in (False, True):
                with self.subTest(filtered=filtered, migrate=migrate):
                    proof = self.prove(self.fixture(3, filtered, filtered, migrate))
                    self.assertEqual(proof['status'], 'proved')
                    self.assertTrue(proof['predicates_unchanged'])
                    self.assertEqual(proof['rule'], 'unchanged_COUNT_expression_and_predicates_exact_empty_zero_guard')
                    self.assertEqual(proof['after']['factor_counts'], {'degree': 3})

    def test_more_than_two_factors_cannot_add_or_remove_presence_predicates(self):
        for old, new in ((False, True), (True, False)):
            with self.subTest(old=old, new=new), self.assertRaisesRegex(Unproved, 'cannot change presence'):
                self.prove(self.fixture(3, old, new))

    def test_three_factor_guard_cannot_reassociate_the_product(self):
        before, after, original = self.fixture(3, False, False)
        projection = after['single_queries'][0]['parts'][0]['projection']
        for expression in (projection['aggregates'][0], projection['expressions'][0]['else'],
                           projection['expressions'][0]['alternatives'][0]['when']['children'][0]):
            product = expression['children'][0]
            left, right = product['children']
            first, second = left['children']
            product['children'] = [first, dict(kind='SCALAR_FUNCTION', type='INT64', function='*',
                                               children=[second, right])]
        with self.assertRaisesRegex(Unproved, 'ordered COUNT operands'):
            self.prove((before, after, original))

    def test_residual_entities_cannot_change_even_if_names_look_similar(self):
        before, after, original = self.fixture()
        after['single_queries'][0]['parts'][0]['reading_clauses'][0]['graphs'][0]['nodes'].append(node('extra', 'Gene'))
        with self.assertRaisesRegex(Unproved, 'bound entity'):
            self.prove((before, after, original))

    def test_arbitrary_presence_or_filter_changes_are_not_accepted(self):
        for what in ('equals_zero', 'not_equals_one', 'other_property', 'greater_than'):
            before, after, original = self.fixture()
            predicate = after['single_queries'][0]['parts'][0]['reading_clauses'][0]['predicate']
            if what == 'equals_zero': predicate['kind'] = 'EQUALS'
            elif what == 'not_equals_one': predicate['children'][1] = literal(1)
            elif what == 'other_property': predicate['children'][0]['property'] = 'unweighted'
            else: predicate['kind'] = 'GREATER_THAN'
            with self.subTest(what=what), self.assertRaises(Unproved):
                self.prove((before, after, original))

    def test_guard_cannot_be_removed_or_test_a_different_expression(self):
        for what in ('remove_guard', 'wrong_test'):
            before, after, original = self.fixture()
            projection = after['single_queries'][0]['parts'][0]['projection']
            if what == 'remove_guard': projection['expressions'][0] = projection['expressions'][0]['else']
            else: projection['expressions'][0]['alternatives'][0]['when']['children'][0]['function'] = 'COUNT_STAR'
            with self.subTest(what=what), self.assertRaises(Unproved):
                self.prove((before, after, original))

    def test_same_formula_cannot_rebind_the_computed_aggregate_uid(self):
        before, after, original = self.fixture()
        projection = after['single_queries'][0]['parts'][0]['projection']
        for expression in (projection['aggregates'][0], projection['expressions'][0]['else'],
                           projection['expressions'][0]['alternatives'][0]['when']['children'][0]):
            expression['uid'] = 'different_aggregate'
        with self.assertRaisesRegex(Unproved, 'aggregate identity'):
            self.prove((before, after, original))

    def test_output_name_and_unrelated_internal_alias_changes_are_rejected(self):
        for what in ('name', 'outer_alias', 'inner_alias'):
            before, after, original = self.fixture()
            projection = after['single_queries'][0]['parts'][0]['projection']
            if what == 'name': projection['names'] = ['different']
            elif what == 'outer_alias': projection['expressions'][0]['alias'] = 'different'
            else:
                for expression in (projection['aggregates'][0], projection['expressions'][0]['else'],
                                   projection['expressions'][0]['alternatives'][0]['when']['children'][0]):
                    expression['alias'] = 'different'
            with self.subTest(what=what), self.assertRaises(Unproved):
                self.prove((before, after, original))

    def test_both_states_still_need_full_original_source_expansion(self):
        before, after, original = self.fixture()
        original['edges'].pop()
        with self.assertRaisesRegex(Unproved, 'not isomorphic'):
            self.prove((before, after, original))

    def test_logical_guard_must_not_collide_with_cached_sum_alias(self):
        path = Path('selection/tests/fixtures/bound_count_two_carriers.json')
        fixture = json.loads(path.read_text())
        state = statement_state(fixture['statement'])
        v = SimpleNamespace(edge_domains={key: {tuple(pair) for pair in pairs}
            for key, pairs in fixture['edge_domains'].items()})
        for move_alias in (False, True):
            plan = copy.deepcopy(fixture['plan'])
            old = plan['expressions'][0]
            wrapper = guarded(old)
            wrapper.update(uid='synthetic_count_zero_guard', alias=old.get('alias', ''))
            plan['expressions'][0] = wrapper
            if move_alias:
                wrapper['else']['alias'] = ''
                wrapper['alternatives'][0]['when']['children'][0]['alias'] = ''
                operator = plan
                while operator['kind'] != 'AGGREGATE':
                    operator = operator['children'][0]
                operator['aggregates'][0]['alias'] = ''
                self.assertEqual(verify_logical(plan, state, v)['status'], 'proved')
            else:
                with self.assertRaisesRegex(Unproved, 'different semantics'):
                    verify_logical(plan, state, v)


if __name__ == '__main__':
    unittest.main()
