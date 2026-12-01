"""Native COUNT trace integration preserves observed and independent evidence."""
import copy
import unittest

from selection.lsqb_count_semantics import NativeVerifier, prove
from selection.verify_bound_count_semantics import Unproved
from selection.tests import test_final_count_normalization as normalization_fixture
from selection.tests.test_verify_bound_count_semantics import (
    match_clause, node, prop, rel, statement, verifier, weighted_aggregate,
)


class NativeFinalCountNormalizationTest(unittest.TestCase):
    def fixture(self, count=2):
        before_final, after_final, _ = normalization_fixture.FinalCountNormalizationTests().fixture(
            count=count, before_filtered=False, after_filtered=True, migrate_alias=True)
        original = statement([match_clause(
            [node('g', 'Gene')] + [node(f'd{i}', 'Disease') for i in range(count)],
            [rel(f'r{i}', 'g', f'd{i}', 'R') for i in range(count)])],
            dict(kind='AGGREGATE_FUNCTION', uid='original_count', type='INT64',
                 function='COUNT_STAR', distinct=False, children=[]))
        steps, previous = [], original
        for occurrence in range(count):
            if occurrence == count - 1:
                after = before_final
            else:
                aggregate = weighted_aggregate(
                    [prop('g', 'degree', 'Gene')] * (occurrence + 1), outer_guard=False)
                aggregate['alias'] = 'count'
                after = statement([match_clause(
                    [node('g', 'Gene')] + [node(f'd{i}', 'Disease')
                        for i in range(occurrence + 1, count)],
                    [rel(f'r{i}', 'g', f'd{i}', 'R')
                        for i in range(occurrence + 1, count)])], aggregate)
                after['single_queries'][0]['parts'][0]['projection']['names'] = ['count']
            steps.append(dict(before=previous, after=after,
                index=dict(name='degree', source_pattern=dict(relationships=[
                    dict(matched_query_uid=f'r{occurrence}')]))))
            previous = after
        row = dict(planned=True, output_contract_preserved=True,
            catalog_candidate_ids=['degree'],
            baseline_bound_rewrite_trace=dict(version=1, before=copy.deepcopy(original)),
            bound_rewrite_trace=dict(version=1, before=copy.deepcopy(original),
                after=after_final, steps=steps),
            # This control proves bound semantics only. The physical checker
            # must remain separate and fail closed for unsupported operators.
            structured_logical_plan=dict(kind='UNSUPPORTED_TEST_CONTROL'))
        checked = verifier()
        schema = dict(schema=dict(edge_types=[dict(type_name=name,
            vertex_type_pair_relations=[dict(source_vertex=a, destination_vertex=b)
                                       for a, b in sorted(domains)])
            for name, domains in checked.edge_domains.items()]))
        return row, NativeVerifier(checked.catalog, schema)

    def test_independent_final_normalization_is_not_an_observer_event(self):
        for count in (1, 2):
            with self.subTest(count=count):
                row, checked = self.fixture(count)
                proof = prove(row, checked)
                self.assertEqual(proof['status'], 'bound_semantics_proved')
                self.assertEqual(len(proof['steps']), count)
                self.assertTrue(proof['observed_index_step_chain_complete'])
                self.assertFalse(proof['final_state_observed_in_last_index_step'])
                self.assertEqual(proof['independently_proved_final_normalization']['provenance'],
                                 'independent_final_state_equivalence_not_observer_event')
                self.assertEqual(proof['final']['factor_counts'], {'degree': count})
                self.assertEqual(proof['physical_plan']['status'], 'not_proved')

    def test_unchanged_final_state_keeps_the_exact_observed_path(self):
        row, checked = self.fixture()
        row['bound_rewrite_trace']['after'] = copy.deepcopy(row['bound_rewrite_trace']['steps'][-1]['after'])
        proof = prove(row, checked)
        self.assertTrue(proof['final_state_observed_in_last_index_step'])
        self.assertIsNone(proof['independently_proved_final_normalization'])

    def test_missing_index_step_is_not_repaired_by_final_normalization(self):
        row, checked = self.fixture()
        row['bound_rewrite_trace']['steps'] = []
        with self.assertRaisesRegex(Unproved, 'global SUM'):
            prove(row, checked)

    def test_nonpresence_filter_and_discontinuous_step_still_fail(self):
        for mode in ('unweighted_filter', 'step_gap', 'reused_relationship'):
            row, checked = self.fixture()
            trace = row['bound_rewrite_trace']
            if mode == 'unweighted_filter':
                predicate = trace['after']['single_queries'][0]['parts'][0]['reading_clauses'][0]['predicate']
                predicate['children'][0]['property'] = 'not_a_count_factor'
            elif mode == 'step_gap':
                trace['steps'][0]['before'] = copy.deepcopy(trace['steps'][0]['after'])
            else:
                trace['steps'][1]['index']['source_pattern']['relationships'][0]['matched_query_uid'] = 'r0'
            with self.subTest(mode=mode), self.assertRaises(Unproved):
                prove(row, checked)


if __name__ == '__main__':
    unittest.main()
