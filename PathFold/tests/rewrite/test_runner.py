"""Contract tests for the regression gate; no graph, build or temp files needed."""
import importlib.util
import unittest
import sys
from pathlib import Path
from unittest.mock import patch

spec = importlib.util.spec_from_file_location('rewrite_runner', Path(__file__).with_name('run.py'))
runner = importlib.util.module_from_spec(spec)
spec.loader.exec_module(runner)
sys.path.insert(0, str(Path(__file__).resolve().parent))
from checks import equal, assert_index_read


class RegressionGateTests(unittest.TestCase):
    def test_numeric_comparison_preserves_large_integers_and_duplicates(self):
        self.assertFalse(equal(2**62, 2**62 + 1))
        self.assertFalse(equal(True, 1))
        self.assertFalse(equal([[1], [1]], [[1]]))
        self.assertTrue(equal(1e8, 1e8 + 1e-7))
        self.assertFalse(equal(1e8, 1e8 + .01))

    def test_explored_but_unused_index_is_a_failure(self):
        inventory = [['N', 'fill_N_count', 'node', '[materializedCount]']]
        with self.assertRaises(AssertionError):
            assert_index_read('Successfully applied index rewrite\nLogical Plan:\nSCAN[N.id]', inventory, 'Q')
        self.assertEqual(assert_index_read(
            'Successfully applied index rewrite\nLogical Plan:\nSUM(N.materializedCount)',
            inventory, 'Q'), ['materializedCount'])

    def test_bi13_requires_the_parameter_index(self):
        with self.assertRaises(AssertionError):
            assert_index_read('Successfully applied\nLogical Plan:\nSUM(N.other)',
                              [['N', 'fill', 'node', '[other]']], 'BI13')

    def test_full_coverage(self):
        cases = runner.choose(['bi', 'lsqb', 'finbench', 'hetionet'])
        self.assertEqual(len(cases), 90)
        self.assertEqual(len({(c['workload'], c['query']) for c in cases}), 52)
        self.assertEqual(len(runner.choose(['bi'])), 40)

    def test_unknown_query_and_cross_workload_case_fail(self):
        for workloads, queries, ids in [(['bi'], ['BI1'], None),
                                       (['bi'], None, ['lsqb-Q2-0']),
                                       ([], None, None)]:
            with self.assertRaises(ValueError):
                runner.choose(workloads, queries, ids)

    def test_case_selection_keeps_bound_parameters(self):
        cases = runner.choose(['bi'], ['bi13'], ['bi-BI13-2'])
        self.assertEqual(len(cases), 1)
        self.assertIn('endDate', cases[0]['parameters'])

    def test_large_speedup_loss_is_a_failure_even_when_stable(self):
        policy = {'retained_speedup_fraction': .8, 'cases': {
            'q': {'speedup': 15, 'require_stable': True, 'deferred': False}}}
        self.assertTrue(runner.performance_failures(
            [{'case_id': 'q', 'speedup': 2, 'stable': True}], policy))
        self.assertEqual(runner.performance_failures(
            [{'case_id': 'q', 'speedup': 14, 'stable': True}], policy), [])
        self.assertTrue(runner.performance_failures(
            [{'case_id': 'q', 'speedup': 14, 'stable': False}], policy))

    def test_known_unstable_does_not_excuse_further_regression(self):
        policy = {'retained_speedup_fraction': .8, 'cases': {
            'q': {'speedup': 1.1, 'require_stable': False, 'deferred': False}}}
        self.assertEqual(runner.performance_failures(
            [{'case_id': 'q', 'speedup': 1.1, 'stable': False}], policy), [])
        self.assertTrue(runner.performance_failures(
            [{'case_id': 'q', 'speedup': .5, 'stable': False}], policy))

    def test_deferred_only_applies_to_performance_gate(self):
        policy = {'retained_speedup_fraction': .8, 'cases': {
            'q': {'speedup': 1, 'require_stable': False, 'deferred': True}}}
        self.assertEqual(runner.performance_failures(
            [{'case_id': 'q', 'speedup': .1, 'stable': False}], policy), [])

    def test_wrong_build_checkout_rejected(self):
        with patch.object(Path, 'exists', return_value=True), patch.object(
                Path, 'read_text', return_value='CMAKE_HOME_DIRECTORY:INTERNAL=/wrong/checkout\n'):
            with self.assertRaises(ValueError):
                runner.check_build_source(Path('/build'))

    def test_path_outside_work_dir_rejected(self):
        with patch.dict(runner.os.environ, PATHFOLD_WORK_DIR='/data/work'):
            with self.assertRaises(ValueError):
                runner.disk_path(Path('/tmp/rewrite-test'))

    def test_path_inside_work_dir_accepted(self):
        with patch.dict(runner.os.environ, PATHFOLD_WORK_DIR='/data/work'):
            self.assertEqual(runner.disk_path(Path('/data/work/run')), Path('/data/work/run'))


if __name__ == '__main__':
    unittest.main()
