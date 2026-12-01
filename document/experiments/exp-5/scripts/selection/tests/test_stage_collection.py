"""Stage collection budgets and failure records, independent of engine timings."""
import json
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from selection import collect_stage_statistics as collector
from myscripts.index_stage_statistics import fingerprint, parameter_fingerprint


class StageCollectionTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.source = self.root / 'source'
        self.source.mkdir()
        (self.source / 'graph.yaml').write_text('schema: {}\n')
        self.experiment = self.root / 'experiment'
        self.experiment.mkdir()
        self.output = self.root / 'output'
        self.base = self.root / 'statistics.json'
        self.write(self.base, {'selection_statistics': {'version': 1,
            'dataset_fingerprint': fingerprint(collector.runtime.snapshot(self.source)),
            'schema_fingerprint': collector.sha(self.source / 'graph.yaml')}})
        requests = [{'id': f'request-{i}', 'shared_query_id': f'q-{i}', 'parameters': {'x': i},
                     'baseline': {'cypher': f'MATCH(p:P) WHERE p.x={i} WITH DISTINCT p MATCH(q:Q) RETURN p,q'}}
                    for i in range(2)]
        policy = self.experiment / 'policy.json'
        self.write(policy, {'requests': requests})
        self.write(self.experiment / 'requests.json', requests)
        self.write(self.experiment / 'session.json', {'database': str(self.source)})
        self.write(self.experiment / 'unique-policies.json', [{'selected_count': 0, 'policy': str(policy)}])
        self.guard = SimpleNamespace(digest='engine-a', verify=lambda **kwargs: None)
        for name, value in (('EngineGuard', self.guard), ('clone_owned_database', None)):
            patcher = patch.object(collector.runtime, name, return_value=value)
            patcher.start()
            self.addCleanup(patcher.stop)

    @staticmethod
    def write(path, value):
        path.write_text(json.dumps(value))

    @staticmethod
    def counted(*args, **kwargs):
        return {'complete': True, 'process_status': 0,
                'queries': [{'id': args[2][0]['id'], 'ok': True, 'rows': [[3, 3]]}]}

    def test_mismatched_result_cannot_be_assigned_to_another_stage(self):
        def wrong_stage(*args, **kwargs):
            result = self.counted(*args, **kwargs)
            result['queries'][0]['id'] = 'unrelated-stage'
            return result
        with patch.object(collector.runtime, 'run_batch', side_effect=wrong_stage):
            collector.collect(self.experiment, self.base, self.output)
        completed = json.loads((self.output / 'completed.json').read_text())
        self.assertEqual(completed['profiles'], 0)
        self.assertEqual(len(completed['failures']), 2)

    def test_invalid_numeric_count_records_failure_and_continues(self):
        def invalid_count(*args, **kwargs):
            result = self.counted(*args, **kwargs)
            if args[2][0]['id'].startswith('request-0'):
                result['queries'][0]['rows'] = [[True, 1]]
            return result
        with patch.object(collector.runtime, 'run_batch', side_effect=invalid_count):
            collector.collect(self.experiment, self.base, self.output)
        completed = json.loads((self.output / 'completed.json').read_text())
        self.assertEqual(completed['profiles'], 1)
        self.assertEqual(completed['failures'][0]['reason'], 'invalid_stage_count')

    def test_float_parameters_retain_numeric_identity(self):
        requests = json.loads((self.experiment / 'requests.json').read_text())
        requests[0]['parameters']['x'] = 1.25
        self.write(self.experiment / 'requests.json', requests)
        with patch.object(collector.runtime, 'run_batch', side_effect=self.counted):
            collector.collect(self.experiment, self.base, self.output, max_queries=1)
        config = json.loads((self.output / 'statistics.json').read_text())['selection_statistics']
        profile, = config['query_stage_cardinalities']['q-0']
        self.assertEqual(profile['identity']['parameter_fingerprint'], parameter_fingerprint({'x': 1.25}))

    def test_legacy_base_statistics_cannot_be_stamped_with_a_new_identity(self):
        self.write(self.base, {'selection_statistics': {'version': 1}})
        with patch.object(collector.runtime, 'run_batch') as run:
            with self.assertRaisesRegex(ValueError, 'different data snapshots'):
                collector.collect(self.experiment, self.base, self.output)
        run.assert_not_called()

    def test_changed_source_does_not_publish_exact_profiles(self):
        before = collector.runtime.snapshot(self.source)
        changed = before + [('new-data-file', 1, 1)]
        with patch.object(collector.runtime, 'run_batch', side_effect=self.counted), \
                patch.object(collector.runtime, 'snapshot', side_effect=[before, changed, changed]):
            with self.assertRaisesRegex(ValueError, 'changed the source'):
                collector.collect(self.experiment, self.base, self.output)
        self.assertFalse((self.output / 'statistics.json').exists())

    def test_query_budget_records_partial_coverage_and_scoped_exact_profiles(self):
        with patch.object(collector.runtime, 'run_batch', side_effect=self.counted) as run:
            collector.collect(self.experiment, self.base, self.output, max_queries=1)
        self.assertEqual(run.call_count, 1)
        self.assertEqual(run.call_args.kwargs['warmup'], 0)
        self.assertEqual(run.call_args.kwargs['runs'], 1)
        completed = json.loads((self.output / 'completed.json').read_text())
        self.assertEqual(completed['status'], 'partial')
        self.assertEqual(completed['skipped'][0]['reason'], 'max_queries')
        config = json.loads((self.output / 'statistics.json').read_text())['selection_statistics']
        profile, = config['query_stage_cardinalities']['q-0']
        self.assertEqual(profile['profile_version'], 2)
        self.assertEqual(profile['identity']['dataset_fingerprint'], config['dataset_fingerprint'])
        self.assertEqual(profile['collection']['method'], 'exact_count')
        self.assertFalse(config['stage_collection_coverage']['complete'])

    def test_global_deadline_stops_later_jobs_without_retry(self):
        with patch.object(collector.runtime, 'run_batch', side_effect=self.counted) as run, \
                patch.object(collector.time, 'monotonic', side_effect=[0, 0, 5]):
            collector.collect(self.experiment, self.base, self.output, total_timeout_seconds=3)
        self.assertEqual(run.call_count, 1)
        self.assertEqual(run.call_args.kwargs['timeout'], 3)
        completed = json.loads((self.output / 'completed.json').read_text())
        self.assertEqual(completed['skipped'][0]['reason'], 'total_timeout_seconds')

    def test_process_failure_never_becomes_an_exact_profile(self):
        failure = {'complete': True, 'process_status': 1,
                   'queries': [{'ok': True, 'rows': [[3, 3]]}]}
        with patch.object(collector.runtime, 'run_batch', return_value=failure) as run:
            collector.collect(self.experiment, self.base, self.output)
        self.assertEqual(run.call_count, 2)
        completed = json.loads((self.output / 'completed.json').read_text())
        self.assertEqual(completed['profiles'], 0)
        self.assertEqual(len(completed['failures']), 2)
        self.assertEqual(completed['status'], 'partial')

    def test_snapshot_mismatch_is_rejected_before_any_data_access(self):
        self.write(self.base, {'selection_statistics': {'version': 1, 'dataset_fingerprint': 'different'}})
        with patch.object(collector.runtime, 'run_batch') as run:
            with self.assertRaisesRegex(ValueError, 'different data snapshots'):
                collector.collect(self.experiment, self.base, self.output)
        run.assert_not_called()


if __name__ == '__main__':
    unittest.main()
