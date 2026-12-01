import copy
import tempfile
import unittest
from pathlib import Path

from selection.hetionet_cost_engine_revision import (inherit_candidate_storage,
    priced_problem, validate_previous, verify_hashes)
from selection.hetionet_implicit_campaign import file_hash
from selection.select import digest, save


class EngineRevisionTests(unittest.TestCase):
    def setUp(self):
        self.original = {'candidates': [{'id': 'a', 'size_bytes': 10, 'build_cost': 0}],
            'queries': [{'id': 'q', 'baseline_cost': 100,
                         'plans': [{'id': 'p', 'requires': ['a'], 'cost': 50}]}],
            'model_provenance': {'source': 'original'}, 'cost_coverage': {}}
        self.previous = copy.deepcopy(self.original)
        self.previous['candidates'][0]['size_bytes'] = 20
        self.previous['queries'][0]['baseline_cost'] = 777
        self.previous['queries'][0]['plans'][0]['cost'] = 999
        self.previous['queries'][0]['plans'].append({'id': 'old-witness', 'requires': ['a'], 'cost': 1})
        self.previous['model_provenance'] = {'old_engine': True}
        self.builds = {'a': {'commands': ['CREATE TABLE a;']}}

    def test_inherits_only_size_not_old_costs_witness_or_provenance(self):
        got = inherit_candidate_storage(self.original, self.previous, self.builds)
        expected = copy.deepcopy(self.original)
        expected['candidates'][0]['size_bytes'] = 20
        self.assertEqual(got, expected)
        self.assertEqual(self.original['candidates'][0]['size_bytes'], 10)

    def test_missing_or_extra_candidates_rejected(self):
        for changed in ([], self.previous['candidates'] + [{'id': 'b', 'size_bytes': 1}]):
            prior = {**self.previous, 'candidates': changed}
            with self.subTest(changed=changed), self.assertRaisesRegex(ValueError, 'identities'):
                inherit_candidate_storage(self.original, prior, self.builds)

    def test_duplicate_candidate_identity_rejected(self):
        prior = {**self.previous, 'candidates': self.previous['candidates'] * 2}
        with self.assertRaisesRegex(ValueError, 'identities'):
            inherit_candidate_storage(self.original, prior, self.builds)

    def test_build_candidate_identity_rejected(self):
        with self.assertRaisesRegex(ValueError, 'identities'):
            inherit_candidate_storage(self.original, self.previous, {'b': {}})

    def test_nonstorage_candidate_attribute_rejected(self):
        prior = copy.deepcopy(self.previous)
        prior['candidates'][0]['build_cost'] = 9
        with self.assertRaisesRegex(ValueError, 'other than storage'):
            inherit_candidate_storage(self.original, prior, self.builds)

    def test_invalid_storage_prices_rejected(self):
        for value in (0, -1, '1/2'):
            prior = copy.deepcopy(self.previous)
            prior['candidates'][0]['size_bytes'] = value
            with self.subTest(value=value), self.assertRaisesRegex(ValueError, 'positive integer'):
                inherit_candidate_storage(self.original, prior, self.builds)

    def test_all_published_costs_come_from_new_compile_results(self):
        with tempfile.TemporaryDirectory() as directory:
            manifest = Path(directory) / 'manifest.json'
            save(manifest, {'engine': 'new'})
            inherited = inherit_candidate_storage(self.original, self.previous, self.builds)
            result = priced_problem(inherited, {(('a',), 'q'): {'cost': 23, 'evidence': 'new-engine-catalog'}},
                {'q': {'cost': 45}}, Path(directory) / 'engine-revision.json', manifest)
            self.assertEqual(result['queries'][0]['baseline_cost'], 45)
            self.assertEqual(result['queries'][0]['plans'][0]['cost'], 23)
            self.assertEqual(len(result['queries'][0]['plans']), 1)
            self.assertEqual(result['candidates'][0]['size_bytes'], 20)
            self.assertEqual(result['model_provenance']['storage'],
                             'previous_certified_storage_revision_candidate_prices')
            self.assertFalse(result['model_provenance']['previous_plan_costs_inherited'])

    def previous_fixture(self, directory):
        source, previous = Path(directory) / 'source', Path(directory) / 'previous'
        files = ('plans/native-enumeration.json', 'plans/native-builds.json',
                 'plans/prepared.json', 'metadata-reserve/problem.json', 'workload.json',
                 'prepare/schema.yaml', 'prepare/statistics.json', 'catalog/schema.yaml',
                 'catalog/statistics.json')
        for relative in files:
            save(source / relative, {})
        (source / 'prepare/schema.yaml').write_text('name: source\n')
        (source / 'catalog/schema.yaml').write_text('name: catalog\n')
        save(source / 'metadata-reserve/problem.json', self.original)
        save(source / 'plans/native-builds.json', self.builds)
        save(previous / 'manifest.json', {'source': str(source),
            'source_sha256': {str(source / relative): file_hash(source / relative) for relative in files}})
        save(previous / 'estimated/problem.json', self.previous)
        save(previous / 'selection-rounds/0/problem.json', self.previous)
        alignment = previous / 'selection-rounds/0/production-alignment.json'
        save(alignment, {'status': 'passed', 'regressions': []})
        save(previous / 'final-selection.json', {'status': 'passed',
            'all_selected_query_scores_equal_model_costs': True, 'method_budget_cases': 20,
            'problem': str(previous / 'selection-rounds/0/problem.json'),
            'problem_sha256': digest(self.previous), 'production_alignment': str(alignment)})
        save(previous / 'storage-revision.json', {'status': 'passed',
            'queries_and_plan_costs_unchanged': True, 'latencies_used_for_selection': False,
            'files_sha256': {}, 'revised_problem_sha256': digest(self.previous),
            'candidate_prices': {'a': {'revised_size_bytes': 20}}})
        return source, previous

    def test_previous_evidence_validates_and_later_change_is_rejected(self):
        with tempfile.TemporaryDirectory() as directory:
            source, previous = self.previous_fixture(directory)
            got, evidence = validate_previous(source, previous)
            self.assertEqual(got['queries'], self.original['queries'])
            verify_hashes(evidence['files_sha256'])
            save(previous / 'final-selection.json', {'tampered': True})
            with self.assertRaisesRegex(ValueError, 'input changed'):
                verify_hashes(evidence['files_sha256'])

    def test_original_native_definition_changed_rejected(self):
        with tempfile.TemporaryDirectory() as directory:
            source, previous = self.previous_fixture(directory)
            save(source / 'plans/native-builds.json', {'a': {'commands': ['OTHER DEFINITION;']}})
            with self.assertRaisesRegex(ValueError, 'definitions/source identity differs'):
                validate_previous(source, previous)

    def test_previous_final_hash_change_rejected(self):
        with tempfile.TemporaryDirectory() as directory:
            source, previous = self.previous_fixture(directory)
            save(previous / 'selection-rounds/0/problem.json', self.original)
            with self.assertRaisesRegex(ValueError, 'final problem hash differs'):
                validate_previous(source, previous)

    def test_previous_storage_provenance_mismatch_rejected(self):
        with tempfile.TemporaryDirectory() as directory:
            source, previous = self.previous_fixture(directory)
            save(previous / 'estimated/problem.json', self.original)
            with self.assertRaisesRegex(ValueError, 'recorded storage revision'):
                validate_previous(source, previous)


if __name__ == '__main__':
    unittest.main()
