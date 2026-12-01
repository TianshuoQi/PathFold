"""Runner progress watchdogs preserve completed prefixes and unknown timeouts."""
import json
from contextlib import redirect_stderr
from io import StringIO
import os
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch

from myscripts import index_runtime_batches as batches
from myscripts import measure_index_runtime as collector
from myscripts import validate_index_deployment as deployment


FAKE_RUNNER = '''#!/usr/bin/env python3
import json,os,sys,time
from pathlib import Path
job=json.loads(Path(sys.argv[1]).read_text())
out=Path(sys.argv[2]);rows=[]
for query in job['queries']:
    if query['cypher']=='hang':time.sleep(5)
    if query['cypher']=='delay':time.sleep(0.08)
    if query['cypher']=='retry-delay':time.sleep(0.3)
    if query['cypher']=='crash':sys.exit(7)
    rows.append({'id':query['id'],'ok':query['cypher']!='error','samples':[],
                 'disable_index_rewrite':os.environ.get('NEUG_DISABLE_INDEX_REWRITE'),
                 'allowed_index_targets':os.environ.get('NEUG_INDEX_REWRITE_ALLOW_TARGETS')})
    temporary=out.with_suffix('.tmp')
    temporary.write_text(json.dumps({'complete':False,'queries':rows}))
    temporary.replace(out)
temporary=out.with_suffix('.tmp')
temporary.write_text(json.dumps({'complete':True,'queries':rows}))
temporary.replace(out)
'''


class ReadBatchTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.folder = Path(self.temporary.name)
        self.runner = self.folder / 'runner.py'
        self.runner.write_text(FAKE_RUNNER)
        self.runner.chmod(0o755)

    def entries(self, texts):
        return [{'stem': 'job-' + str(i), 'query': {'id': 'same-original-id', 'cypher': text}}
                for i, text in enumerate(texts)]

    def collect(self, entries, **kwargs):
        return batches.collect_read_jobs(self.runner, self.folder, entries, self.folder,
            timeout=0.2, poll_seconds=0.005, cache_context='immutable-test-context', **kwargs)

    def test_timeout_keeps_finished_prefix_and_runs_only_unstarted_suffix(self):
        entries = self.entries(['fast', 'hang', 'fast'])
        with patch.object(batches.subprocess, 'Popen', wraps=subprocess.Popen) as launch:
            result = self.collect(entries, batch_size=3)
            self.assertEqual(launch.call_count, 2)
        self.assertTrue(result['job-0']['complete'])
        self.assertEqual(result['job-0']['queries'][0]['id'], 'same-original-id')
        self.assertFalse(result['job-1']['complete'])
        self.assertEqual(result['job-1']['process_status'], 'timeout')
        self.assertFalse(result['job-1']['queries'][0]['ok'])
        self.assertTrue(result['job-2']['complete'])
        with patch.object(batches.subprocess, 'Popen') as launch:
            resumed = self.collect(entries, batch_size=3, resume=True)
            launch.assert_not_called()
        self.assertTrue(all(row['checkpoint_reused'] for row in resumed.values()))
        self.assertEqual(resumed['job-1']['process_status'], 'timeout')

    def test_deadline_resets_after_each_complete_query(self):
        with patch.object(batches.subprocess, 'Popen', wraps=subprocess.Popen) as launch:
            result = self.collect(self.entries(['delay'] * 4), batch_size=4)
            self.assertEqual(launch.call_count, 1)
        self.assertTrue(all(row['complete'] for row in result.values()))
        # Four delays exceed one timeout, but each individual query finishes.
        self.assertTrue(all(row['process_status'] == 0 for row in result.values()))

    def test_timeout_retry_preserves_successes_and_original_failure_then_resumes(self):
        entries = self.entries(['fast', 'retry-delay', 'fast'])
        initial = self.collect(entries, batch_size=3)
        self.assertEqual(initial['job-1']['process_status'], 'timeout')
        original_files = {path: path.read_bytes() for path in self.folder.glob('job-*-checkpoint.json')}
        with patch.object(batches.subprocess, 'Popen', wraps=subprocess.Popen) as launch:
            result = self.collect(entries, batch_size=3, resume=True, retry_timeout_seconds=1)
            self.assertEqual(launch.call_count, 1)
        self.assertTrue(all(row['complete'] for row in result.values()))
        self.assertTrue(result['job-0']['checkpoint_reused'])
        self.assertTrue(result['job-2']['checkpoint_reused'])
        self.assertEqual(result['job-1']['retry_provenance']['attempt'], 1)
        self.assertEqual(result['job-1']['queries'][0]['retry_provenance']['initial_process_status'], 'timeout')
        for path, data in original_files.items():
            self.assertEqual(path.read_bytes(), data)
        evidence = json.loads((self.folder / 'retries/job-1-initial-failure.json').read_text())
        self.assertEqual(evidence['process_status'], 'timeout')
        with patch.object(batches.subprocess, 'Popen') as launch:
            resumed = self.collect(entries, batch_size=3, resume=True, retry_timeout_seconds=1)
            launch.assert_not_called()
        self.assertTrue(all(row['checkpoint_reused'] for row in resumed.values()))
        self.assertEqual(resumed['job-1']['retry_provenance'], result['job-1']['retry_provenance'])

    def test_retry_pass_waits_until_initial_schedule_finishes(self):
        with patch.object(batches.subprocess, 'Popen', wraps=subprocess.Popen) as launch:
            result = self.collect(self.entries(['fast', 'retry-delay', 'fast']),
                                  batch_size=3, retry_timeout_seconds=1)
            self.assertEqual(launch.call_count, 3)
            paths = [Path(call.args[0][1]) for call in launch.call_args_list]
        self.assertEqual([path.parent for path in paths], [self.folder, self.folder, self.folder / 'retries'])
        last_job = json.loads(paths[-1].read_text())
        self.assertEqual([q['cypher'] for q in last_job['queries']], ['retry-delay'])
        self.assertTrue(all(row['complete'] for row in result.values()))

    def test_non_timeout_and_query_errors_are_not_retried(self):
        with patch.object(batches.subprocess, 'Popen', wraps=subprocess.Popen) as launch:
            result = self.collect(self.entries(['error', 'crash', 'fast']),
                                  batch_size=3, retry_timeout_seconds=1)
            self.assertEqual(launch.call_count, 2)
        self.assertFalse(result['job-0']['queries'][0]['ok'])
        self.assertEqual(result['job-1']['process_status'], 7)
        self.assertTrue(result['job-2']['complete'])
        self.assertFalse((self.folder / 'retries').exists())

    def test_retry_timeout_stays_unknown_and_is_not_retried_again_on_resume(self):
        entries = self.entries(['hang'])
        with patch.object(batches.subprocess, 'Popen', wraps=subprocess.Popen) as launch:
            result = self.collect(entries, retry_timeout_seconds=0.35)
            self.assertEqual(launch.call_count, 2)
        self.assertFalse(result['job-0']['complete'])
        self.assertEqual(result['job-0']['process_status'], 'timeout')
        self.assertEqual(result['job-0']['retry_provenance']['retry_timeout_seconds'], 0.35)
        with patch.object(batches.subprocess, 'Popen') as launch:
            resumed = self.collect(entries, resume=True, retry_timeout_seconds=0.35)
            launch.assert_not_called()
        self.assertEqual(resumed['job-0']['process_status'], 'timeout')
        self.assertTrue(resumed['job-0']['checkpoint_reused'])

    def test_retry_policy_is_immutable_and_cannot_be_omitted_on_resume(self):
        self.collect(self.entries(['fast']), retry_timeout_seconds=1)
        for retry in (None, 2):
            with self.subTest(retry=retry), self.assertRaisesRegex(ValueError, 'retry policy'):
                self.collect(self.entries(['fast']), resume=True, retry_timeout_seconds=retry)
        with self.assertRaisesRegex(ValueError, 'greater'):
            self.collect(self.entries(['fast']), retry_timeout_seconds=0.2)

    def test_cli_retry_requires_batching_and_a_longer_deadline_before_execution(self):
        common = ['--enumeration', '/missing-enumeration', '--database', '/missing-database',
                  '--output', '/unused-output', '--timeout-seconds', '45']
        for module, extra in ((collector, []),
                              (deployment, ['--training', '/missing-training', '--selection', '/missing-selection'])):
            for batch_size, retry in (('1', '300'), ('8', '45'), ('8', '0')):
                with self.subTest(module=module.__name__, batch_size=batch_size, retry=retry):
                    error = StringIO()
                    with redirect_stderr(error), self.assertRaises(SystemExit) as stopped:
                        module.main(common + extra + ['--query-batch-size', batch_size,
                                                     '--retry-timeout-seconds', retry])
                    self.assertEqual(stopped.exception.code, 2)
                    self.assertIn('Retry requires', error.getvalue())

    def test_single_job_cache_is_compatible_and_changed_context_rejects(self):
        entry = self.entries(['fast'])[0]
        collector.run_batch(self.runner, self.folder, [entry['query']], self.folder, entry['stem'],
                            timeout=0.2, cache_context='immutable-test-context')
        with patch.object(batches.subprocess, 'Popen') as launch:
            result = self.collect([entry], resume=True)
            launch.assert_not_called()
        self.assertTrue(result[entry['stem']]['checkpoint_reused'])
        with self.assertRaisesRegex(ValueError, 'context differ'):
            batches.collect_read_jobs(self.runner, self.folder, [entry], self.folder,
                timeout=0.2, resume=True, cache_context='different-engine')

    def test_duplicate_checkpoint_names_are_rejected(self):
        entries = self.entries(['fast']) * 2
        with self.assertRaisesRegex(ValueError, 'unique'):
            self.collect(entries)

    def test_online_mutations_cannot_use_readonly_batch_recovery_or_cache(self):
        entries = self.entries(['fast'])
        entries[0]['query']['online_commands'] = ['MATCH (n) SET n.value=1']
        with patch.object(batches.subprocess, 'Popen') as launch:
            with self.assertRaisesRegex(ValueError, 'mutable online pipeline'):
                self.collect(entries)
            launch.assert_not_called()
        query = entries[0]['query']
        with patch.object(collector.subprocess, 'run', wraps=subprocess.run) as launch:
            for _ in range(2):
                collector.run_batch(self.runner, self.folder, [query], self.folder, 'mutable',
                    timeout=1, cache_context='same-context', resume=True)
            self.assertEqual(launch.call_count, 2)
        self.assertFalse((self.folder / 'mutable-checkpoint.json').exists())

    def test_both_launch_paths_override_parent_rewrites_without_mutating_environment(self):
        with patch.dict(os.environ, {'NEUG_DISABLE_INDEX_REWRITE': '0'}):
            batch = self.collect(self.entries(['fast']), batch_size=2)
            single = collector.run_batch(self.runner, self.folder,
                [{'id': 'single', 'cypher': 'fast'}], self.folder, 'single', timeout=1)
            self.assertEqual(batch['job-0']['queries'][0]['disable_index_rewrite'], '1')
            self.assertEqual(single['queries'][0]['disable_index_rewrite'], '1')
            self.assertEqual(os.environ['NEUG_DISABLE_INDEX_REWRITE'], '0')
        for stem in ('job-0', 'single'):
            job = json.loads((self.folder / (stem + '-input.json')).read_text())
            self.assertEqual(job['index_rewrite_policy'], batches.INDEX_REWRITE_POLICY)

    def test_implicit_mode_enables_production_and_clears_inherited_target_restriction(self):
        parent = {'NEUG_DISABLE_INDEX_REWRITE': '1', 'NEUG_INDEX_REWRITE_ALLOW_TARGETS': 'SomeTable.value'}
        with patch.dict(os.environ, parent):
            result = self.collect(self.entries(['original-query']), implicit_rewrite=True)
            row = result['job-0']['queries'][0]
            self.assertEqual(row['disable_index_rewrite'], '0')
            self.assertIsNone(row['allowed_index_targets'])
            self.assertEqual(os.environ['NEUG_DISABLE_INDEX_REWRITE'], '1')
            self.assertEqual(os.environ['NEUG_INDEX_REWRITE_ALLOW_TARGETS'], 'SomeTable.value')
        job = json.loads((self.folder / 'job-0-input.json').read_text())
        self.assertEqual(job['index_rewrite_policy'], batches.IMPLICIT_INDEX_REWRITE_POLICY)
        self.assertEqual(job['queries'][0]['cypher'], 'original-query')

    def test_rewrite_policy_is_part_of_checkpoint_identity(self):
        entries = self.entries(['fast'])
        self.collect(entries, implicit_rewrite=True)
        with patch.object(batches.subprocess, 'Popen') as launch:
            with self.assertRaisesRegex(ValueError, 'context differ'):
                self.collect(entries, resume=True)
            launch.assert_not_called()
            resumed = self.collect(entries, implicit_rewrite=True, resume=True)
            launch.assert_not_called()
        self.assertTrue(resumed['job-0']['checkpoint_reused'])

    def test_implicit_timeout_retry_preserves_policy_and_unrestricted_environment(self):
        entries = self.entries(['fast', 'retry-delay', 'fast'])
        parent = {'NEUG_DISABLE_INDEX_REWRITE': '1', 'NEUG_INDEX_REWRITE_ALLOW_TARGETS': 'restrict'}
        with patch.dict(os.environ, parent), patch.object(
                batches.subprocess, 'Popen', wraps=subprocess.Popen) as launch:
            result = self.collect(entries, batch_size=3, implicit_rewrite=True, retry_timeout_seconds=1)
            self.assertEqual(launch.call_count, 3)
            for call in launch.call_args_list:
                self.assertEqual(call.kwargs['env']['NEUG_DISABLE_INDEX_REWRITE'], '0')
                self.assertNotIn('NEUG_INDEX_REWRITE_ALLOW_TARGETS', call.kwargs['env'])
                job = json.loads(Path(call.args[0][1]).read_text())
                self.assertEqual(job['index_rewrite_policy'], batches.IMPLICIT_INDEX_REWRITE_POLICY)
        self.assertTrue(all(row['complete'] for row in result.values()))
        self.assertEqual(result['job-1']['queries'][0]['disable_index_rewrite'], '0')
        self.assertIsNone(result['job-1']['queries'][0]['allowed_index_targets'])
        retry = json.loads((self.folder / 'retry-policy.json').read_text())
        self.assertEqual(retry['index_rewrite_policy'], batches.IMPLICIT_INDEX_REWRITE_POLICY)
        with patch.object(batches.subprocess, 'Popen') as launch:
            resumed = self.collect(entries, batch_size=3, implicit_rewrite=True,
                                   retry_timeout_seconds=1, resume=True)
            launch.assert_not_called()
        self.assertEqual(resumed['job-1']['retry_provenance'], result['job-1']['retry_provenance'])
        with self.assertRaisesRegex(ValueError, 'retry policy'):
            self.collect(entries, retry_timeout_seconds=1, resume=True)

    def test_rewrite_mode_requires_an_explicit_boolean(self):
        with patch.object(batches.subprocess, 'Popen') as launch:
            with self.assertRaisesRegex(ValueError, 'boolean'):
                self.collect(self.entries(['fast']), implicit_rewrite='false')
            launch.assert_not_called()


if __name__ == '__main__':
    unittest.main()
