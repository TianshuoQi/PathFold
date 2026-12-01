"""The development adapter must never feed observed costs into selection."""
import copy
import unittest

from selection.hetionet_generated_validation import compare_model, runtime_implicit_comparison


class IndependentValidationTests(unittest.TestCase):
    def setUp(self):
        self.problem = {'queries': [{'id': 'q', 'baseline_cost': 100, 'plans': [
            {'id': 'generated', 'requires': ['i'], 'cost': 10},
            {'id': 'unavailable', 'requires': ['j'], 'cost': 1}]}]}

    def observed(self, cost, baseline=100):
        return {(('i',), 'q'): {'cost': cost, 'baseline_cost': baseline,
            'used_candidates': ['i'], 'semantic_status': 'bound_semantics_proved',
            'evidence': 'fixture-evidence', 'index_rewrite_search': {'complete': True}}}

    def test_both_directions_and_no_model_mutation(self):
        before = copy.deepcopy(self.problem)
        for value, status in [(20, 'implicit_more_expensive'), (5, 'implicit_cheaper'), (10, 'equal')]:
            result = compare_model(self.problem, self.observed(value))
            self.assertEqual(result['rows'][0]['status'], status)
            self.assertEqual(result['rows'][0]['generated_model_cost'], '10')
            self.assertEqual(result['rows'][0]['generated_minimum_plan_ids'], ['generated'])
            self.assertFalse(result['selection_model_modified'])
        self.assertEqual(self.problem, before)

    def test_baseline_change_is_distinct(self):
        result = compare_model(self.problem, self.observed(10, baseline=101))
        self.assertEqual(result['rows'][0]['status'], 'baseline_cost_changed')
        self.assertEqual(result['status'], 'cost_differences_require_diagnosis')

    def test_metadata_runtime_error_is_separate(self):
        execution = {'model': 'execution-work-v2', 'unit': 'estimated_execution_work',
            'stage': 'execution_preparation', 'supported': True, 'work': 12,
            'calibrated_to_time': False}
        measured = {'queries': {'display': {'model_query_id': 'q', 'execution_cost': execution,
                                         'logical_plan_stage': 'execution_preparation'}}}
        result = runtime_implicit_comparison(self.observed(11), ['i'], measured)
        self.assertFalse(result['all_costs_equal'])
        self.assertEqual(result['rows'][0]['delta'], 1)
        self.assertEqual(result['rows'][0]['implicit_metadata_cost'], 11)
        self.assertFalse(result['model_modified'])


if __name__ == '__main__':
    unittest.main()
