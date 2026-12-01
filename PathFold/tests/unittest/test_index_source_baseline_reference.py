"""Artifact-only tests: no database or engine subprocess is opened."""
import copy
import json
import os
from pathlib import Path
import tempfile
import unittest

from myscripts.index_runtime_batches import INDEX_REWRITE_POLICY, fingerprint, dump, register_timeout_retry_policy
from myscripts.index_source_baseline_reference import SourceBaselineReference, file_hash


class SourceBaselineReferenceTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.source, self.target = self.root / 'source', self.root / 'target'
        self.source.mkdir(); self.target.mkdir()
        self.database = self.root / 'original-db'
        self.engine, self.dataset = 'a' * 64, 'b' * 64
        self.policy = register_timeout_retry_policy(self.source, 45, 300)
        self.session = {'database': str(self.database), 'dataset': self.dataset, 'engine': self.engine,
                        'runs': 3, 'max_rows': 100000, 'query_batch_size': 8,
                        'index_rewrite_policy': INDEX_REWRITE_POLICY}
        resources = fingerprint([os.uname().nodename, 1, 3, 8, INDEX_REWRITE_POLICY])
        self.context = {'id': 'source-context', 'physical_access_context': 'native',
                        'fingerprints': {'dataset': self.dataset, 'engine': self.engine,
                                         'resources': fingerprint([resources, self.policy])}}
        dump(self.source / 'collection-session.json', self.session)
        dump(self.source / 'cost-profile.json', {'context': self.context})
        dump(self.source / 'evaluation.json', {'context': self.context, 'status': 'ready'})
        dump(self.source / 'runtime-report.json', {'collection': {'changes_original_database': False}})
        self.query = {'id': 'q-params-1', 'cypher': 'RETURN 1 AS one', 'ordered': False}

    def reference(self, **overrides):
        settings = {'runs': 3, 'warmup': 1, 'retry_policy': self.policy, **overrides}
        return SourceBaselineReference(self.source, self.target, database=self.database,
            dataset=self.dataset, engine=self.engine, query_batch_size=8,
            max_rows=100000, timeout=45, **settings)

    def evidence(self, *, timeout=False, prefix='baseline-', runner_id=None):
        query = {**self.query, 'id': runner_id or self.query['id']}
        runs, warmup = self.session['runs'], self.session.get('warmup', 1)
        job = {'database': str(self.database), 'queries': [query], 'commands': [], 'runs': runs,
               'warmup': warmup, 'max_rows': 100000, 'index_rewrite_policy': INDEX_REWRITE_POLICY}
        samples = [{'phase': phase, 'elapsed_ms': 1, 'ok': True, 'row_count': 1,
                    'result_sha256': 'c' * 64, 'schema_sha256': 'd' * 64}
                   for phase in ['warmup'] * warmup + ['timed'] * runs]
        raw = {'complete': not timeout, 'process_status': 'timeout' if timeout else 0,
               'queries': [{'id': query['id'], 'ok': not timeout, 'columns': ['one'], 'types': [1],
                            'samples': [] if timeout else samples}]}
        stem = prefix + self.query['id']
        dump(self.source / (stem + '-input.json'), job)
        dump(self.source / (stem + '-output.json'), raw)
        dump(self.source / (stem + '-checkpoint.json'), {
            'key': fingerprint([job, 45, fingerprint(self.session), self.engine]), 'result': raw})
        return stem, job, raw

    def retry_evidence(self, *, still_timeout=False):
        stem, job, raw = self.evidence(timeout=True)
        retry = self.source / 'retries'; retry.mkdir()
        dump(retry / (stem + '-initial-failure.json'), raw)
        _, _, successful = self.evidence(timeout=still_timeout)
        # Restore the immutable first failure after creating a final-result fixture.
        self.evidence(timeout=True)
        context = fingerprint({'parent_cache_context': fingerprint(self.session),
            'initial_timeout_seconds': 45, 'retry_timeout_seconds': 300,
            'retry_policy_sha256': fingerprint(self.policy)})
        dump(retry / (stem + '-input.json'), job)
        dump(retry / (stem + '-output.json'), successful)
        dump(retry / (stem + '-checkpoint.json'), {
            'key': fingerprint([job, 300, context, self.engine]), 'result': successful})
        provenance = {'policy': self.policy['policy'], 'policy_sha256': fingerprint(self.policy),
            'attempt': 1, 'initial_timeout_seconds': 45, 'retry_timeout_seconds': 300,
            'initial_process_status': 'timeout', 'initial_evidence': str(retry / (stem + '-initial-failure.json')),
            'retry_checkpoint': str(retry / (stem + '-checkpoint.json'))}
        final = copy.deepcopy(successful)
        final['retry_provenance'] = provenance
        final['queries'][0]['retry_provenance'] = provenance
        dump(retry / (stem + '-retry-result.json'), final)
        return stem

    def test_training_reference_reuses_only_original_read_and_remaps_only_id(self):
        stem, _, _ = self.evidence()
        before = {p.name: p.read_bytes() for p in self.source.iterdir() if p.is_file()}
        result = self.reference().lookup(self.query['id'], {**self.query, 'id': 'baseline'})
        self.assertEqual(result['queries'][0]['id'], 'baseline')
        self.assertEqual(result['queries'][0]['columns'], ['one'])
        self.assertEqual(result['source_baseline_reference']['source_query_id'], self.query['id'])
        self.assertEqual(before, {p.name: p.read_bytes() for p in self.source.iterdir() if p.is_file()})
        self.assertFalse((self.target / (stem + '-checkpoint.json')).exists())

    def test_missing_reference_falls_back_without_importing_catalog_measurements(self):
        self.evidence(prefix='measure-')
        self.evidence(prefix='control-')
        self.assertIsNone(self.reference().lookup(self.query['id'], self.query))
        manifest = json.loads((self.target / 'source-baseline-reference.json').read_text())
        self.assertEqual(manifest['queries'][self.query['id']]['status'], 'missing_reference')

    def test_unknown_retry_stays_unknown_and_successful_retry_keeps_all_evidence(self):
        self.retry_evidence()
        result = self.reference().lookup(self.query['id'], self.query)
        self.assertTrue(result['complete'])
        self.assertEqual(result['retry_provenance']['attempt'], 1)
        files = result['source_baseline_reference']['files']
        self.assertEqual(len(files), 8)
        self.assertTrue(any(name.endswith('-initial-failure.json') for name in files))

    def test_still_timed_out_reference_is_not_priced_as_success(self):
        self.retry_evidence(still_timeout=True)
        self.assertIsNone(self.reference().lookup(self.query['id'], self.query))

    def test_query_ordering_and_export_changes_are_rejected(self):
        self.evidence()
        for patch in ({'cypher': 'RETURN 2 AS one'}, {'ordered': True}, {'export_rows': True}):
            with self.subTest(patch=patch), self.assertRaises(ValueError):
                self.reference().lookup(self.query['id'], {**self.query, **patch})

    def test_checkpoint_and_retry_provenance_tampering_are_rejected(self):
        stem = self.retry_evidence()
        final_path = self.source / 'retries' / (stem + '-retry-result.json')
        final = json.loads(final_path.read_text()); final['retry_provenance']['attempt'] = 2
        dump(final_path, final)
        with self.assertRaisesRegex(ValueError, 'provenance'):
            self.reference().lookup(self.query['id'], self.query)

    def test_changed_reference_identity_or_evidence_rejects_resume(self):
        stem, job, raw = self.evidence()
        self.reference().lookup(self.query['id'], self.query)
        raw['queries'][0]['samples'][0]['elapsed_ms'] = 2
        dump(self.source / (stem + '-output.json'), raw)
        dump(self.source / (stem + '-checkpoint.json'), {
            'key': fingerprint([job, 45, fingerprint(self.session), self.engine]), 'result': raw})
        with self.assertRaisesRegex(ValueError, 'changed since previous use'):
            self.reference().lookup(self.query['id'], self.query)

    def test_final_reference_verification_detects_late_source_changes(self):
        stem, _, _ = self.evidence()
        reference = self.reference()
        reference.lookup(self.query['id'], self.query)
        path = self.source / (stem + '-output.json')
        path.write_text(path.read_text() + '\n')
        with self.assertRaisesRegex(ValueError, 'changed during collection'):
            reference.verify(full=True)

    def test_original_job_settings_cannot_be_substituted_with_a_matching_new_checkpoint(self):
        stem, job, raw = self.evidence()
        for field, value in (('database', '/different-database'), ('runs', 4), ('warmup', 0),
                             ('max_rows', 9), ('commands', ['RETURN 2']), ('index_rewrite_policy', 'implicit')):
            altered = {**job, field: value}
            dump(self.source / (stem + '-input.json'), altered)
            dump(self.source / (stem + '-checkpoint.json'), {
                'key': fingerprint([altered, 45, fingerprint(self.session), self.engine]), 'result': raw})
            with self.subTest(field=field), self.assertRaisesRegex(ValueError, 'job settings differ'):
                self.reference().lookup(self.query['id'], self.query)

    def test_missing_or_unstable_timed_samples_are_rejected(self):
        stem, job, original = self.evidence()
        for change in ('missing', 'unstable'):
            raw = copy.deepcopy(original)
            if change == 'missing':
                raw['queries'][0]['samples'].pop()
            else:
                raw['queries'][0]['samples'][1]['result_sha256'] = 'e' * 64
            dump(self.source / (stem + '-output.json'), raw)
            dump(self.source / (stem + '-checkpoint.json'), {
                'key': fingerprint([job, 45, fingerprint(self.session), self.engine]), 'result': raw})
            with self.subTest(change=change), self.assertRaises(ValueError):
                self.reference().lookup(self.query['id'], self.query)

    def test_engine_dataset_resources_and_retry_contract_are_checked(self):
        for field in ('engine', 'dataset', 'resources'):
            original = copy.deepcopy(self.context)
            self.context['fingerprints'][field] = 'changed'
            dump(self.source / 'cost-profile.json', {'context': self.context})
            dump(self.source / 'evaluation.json', {'context': self.context})
            with self.subTest(field=field), self.assertRaises(ValueError):
                self.reference()
            self.context = original
        dump(self.source / 'cost-profile.json', {'context': self.context})
        dump(self.source / 'evaluation.json', {'context': self.context})
        dump(self.source / 'retry-policy.json', {**self.policy, 'retry_timeout_seconds': 301})
        with self.assertRaisesRegex(ValueError, 'retry policy'):
            self.reference()

    def test_deployment_reference_requires_completed_certificate_and_original_namespace(self):
        (self.source / 'collection-session.json').unlink()
        self.session = {**self.session, 'timeout_seconds': 45}
        dump(self.source / 'deployment-session.json', self.session)
        dump(self.source / 'deployment-report.json', {'status': 'partial_unknown_costs'})
        self.evidence(prefix='original-', runner_id='baseline')
        with self.assertRaisesRegex(ValueError, 'incomplete'):
            self.reference()
        dump(self.source / 'deployment-completed.json', {
            'session_sha256': fingerprint(self.session),
            'report_sha256': file_hash(self.source / 'deployment-report.json'),
            'dataset_after': self.dataset, 'database': str(self.database), 'context': self.context})
        result = self.reference().lookup(self.query['id'], self.query)
        self.assertEqual(result['queries'][0]['id'], self.query['id'])
        self.assertEqual(result['source_baseline_reference']['source_query_id'], 'baseline')

    def single_protocol(self):
        self.session.update(runs=1, warmup=0)
        self.context['measurement_protocol'] = {'timed_runs': 1, 'warmup_runs': 0}
        base = fingerprint([os.uname().nodename, 1, 1, 8, INDEX_REWRITE_POLICY])
        base = fingerprint([base, {'warmup_runs': 0}])
        self.context['fingerprints']['resources'] = fingerprint([base, self.policy])
        dump(self.source / 'collection-session.json', self.session)
        dump(self.source / 'cost-profile.json', {'context': self.context})
        dump(self.source / 'evaluation.json', {'context': self.context, 'status': 'ready'})

    def test_explicit_single_zero_warmup_reference_reuses_one_sample(self):
        self.single_protocol()
        self.evidence()
        result = self.reference(runs=1, warmup=0).lookup(self.query['id'], self.query)
        self.assertEqual([s['phase'] for s in result['queries'][0]['samples']], ['timed'])
        self.assertTrue(result['complete'])

    def test_single_zero_warmup_without_retry_and_long_initial_deadline(self):
        self.single_protocol()
        (self.source / 'retry-policy.json').unlink()
        base = fingerprint([os.uname().nodename, 1, 1, 8, INDEX_REWRITE_POLICY])
        self.context['fingerprints']['resources'] = fingerprint([base, {'warmup_runs': 0}])
        dump(self.source / 'cost-profile.json', {'context': self.context})
        dump(self.source / 'evaluation.json', {'context': self.context, 'status': 'ready'})
        stem, job, raw = self.evidence()
        dump(self.source / (stem + '-checkpoint.json'), {
            'key': fingerprint([job, 300, fingerprint(self.session), self.engine]), 'result': raw})
        reference = SourceBaselineReference(self.source, self.target, database=self.database,
            dataset=self.dataset, engine=self.engine, runs=1, warmup=0, query_batch_size=8,
            max_rows=100000, timeout=300, retry_policy=None)
        self.assertTrue(reference.lookup(self.query['id'], self.query)['complete'])

    def test_warm_and_single_observation_references_cannot_mix(self):
        self.evidence()
        with self.assertRaisesRegex(ValueError, 'session differs'):
            self.reference(runs=1, warmup=0)
        self.single_protocol()
        self.evidence()
        with self.assertRaisesRegex(ValueError, 'session differs'):
            self.reference()

    def test_zero_warmup_requires_explicit_matching_source_protocol(self):
        self.single_protocol()
        self.evidence()
        self.context['measurement_protocol']['warmup_runs'] = 1
        dump(self.source / 'cost-profile.json', {'context': self.context})
        with self.assertRaisesRegex(ValueError, 'measurement protocol differs'):
            self.reference(runs=1, warmup=0)

    def test_single_zero_warmup_rejects_extra_sample(self):
        self.single_protocol()
        stem, job, raw = self.evidence()
        raw['queries'][0]['samples'].append(copy.deepcopy(raw['queries'][0]['samples'][0]))
        dump(self.source / (stem + '-output.json'), raw)
        dump(self.source / (stem + '-checkpoint.json'), {
            'key': fingerprint([job, 45, fingerprint(self.session), self.engine]), 'result': raw})
        with self.assertRaisesRegex(ValueError, 'sample counts differ'):
            self.reference(runs=1, warmup=0).lookup(self.query['id'], self.query)


if __name__ == '__main__':
    unittest.main()
