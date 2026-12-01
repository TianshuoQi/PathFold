import copy
import unittest

from selection.benchmark import freeze


class FrozenEstimatedSelectionTest(unittest.TestCase):
    def setUp(self):
        self.enum = {'input': {'queries': [{'id': 'Q-params-fixed', 'shared_query_id': 'Q',
            'template_id': 'example', 'cypher': 'RETURN 1 AS count'}]}}
        self.prepared = {'pending_plans': [{'id': 'P', 'query_id': 'Q', 'requires': ['V'],
            'evidence': {'components': [{'job_id': 'J'}]}}],
            'jobs': [{'id': 'J', 'cypher': 'RETURN 2 - 1 AS count'}]}
        self.selection = {'feasible': True, 'selected': ['V'], 'build_order': ['V'],
            'budget_bytes': '100', 'query_plans': [{'query': 'Q', 'plan': 'P'}]}

    def test_shared_decision_preserves_instance_baseline_identity(self):
        policy = freeze(self.selection, self.enum, self.prepared)
        self.assertEqual(policy['queries'][0]['query_id'], 'Q-params-fixed')
        self.assertEqual(policy['queries'][0]['selected']['cypher'], 'RETURN 2 - 1 AS count')
        fallback = copy.deepcopy(self.selection)
        fallback['query_plans'][0]['plan'] = None
        self.assertEqual(freeze(fallback, self.enum, self.prepared)['queries'][0]['selected']['cypher'],
                         'RETURN 1 AS count')

    def test_cross_query_and_unselected_requirements_are_rejected(self):
        selection = copy.deepcopy(self.selection)
        selection['selected'] = []
        with self.assertRaisesRegex(ValueError, 'unselected'):
            freeze(selection, self.enum, self.prepared)
        prepared = copy.deepcopy(self.prepared)
        prepared['pending_plans'][0]['query_id'] = 'different-query'
        with self.assertRaisesRegex(ValueError, 'belong'):
            freeze(self.selection, self.enum, prepared)


if __name__ == '__main__':
    unittest.main()
