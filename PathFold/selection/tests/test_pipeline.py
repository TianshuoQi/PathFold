import argparse
from pathlib import Path
import unittest
import tempfile

from selection.materialize import collector_arguments
from selection.pipeline import commands, interpreter


class WorkflowCommandTests(unittest.TestCase):
    def test_virtualenv_python_symlink_is_not_resolved(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'python'
            path.symlink_to('/usr/bin/python3')
            self.assertEqual(interpreter(str(path)), str(path))

    def test_storage_stage_does_not_time_all_rewrites_or_filter_candidates(self):
        args = argparse.Namespace(root=Path('/tmp/example-selection'), database=Path('/data/source'),
            runner=Path('/engine/benchmark'), resume=False)
        command = collector_arguments(args)
        self.assertIn('--materialize-only', command)
        self.assertNotIn('--candidate-allowlist', command)
        self.assertNotIn('--prune-baseline-dominated-plans', command)
        self.assertEqual(command[command.index('--backend') + 1], 'native')
        self.assertEqual(command[command.index('--max-views') + 1], '4')

    def test_pipeline_routes_every_stage_through_selection_package(self):
        args = argparse.Namespace(output=Path('/tmp/example-selection'), python='/usr/bin/python3',
            solver_python='/tmp/solver/bin/python', history=Path('/history.json'),
            database=Path('/data/source'), budgets='100,200', methods='greedy,exact')
        stages = commands(args)
        self.assertEqual([label for label, _ in stages], ['generate', 'materialize', 'estimate', 'select'])
        for _, command in stages:
            self.assertEqual(command[1:3], ['-m', 'selection'])
            self.assertNotIn('wiki', ' '.join(command))
        selection = stages[-1][1]
        self.assertEqual(selection[0], '/tmp/solver/bin/python')
        self.assertEqual(selection[selection.index('--methods') + 1], 'greedy,exact')
