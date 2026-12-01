"""New physical definitions must earn their own source execution certificate."""
import copy
import hashlib
import unittest

from myscripts.index_candidate_refinements import assign_candidate_ids, refine_candidates


def candidate(definition, source='MATCH(n:Thing) RETURN n AS key_0,COUNT(*) AS value_0'):
    return {'id': 'I-' + hashlib.sha256(definition.encode()).hexdigest()[:16],
            'definition_key': definition, 'source_query': source,
            'validation': {'source_binding': 'passed',
                           'semantic_proof': 'rule_checked_under_declared_contracts'}}


class RefinementAdmissionTests(unittest.TestCase):
    def setUp(self):
        self.base = candidate('base')
        self.new = candidate('refined')
        self.input = {'input': {'queries': []}, 'candidates': [self.base], 'uses': [
            {'candidate_ids': [self.base['id']], 'definitions': ['base'], 'source': 'q/0/0'}]}

    def append(self, enumeration):
        output = copy.deepcopy(enumeration)
        output['candidates'].append(copy.deepcopy(self.new))
        output['uses'].append({'candidate_ids': [self.new['id']],
                               'definitions': [self.new['definition_key']], 'source': 'q/0/1'})
        return output

    def test_pending_definitions_never_inherit_parent_binding_or_selectable_uses(self):
        output = refine_candidates(self.input, passes=[self.append])
        self.assertEqual(output['candidates'][1]['validation']['source_binding'], 'pending')
        self.assertEqual(output['uses'], self.input['uses'])
        self.assertEqual(output['physical_refinement']['withheld_usage_count'], 1)
        self.assertEqual(self.new['validation']['source_binding'], 'passed')

    def test_passed_and_failed_new_sources_are_separate_from_original_evidence(self):
        for status, expected_uses in [('passed', 2), ('failed', 1)]:
            with self.subTest(status=status):
                output = refine_candidates(self.input, passes=[self.append], validator=lambda enum, new: {
                    self.new['id']: {'source_binding': status, 'status': 'test_validator'}})
                self.assertEqual(len(output['uses']), expected_uses)
                self.assertEqual(output['candidates'][0], self.base)
                self.assertEqual(output['candidates'][1]['validation']['execution_equivalence'],
                                 'not_checked_per_candidate')

    def test_refinement_cannot_redefine_original_candidate(self):
        def invalid(enumeration):
            result = copy.deepcopy(enumeration)
            result['candidates'][0]['source_query'] = 'RETURN 123'
            return result
        with self.assertRaisesRegex(ValueError, 'changed or removed'):
            refine_candidates(self.input, passes=[invalid])

    def test_runtime_parameters_and_mutating_sources_are_rejected(self):
        for source in ('MATCH(n:Thing) WHERE n.id=$id RETURN n',
                       'MATCH(n:Thing) SET n.n=1 RETURN n'):
            with self.subTest(source=source):
                self.new['source_query'] = source
                with self.assertRaises(ValueError):
                    refine_candidates(self.input, passes=[self.append])

    def test_generated_ids_are_derived_from_definitions(self):
        self.new['id'] = 'arbitrary-name'
        with self.assertRaisesRegex(ValueError, 'does not match'):
            refine_candidates(self.input, passes=[self.append])
        result = assign_candidate_ids({'candidates': [self.base],
                                       'uses': [{'definitions': ['base']}]})
        self.assertEqual(result['uses'][0]['candidate_ids'], [self.base['id']])


if __name__ == '__main__':
    unittest.main()
