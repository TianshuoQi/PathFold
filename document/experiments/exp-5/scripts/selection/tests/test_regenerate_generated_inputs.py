"""Physical variants may grow without losing proved logical Usage witnesses."""
import copy
import unittest

from selection.regenerate_generated_inputs import compare


def prepared():
    return dict(candidate_generation={'complete': True}, queries={'q': {'generation_complete': True}},
        jobs=[{'id': 'j', 'cypher': 'MATCH (x:X) RETURN COUNT(*)'}],
        pending_plans=[dict(id='p', query_id='q', requires=['c'], explicit_views=['c'], dependency_ids=[],
            component_query_ids=['q'], query_use_candidate_ids=['c'], composition='atomic_usage',
            usage_ids=['u'], read_use_count=1,
            evidence={'use_indices': [2], 'components': [{'owner': 'q', 'job_id': 'j'}]})])


class GeneratedVariantArchiveTests(unittest.TestCase):
    def test_additional_physical_variant_keeps_original_logical_witness(self):
        old, new = prepared(), prepared()
        variant = copy.deepcopy(new['pending_plans'][0])
        variant['id'] = 'p-physical'
        variant['evidence']['components'][0]['job_id'] = 'j-physical'
        new['pending_plans'].append(variant)
        new['jobs'].append({'id': 'j-physical', 'cypher': 'MATCH (x:X) WHERE x.c > 0 RETURN SUM(x.c)'})
        result = compare(old, new)
        self.assertEqual(result['status'], 'passed')
        self.assertEqual(result['added_plan_ids'], ['p-physical'])

    def test_plan_id_change_is_allowed_only_with_preserved_logical_read_witness(self):
        old, new = prepared(), prepared()
        new['pending_plans'][0]['id'] = 'new-id'
        self.assertEqual(compare(old, new)['status'], 'passed')
        new['pending_plans'][0]['evidence']['use_indices'] = [3]
        result = compare(old, new)
        self.assertEqual(result['status'], 'failed')
        self.assertTrue(result['removed_logical_witnesses'])

    def test_lost_catalog_and_new_truncation_fail_closed(self):
        old, new = prepared(), prepared()
        new['pending_plans'][0]['requires'] = ['d']
        self.assertEqual(compare(old, new)['status'], 'failed')
        new = prepared()
        new['queries']['q']['truncated'] = True
        self.assertEqual(compare(old, new)['status'], 'failed')


if __name__ == '__main__':
    unittest.main()
