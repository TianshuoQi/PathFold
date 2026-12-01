import copy
import unittest

from myscripts.evaluate_index_candidates import cost_profile_template
from myscripts.select_full_index_pool import select_budgets


def fixture():
    enum = {'input': {'queries': [{'id': 'q', 'executions': [{'count': 100}]}],
                     'history_metadata': {'arrival_summary': {'window_count': 10, 'window_seconds': 1}}},
            'candidates': [{'id': cid, 'definition_key': cid} for cid in ['measured', 'unmeasured']],
            'uses': [{'source': 'q/0/0', 'definitions': ['measured', 'unmeasured']}]}
    profile = cost_profile_template(enum, 'query_only')
    profile.update(context={'id': 'ctx', 'dataset': 'fixture', 'parameter_distribution': 'fixed',
                            'resources': 'model', 'cost_model': 'estimated_seconds'},
                   assumptions={'storage_additive': True, 'independent_additive': False},
                   conflict_policy='Independent namespaced storage', budget_bytes=1)
    def quantity(value, unit):
        return {'value': value, 'unit': unit, 'evidence': 'estimated', 'context_id': 'ctx', 'provenance': 'test complete cost oracle'}
    for cost in profile['candidate_costs'].values():
        cost['storage'] = quantity(1, 'bytes')
    profile['query_costs']['q'] = {'baseline': quantity(10, 'seconds'), 'alternatives': [
        {'id': cid, 'requires': [cid], 'explicit_views': [cid], 'read_use_count': 1,
         'cost': quantity(cost, 'seconds')} for cid, cost in [('measured', 6), ('unmeasured', 1)]]}
    return enum, profile


class FullPoolSelectionTest(unittest.TestCase):
    def test_unmeasured_estimated_winner_not_filtered(self):
        enum, profile = fixture()
        out = select_budgets(enum, profile, enum, [1], max_nodes=100)
        row = out['budgets'][0]['frontier']
        self.assertEqual(row['incumbent']['selected'], ['unmeasured'])
        self.assertEqual(row['coverage']['normalized_candidates'], 2)
        self.assertEqual(row['known_model_bound']['ratio'], '1')
        self.assertEqual(row['global_ratio_lower_bound'], '9/10')
        self.assertFalse(out['full_workload_certified'])  # 0.9 is below 0.95.

    def test_omitted_candidate_rejected_before_optimization(self):
        enum, profile = fixture()
        reduced = copy.deepcopy(enum)
        reduced['candidates'] = reduced['candidates'][:1]
        with self.assertRaisesRegex(ValueError, 'full declared candidate universe'):
            select_budgets(reduced, profile, enum, [1])

    def test_unknown_candidate_not_deleted_or_given_a_zero_cost_plan(self):
        enum, profile = fixture()
        profile['query_costs']['q']['alternatives'].pop()
        out = select_budgets(enum, profile, enum, [1])
        row = out['budgets'][0]['frontier']
        self.assertEqual(row['incumbent']['selected'], ['measured'])
        self.assertEqual(row['coverage']['normalized_candidates'], 2)
        self.assertEqual(row['unresolved']['candidates'], ['unmeasured'])
        self.assertEqual(out['evaluation']['status'], 'needs_cost_data')
        self.assertFalse(row['unknown_costs_filled_with_zero'])

    def test_unknown_space_blocks_instead_of_reducing_problem(self):
        enum, profile = fixture()
        profile['candidate_costs']['unmeasured']['storage']['value'] = None
        out = select_budgets(enum, profile, enum, [1])
        self.assertEqual(out['status'], 'needs_cost_or_feasibility_contract')
        self.assertEqual(out['candidate_ids'], ['measured', 'unmeasured'])
        self.assertEqual(out['budgets'], [])


if __name__ == '__main__':
    unittest.main()
