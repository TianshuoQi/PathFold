from fractions import Fraction as F
from pathlib import Path
import tempfile
import unittest

from selection.report import report
from selection.select import read, save


class WeightedBenchmarkReportTests(unittest.TestCase):
    def test_ranked_methods_and_unproved_exact_keep_missing_results_explicit(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            methods = ['frequency-first', 'single-gain-density']
            selections = [dict(budget_bytes=10, method=method, storage_bytes='5',
                               complete_plan_cost='12', complete_plan_gain='8',
                               gain_ratio_to_complete_plan_optimum='1', selection_status='completed')
                          for method in methods]
            selections.append(dict(budget_bytes=10, method='plan-exact',
                                   selection_status='optimum_not_established', reason='timeout'))
            save(root / 'selection/selection-summary.json', selections)
            manifest = [dict(budget_bytes=10, method=method, measurement_directory=str(root / method))
                        for method in methods + ['plan-exact']]
            save(root / 'deployment-manifest.json', manifest)
            for method in methods:
                save(root / method / 'deployment-report.json', dict(status='complete', selected=['v'],
                    storage_bytes=5, weighted_policy_seconds='2', full_workload_speedup='2',
                    per_template={'q': dict(weight='100', policy_seconds='2')}))
            # No exact deployment exists; even a stale manifest must not read it.
            rows = report(root)
            self.assertEqual(len(rows), 3)
            self.assertTrue(all(row['gain_ratio_to_complete_plan_optimum'] is None for row in rows))
            exact = next(row for row in rows if row['method'] == 'plan-exact')
            self.assertIsNone(exact['complete_plan_gain'])
            self.assertIsNone(exact['weighted_total_seconds'])
            self.assertEqual(exact['selection_status'], 'optimum_not_established')

    def test_only_incomplete_exact_can_be_reported_without_any_deployment(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            save(root / 'selection/selection-summary.json', [dict(
                budget_bytes=10, method='plan-exact', selection_status='optimum_not_established')])
            row = report(root)[0]
            self.assertIsNone(row['selected_count'])
            self.assertIsNone(row['estimated_weighted_query_cost'])
            self.assertEqual(len(read(root / 'summary.json')['results']), 1)

    def test_nonuniform_counts_are_not_divided_by_old_repeat_count(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            save(root / 'selection/selection-summary.json', [{
                'budget_bytes': 10, 'method': 'plan-approx', 'storage_bytes': '5',
                'complete_plan_cost': '12/101'}])
            save(root / 'deployment-manifest.json', [{
                'budget_bytes': 10, 'method': 'plan-approx',
                'measurement_directory': str(root / 'deployment')}])
            measurement = {'status': 'complete', 'selected': ['v'], 'storage_bytes': 4,
                'weighted_policy_seconds': '3/2', 'full_workload_speedup': '2',
                'per_template': {'hot': {'weight': '100', 'policy_seconds': '1'},
                                 'cold': {'weight': '1', 'policy_seconds': '1/2'}}}
            save(root / 'deployment/deployment-report.json', measurement)
            row = report(root)[0]
            self.assertEqual(F(row['weighted_total_seconds']), F('3/2'))
            self.assertEqual(F(row['history_executions']), 101)
            self.assertEqual(F(row['mean_query_ms']), F(1500, 101))
            measurement['status'] = 'partial'
            save(root / 'deployment/deployment-report.json', measurement)
            with self.assertRaisesRegex(ValueError, 'incomplete'):
                report(root)
