import copy
import unittest

from selection.ldbc_subset_audit import query_embedding_checks


def problem(cost):
    return {'cost_unit': 'estimated_row_work', 'candidates': [{'id': 'same-view'}],
            'queries': [{'id': 'q', 'frequency': '1/3', 'baseline_cost': 100,
                         'plans': [{'id': 'p', 'cost': cost, 'requires': ['same-view']}]}]}


class SubsetAuditTests(unittest.TestCase):
    def test_candidate_presence_does_not_imply_manual_plan_inclusion(self):
        row, = query_embedding_checks(problem(90), problem(20))
        self.assertTrue(row['cost_embedding_gap'])
        self.assertEqual(row['automatic_optimistic_cost'], '90')

    def test_all_automatic_plans_are_considered_without_space_restriction(self):
        automatic = problem(90)
        automatic['queries'][0]['plans'].append(
            {'id': 'another', 'cost': 10, 'requires': ['huge-view']})
        automatic['candidates'].append({'id': 'huge-view', 'size_bytes': 10**30})
        row, = query_embedding_checks(automatic, problem(20))
        self.assertFalse(row['cost_embedding_gap'])
        self.assertEqual(row['automatic_best_plan_ids'], ['another'])

    def test_baseline_is_available_when_materialization_is_worse(self):
        row, = query_embedding_checks(problem(120), problem(110))
        self.assertFalse(row['manual_improves_baseline'])
        self.assertFalse(row['cost_embedding_gap'])
        self.assertEqual(row['manual_best_cost'], '100')

    def test_different_baselines_or_frequencies_cannot_be_compared(self):
        for key in ('frequency', 'baseline_cost'):
            manual = copy.deepcopy(problem(20))
            manual['queries'][0][key] = 999
            with self.assertRaisesRegex(ValueError, 'different baselines or frequencies'):
                query_embedding_checks(problem(90), manual)


if __name__ == '__main__':
    unittest.main()
