"""Complete request samples must execute producers before every consumer."""
import json
import os
from pathlib import Path
import tempfile
import unittest

from myscripts import measure_index_runtime as runtime


ROOT = Path(__file__).resolve().parents[2]
RUNNER = Path(os.environ.get('NEUG_INDEX_BENCHMARK_RUNNER',
                            ROOT / 'build/examples/cpp/benchmark_index_queries'))


@unittest.skipUnless(RUNNER.is_file(), 'Build benchmark_index_queries')
class PipelineExecutionTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.folder = Path(self.temporary.name)
        self.database = self.folder / 'database'
        self.database.mkdir()
        (self.database / '.index-runtime-sandbox').write_text('owned test fixture')
        created = runtime.run_batch(RUNNER, self.database, [], self.folder, 'setup',
            commands=['CREATE NODE TABLE Item(id INT64,value INT64,PRIMARY KEY(id))',
                      'CREATE(:Item {id:1,value:0})'], runs=1, warmup=0, timeout=30)
        self.assertEqual(created['process_status'], 0)

    def run_job(self, stem, commands, *, runs=3, warmup=1):
        return runtime.run_batch(RUNNER, self.database, [{
            'id': 'request', 'cypher': 'MATCH(n:Item) RETURN n.value AS value',
            'online_commands': commands, 'export_rows': True}], self.folder, stem,
            runs=runs, warmup=warmup, timeout=30)

    def test_online_stage_executes_for_warmup_and_each_timed_request(self):
        result = self.run_job('increments', ['MATCH(n:Item) SET n.value=n.value+1'])
        self.assertEqual(result['process_status'], 0)
        row = result['queries'][0]
        self.assertTrue(row['ok'], row)
        self.assertEqual(row['rows'], [[4]])
        timed = [sample for sample in row['samples'] if sample['phase'] == 'timed']
        self.assertEqual(len(row['samples']), 4)
        self.assertEqual(len(timed), 3)
        self.assertEqual(len({sample['result_sha256'] for sample in timed}), 3)
        self.assertEqual(row['cost_scope'], 'sequential_complete_request')
        self.assertEqual(len(row['online_commands_sha256']), 64)
        # Idempotent producers model the real graph weight computation. Their
        # final typed result remains stable across repeated complete requests.
        reset = self.run_job('idempotent', ['MATCH(n:Item) SET n.value=11',
                                          'MATCH(n:Item) SET n.value=n.value+2'])
        self.assertTrue(reset['queries'][0]['ok'], reset)
        self.assertEqual(reset['queries'][0]['rows'], [[13]])
        self.assertEqual(len({sample['result_sha256'] for sample in
                              reset['queries'][0]['samples']}), 1)

    def test_failed_online_stage_does_not_report_a_consumer_sample(self):
        failed = self.run_job('failed', ['MATCH(n:MissingLabel) SET n.value=1'])
        self.assertEqual(failed['process_status'], 0)
        row = failed['queries'][0]
        self.assertFalse(row['ok'])
        self.assertIn('Online stage failed', row['error'])
        self.assertEqual(row['samples'], [])

    def test_online_writes_without_owned_marker_are_rejected_before_open(self):
        (self.database / '.index-runtime-sandbox').unlink()
        before = runtime.snapshot(self.database)
        rejected = self.run_job('unowned', ['MATCH(n:Item) SET n.value=42'])
        self.assertNotEqual(rejected['process_status'], 0)
        self.assertFalse(rejected['complete'])
        self.assertEqual(runtime.snapshot(self.database), before)
        self.assertIn('owned runtime sandbox', (self.folder / 'unowned.log').read_text())
        unchanged = self.run_job('read', [], runs=1, warmup=0)
        self.assertTrue(unchanged['queries'][0]['ok'])
        self.assertEqual(unchanged['queries'][0]['rows'], [[0]])


if __name__ == '__main__':
    unittest.main()
