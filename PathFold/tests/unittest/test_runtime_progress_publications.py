"""Transport progress races and policy attestation; never opens a database."""
import json
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch

from myscripts import index_runtime_batches as batches
from myscripts.statistics_collection_options import DEFAULTS


ABSENT = object()
UNCHANGED = object()
LIMITS = {**DEFAULTS, 'pair_vertex_visits': 7}


class ProgressPublicationTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.folder = Path(temporary.name)
        self.processes = []

    def entries(self, count=1):
        return [{'stem': name, 'query': {'id': 'query-' + name, 'cypher': 'RETURN 1'}}
                for name in ('a', 'b')[:count]]

    def publication(self, count=0, *, limits=LIMITS, complete=False):
        result = {'complete': complete,
                  'queries': [{'id': name, 'ok': True, 'samples': []} for name in ('a', 'b')[:count]]}
        if limits is not ABSENT:
            result['statistics_collection_limits'] = limits
        return result

    def scripted(self, initial, polls, *, count=1, on_kill=UNCHANGED, clocks=None,
                 configured=True, requested_limits=LIMITS):
        owner = self
        class Process:
            def __init__(self, command, **kwargs):
                self.output = Path(command[2]); self.actions = iter(polls)
                self.killed = False; self.waited = False
                owner.processes.append(self)
                self.publish(initial)
            def publish(self, value):
                if value is UNCHANGED:
                    return
                if value is ABSENT:
                    self.output.unlink(missing_ok=True)
                else:
                    self.output.write_text(value if isinstance(value, str) else json.dumps(value))
            def poll(self):
                try:
                    value, code = next(self.actions)
                except StopIteration:
                    return 0
                self.publish(value)
                return code
            def kill(self):
                self.killed = True
                self.publish(on_kill)
            def wait(self):
                self.waited = True
                return -9 if self.killed else 7
        options = dict(batch_size=count, runs=1, warmup=0, timeout=1, poll_seconds=0.001,
                       cache_context='fixed-transport-test')
        if configured:
            options['statistics_collection_limits'] = requested_limits
        with patch.object(batches.subprocess, 'Popen', side_effect=Process), \
                patch.object(batches.time, 'sleep'):
            if clocks is not None:
                with patch.object(batches.time, 'monotonic', side_effect=clocks):
                    return batches.collect_read_jobs('/not-an-engine', self.folder, self.entries(count),
                                                     self.folder, **options)
            return batches.collect_read_jobs('/not-an-engine', self.folder, self.entries(count),
                                             self.folder, **options)

    def test_real_process_waits_for_first_missing_progress_read_then_echoes_limits(self):
        runner = self.folder / 'transport.py'
        runner.write_text('''#!/usr/bin/env python3
import json, sys, time
from pathlib import Path
job=json.loads(Path(sys.argv[1]).read_text())
output=Path(sys.argv[2]); gate=output.parent/'first-read-observed'
deadline=time.monotonic()+3
while not gate.exists():
    if time.monotonic()>deadline: raise RuntimeError('parent never observed startup')
    time.sleep(0.001)
value={'complete':True, 'statistics_collection_limits':job['statistics_collection_limits'],
       'queries':[{'id':q['id'],'ok':True,'samples':[]} for q in job['queries']]}
temporary=output.with_suffix('.tmp')
temporary.write_text(json.dumps(value)); temporary.replace(output)
''')
        runner.chmod(0o755)
        original_read = batches.read_progress
        observed_missing = []
        def observe(path):
            initial = not (self.folder / 'first-read-observed').exists()
            if initial:
                self.assertFalse(path.exists())
            result = original_read(path)
            if initial:
                observed_missing.append(True)
                (self.folder / 'first-read-observed').touch()
            return result
        with patch.object(batches, 'read_progress', side_effect=observe), \
                patch.object(batches.subprocess, 'Popen', wraps=subprocess.Popen) as launch:
            results = batches.collect_read_jobs(runner, self.folder, self.entries(), self.folder,
                runs=1, warmup=0, timeout=3, poll_seconds=0.005,
                statistics_collection_limits=LIMITS, cache_context='real-startup')
        self.assertEqual(observed_missing, [True])
        self.assertEqual(launch.call_count, 1)
        self.assertTrue(results['a']['complete'])
        self.assertEqual(results['a']['process_status'], 0)
        self.assertEqual(results['a']['statistics_collection_limits'], LIMITS)
        request = json.loads((self.folder / 'a-input.json').read_text())
        self.assertEqual(request['statistics_collection_limits'], LIMITS)

    def test_malformed_partial_json_can_precede_valid_publication(self):
        result = self.scripted('{"complete":', [(self.publication(1, complete=True), 0)])
        self.assertTrue(result['a']['complete'])
        self.assertFalse(self.processes[0].killed)

    def test_initial_empty_queries_publication_must_echo_and_preserve_policy(self):
        result = self.scripted(self.publication(), [(self.publication(1, complete=True), 0)])
        self.assertTrue(result['a']['complete'])
        self.assertEqual(result['a']['statistics_collection_limits'], LIMITS)

    def test_actual_empty_object_and_missing_policy_are_not_startup(self):
        for value in ({}, self.publication(limits=ABSENT)):
            with self.subTest(value=value), self.assertRaisesRegex(ValueError, 'policy differs'):
                self.scripted(value, [])
            self.assertTrue(self.processes[-1].killed)
            self.assertTrue(self.processes[-1].waited)

    def test_actual_wrong_policy_and_nonnumeric_equivalents_are_rejected(self):
        for limits, requested in (({**LIMITS, 'edge_visits': 0}, LIMITS),
                                  ({**LIMITS, 'pair_vertex_visits': 7.0}, LIMITS),
                                  ({**LIMITS, 'pair_vertex_visits': True},
                                   {**LIMITS, 'pair_vertex_visits': 1}),
                                  ({'pair_vertex_visits': 7}, LIMITS)):
            with self.subTest(limits=limits), self.assertRaisesRegex(ValueError, 'policy differs'):
                self.scripted(self.publication(limits=limits), [], requested_limits=requested)
            self.assertTrue(self.processes[-1].killed)

    def test_valid_nonobject_json_is_rejected_not_treated_as_absence(self):
        for value in ('null', '[]', 'false', '1'):
            with self.subTest(value=value), self.assertRaisesRegex(ValueError, 'JSON object'):
                self.scripted(value, [])
            self.assertTrue(self.processes[-1].killed)

    def test_exit_before_any_publication_is_runner_failure_not_policy_failure(self):
        result = self.scripted(ABSENT, [(ABSENT, 7)])
        self.assertFalse(result['a']['complete'])
        self.assertEqual(result['a']['process_status'], 7)
        self.assertFalse(self.processes[0].killed)

    def test_timeout_before_any_publication_stays_unknown(self):
        result = self.scripted(ABSENT, [(UNCHANGED, None)], clocks=[0, 2])
        self.assertFalse(result['a']['complete'])
        self.assertEqual(result['a']['process_status'], 'timeout')
        self.assertTrue(self.processes[0].killed)

    def test_exit_after_unavailable_final_publication_preserves_validated_prefix(self):
        result = self.scripted(self.publication(1), [(ABSENT, 7)], count=2)
        self.assertTrue(result['a']['complete'])
        self.assertEqual(result['a']['queries'][0]['id'], 'query-a')
        self.assertFalse(result['b']['complete'])
        self.assertEqual(result['b']['process_status'], 7)
        self.assertEqual(result['a']['statistics_collection_limits'], LIMITS)

    def test_timeout_malformed_final_publication_preserves_validated_prefix(self):
        result = self.scripted(self.publication(1), [(UNCHANGED, None)], count=2,
                               clocks=[0, 0, 2], on_kill='{"queries":')
        self.assertTrue(result['a']['complete'])
        self.assertFalse(result['b']['complete'])
        self.assertEqual(result['b']['process_status'], 'timeout')
        self.assertEqual(result['a']['statistics_collection_limits'], LIMITS)

    def test_exit_publication_with_missing_policy_is_rejected_after_valid_prefix(self):
        with self.assertRaisesRegex(ValueError, 'Final runtime.*policy differs'):
            self.scripted(self.publication(1), [(self.publication(2, limits=ABSENT, complete=True), 0)], count=2)
        self.assertTrue((self.folder / 'a-checkpoint.json').is_file())
        self.assertFalse((self.folder / 'b-checkpoint.json').exists())

    def test_timeout_publication_with_wrong_policy_cannot_add_unvalidated_row(self):
        with self.assertRaisesRegex(ValueError, 'Final runtime.*policy differs'):
            self.scripted(self.publication(1), [(UNCHANGED, None)], count=2,
                           clocks=[0, 0, 2], on_kill=self.publication(2, limits={**LIMITS, 'edge_visits': 0}))
        self.assertTrue((self.folder / 'a-checkpoint.json').is_file())
        self.assertFalse((self.folder / 'b-checkpoint.json').exists())

    def test_validated_prefix_cannot_be_replaced_with_changed_results(self):
        changed = self.publication(2, complete=True)
        changed['queries'][0]['ok'] = False
        with self.assertRaisesRegex(ValueError, 'completed query prefix'):
            self.scripted(self.publication(1), [(changed, 0)], count=2)
        self.assertFalse((self.folder / 'b-checkpoint.json').exists())

    def test_unconfigured_legacy_runner_keeps_startup_behavior(self):
        result = self.scripted(ABSENT, [(self.publication(1, limits=ABSENT, complete=True), 0)], configured=False)
        self.assertTrue(result['a']['complete'])
        self.assertNotIn('statistics_collection_limits', result['a'])


if __name__ == '__main__':
    unittest.main()
