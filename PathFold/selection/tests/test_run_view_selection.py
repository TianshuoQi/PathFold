"""Launcher contracts with real Python stages and a fake metadata executable.

No database, C++ engine or compiler is started. EngineGuard alone is replaced
in the test interpreter because the deliberately fake estimator is a script.
"""
import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import textwrap
import unittest


ROOT = Path(__file__).resolve().parents[2]
LAUNCHER = ROOT / 'scripts/run_view_selection.sh'


def read(path):
    return json.loads(path.read_text())


class ViewSelectionLauncherTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory(prefix='view selection launcher ')
        self.addCleanup(self.temporary.cleanup)
        self.folder = Path(self.temporary.name)
        self.inputs = self.folder / 'inputs with spaces'
        self.inputs.mkdir()
        self.output = self.folder / 'new output'
        self.environment = {**os.environ, 'VIEW_SELECTION_PYTHON': sys.executable,
                            'STAGE_TRACE': str(self.folder / 'stage-trace.jsonl'),
                            'ESTIMATOR_TRACE': str(self.folder / 'estimator-trace.jsonl')}
        self.write('enumeration.json', {
            'input': {'queries': [{'id': 'q', 'cypher': 'RETURN 1 AS n',
                                  'executions': [{'count': 3}]}]},
            'candidates': [], 'uses': [], 'conflicts': [],
            'candidate_generation': {'complete': True, 'truncated': False}})
        self.write('schema.yaml', {'schema': {'vertex_types': [], 'edge_types': []}})
        self.write('statistics.json', {'vertex_type_statistics': [], 'edge_type_statistics': []})
        self.write('storage.json', {})
        self.engine = self.inputs / 'fake estimator'
        self.engine.write_text('#!' + sys.executable + '\n' + textwrap.dedent('''
            import json
            import os
            from pathlib import Path
            import sys

            request = json.loads(Path(sys.argv[1]).read_text())
            assert 'database_path' not in request
            with open(os.environ['ESTIMATOR_TRACE'], 'a') as stream:
                stream.write(json.dumps(request) + '\\n')
            if os.environ.get('FAIL_FAKE_ESTIMATOR'):
                raise SystemExit(29)
            rows = [dict(id=q['id'], ok=True,
                logical_plan_stage='execution_preparation',
                execution_cost=dict(model='execution-work-v2', unit='estimated_execution_work',
                    stage='execution_preparation', supported=True, work=12),
                index_rewrite_search=dict(compared=False, alternatives=0, failures=0),
                wire_column_source='GResultSchema_alias_contract',
                wire_columns=[dict(name='n', type='INT64')]) for q in request['queries']]
            result = dict(complete=True, executes_queries=False, uses_fill_rewriter=False,
                implicit_rewrite_disabled=True, executes_fills=False,
                catalog_fills=request['catalog_fills'], registered_catalog_entries=[], queries=rows)
            Path(sys.argv[2]).write_text(json.dumps(result))
        '''))
        self.engine.chmod(0o755)
        self.stage_python = self.inputs / 'test Python bridge'
        self.stage_python.write_text('#!' + sys.executable + '\n' + textwrap.dedent('''
            import json
            import os
            from pathlib import Path
            import sys
            from types import SimpleNamespace
            from unittest.mock import patch

            sys.path.insert(0, os.getcwd())
            from selection.__main__ import main

            assert sys.argv[1:3] == ['-m', 'selection']
            stage = sys.argv[3]
            with open(os.environ['STAGE_TRACE'], 'a') as stream:
                stream.write(json.dumps(sys.argv[3:]) + '\\n')
            guard = SimpleNamespace(digest='synthetic-estimator-no-engine', verify=lambda **kw: None)
            if stage == 'price':
                with patch('selection.generated_costs.EngineGuard', return_value=guard):
                    result = main(sys.argv[3:])
            elif stage == 'select' and os.environ.get('INCOMPLETE_EXACT'):
                with patch('selection.select.solve_exact', side_effect=RuntimeError(
                        'Exact optimum not established: synthetic time limit')):
                    result = main(sys.argv[3:])
            else:
                result = main(sys.argv[3:])
            raise SystemExit(result or 0)
        '''))
        self.stage_python.chmod(0o755)

    def write(self, name, value):
        path = self.inputs / name
        path.write_text(json.dumps(value))
        return path

    def arguments(self):
        return ['--enumeration', str(self.inputs / 'enumeration.json'),
                '--source-schema', str(self.inputs / 'schema.yaml'),
                '--hypothetical-schema', str(self.inputs / 'schema.yaml'),
                '--statistics', str(self.inputs / 'statistics.json'),
                '--storage', str(self.inputs / 'storage.json'),
                '--engine', str(self.engine), '--output', str(self.output),
                '--budgets', '0,10', '--methods', 'greedy,frequency,density',
                '--python', str(self.stage_python), '--workers', '1', '--batch-size', '1']

    def run_launcher(self, extra=(), *, arguments=None):
        return subprocess.run([str(LAUNCHER), *(self.arguments() if arguments is None else arguments), *extra],
                              cwd=self.folder, env=self.environment,
                              capture_output=True, text=True, timeout=60)

    def traces(self):
        return [json.loads(line) for line in (self.folder / 'stage-trace.jsonl').read_text().splitlines()]

    def test_help_requires_no_inputs_or_engine(self):
        result = self.run_launcher(arguments=['--help'])
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn('--hypothetical-schema', result.stdout)
        self.assertFalse(self.output.exists())
        self.assertFalse((self.folder / 'stage-trace.jsonl').exists())

    def test_dry_run_preserves_literal_paths_and_creates_nothing(self):
        unusual = self.inputs / 'statistics $(touch SHOULD_NOT_EXIST) `literal`.json'
        unusual.write_text('{}')
        result = self.run_launcher(['--statistics', str(unusual), '--dry-run'])
        self.assertEqual(result.returncode, 0, result.stderr)
        plan = json.loads(result.stdout)
        self.assertEqual([row['name'] for row in plan['stages']], ['generate', 'price', 'select'])
        price = plan['stages'][1]['argv']
        self.assertEqual(price[price.index('--statistics') + 1], str(unusual))
        self.assertEqual(plan['stages'][0]['argv'][0], str(self.stage_python))
        self.assertEqual(plan['database_query_executions'], 0)
        self.assertEqual(plan['physical_fills'], 0)
        for path, expected in plan['input_sha256'].items():
            self.assertEqual(hashlib.sha256(Path(path).read_bytes()).hexdigest(), expected)
        self.assertFalse(self.output.exists())
        self.assertFalse((self.folder / 'stage-trace.jsonl').exists())
        self.assertFalse((self.folder / 'SHOULD_NOT_EXIST').exists())

    def test_existing_empty_or_failed_output_is_never_reused(self):
        self.output.mkdir()
        for preserve in (False, True):
            if preserve:
                (self.output / 'failed.json').write_text('{"original": true}\n')
            before = {p.name: p.read_bytes() for p in self.output.iterdir()}
            for extra in ([], ['--dry-run']):
                result = self.run_launcher(extra)
                self.assertNotEqual(result.returncode, 0)
                self.assertIn('Output already exists', result.stderr)
                self.assertEqual({p.name: p.read_bytes() for p in self.output.iterdir()}, before)
        self.assertFalse((self.folder / 'stage-trace.jsonl').exists())

    def test_dangling_output_symlink_is_refused(self):
        self.output.symlink_to(self.folder / 'not-yet-created')
        result = self.run_launcher(['--dry-run'])
        self.assertNotEqual(result.returncode, 0)
        self.assertIn('Output already exists', result.stderr)
        self.assertFalse((self.folder / 'not-yet-created').exists())

    def test_invalid_budget_method_and_limits_fail_before_any_stage(self):
        for extra in (['--budgets', '0,-1'], ['--budgets', '1GB'], ['--budgets', ''],
                      ['--methods', 'exact,exact'], ['--methods', 'unknown'],
                      ['--workers', '0'], ['--timeout', 'nan'], ['--max-views', '-1']):
            with self.subTest(extra=extra):
                result = self.run_launcher(extra)
                self.assertNotEqual(result.returncode, 0)
                self.assertFalse(self.output.exists())
                self.assertFalse((self.folder / 'stage-trace.jsonl').exists())

    def test_missing_file_is_rejected_without_starting_any_stage(self):
        result = self.run_launcher(['--statistics', str(self.inputs / 'absent.json')])
        self.assertNotEqual(result.returncode, 0)
        self.assertIn('Missing input file --statistics', result.stderr)
        self.assertFalse(self.output.exists())

    def test_actual_python_stages_finish_a_synthetic_workload(self):
        result = self.run_launcher()
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        attempt = read(self.output / 'launch-attempt.json')
        self.assertEqual(attempt['status'], 'passed')
        self.assertEqual(attempt['completed_selections'], 6)
        self.assertEqual([row['status'] for row in attempt['stages']], ['passed'] * 3)
        self.assertEqual([row[0] for row in self.traces()], ['generate-plans', 'price', 'select'])
        requests = [json.loads(line) for line in (self.folder / 'estimator-trace.jsonl').read_text().splitlines()]
        self.assertEqual(len(requests), 1)
        self.assertEqual(requests[0]['queries'][0]['cypher'], 'RETURN 1 AS n')
        self.assertNotIn('database_path', requests[0])
        self.assertEqual(read(self.output / 'priced/problem.json')['queries'][0]['baseline_cost'], 12)
        self.assertEqual(read(self.output / 'plans/generation-summary.json')['status'],
                         'generated_pending_planning_and_pricing')
        for name, expected in attempt['output_sha256'].items():
            self.assertEqual(hashlib.sha256((self.output / name).read_bytes()).hexdigest(), expected)

    def test_pricing_failure_preserves_prior_artifacts_and_does_not_select(self):
        self.environment['FAIL_FAKE_ESTIMATOR'] = '1'
        result = self.run_launcher()
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual([row[0] for row in self.traces()], ['generate-plans', 'price'])
        attempt = read(self.output / 'launch-attempt.json')
        self.assertEqual(attempt['status'], 'failed')
        self.assertEqual(attempt['stages'][-1]['name'], 'price')
        self.assertNotEqual(attempt['stages'][-1]['returncode'], 0)
        self.assertTrue((self.output / 'plans/prepared.json').is_file())
        self.assertTrue((self.output / 'priced/batches/0000/input.json').is_file())
        self.assertFalse((self.output / 'selections').exists())
        previous = (self.output / 'launch-attempt.json').read_bytes()
        retry = self.run_launcher()
        self.assertNotEqual(retry.returncode, 0)
        self.assertEqual((self.output / 'launch-attempt.json').read_bytes(), previous)

    def test_zero_exit_with_incomplete_exact_is_not_pipeline_success(self):
        self.environment['INCOMPLETE_EXACT'] = '1'
        result = self.run_launcher(['--methods', 'greedy,exact'])
        self.assertNotEqual(result.returncode, 0)
        attempt = read(self.output / 'launch-attempt.json')
        self.assertEqual(attempt['status'], 'failed')
        self.assertEqual(attempt['stages'][-1]['returncode'], 0)
        self.assertIn('Selection is incomplete', attempt['error'])
        self.assertTrue((self.output / 'selections/0/plan-approx/deployment-selection.json').is_file())
        self.assertFalse((self.output / 'selections/0/plan-exact/deployment-selection.json').exists())
        exact = read(self.output / 'selections/0/plan-exact/selection.json')
        self.assertEqual(exact['selection_status'], 'optimum_not_established')


if __name__ == '__main__':
    unittest.main()
