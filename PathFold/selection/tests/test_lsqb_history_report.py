from fractions import Fraction
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from selection.history import sha
from selection.lsqb_history_report import collect
from selection.select import save


class HistoryPublicationTests(unittest.TestCase):
    cfg = {'budgets': [100], 'methods': ['greedy', 'exact'], 'runs': 3,
           'warmup': 1, 'engine_digest': 'same-engine'}

    def fixture(self, root):
        for profile, counts in [('uniform', {'q1': 5, 'q2': 5}),
                                ('hotspot', {'q1': 9, 'q2': 1})]:
            folder = root / profile
            save(folder / 'experiment.json', self.cfg)
            trace = folder / 'trace.json'
            save(trace, list(counts))
            save(folder / 'prepare/history-design.json', {'distribution': profile,
                'frequency_design_uses_timings': False, 'trace_file': str(trace),
                'trace_sha256': sha(trace), 'counts': counts, 'total_requests': 10})
            save(folder / 'prepare/job.json', {'queries': [{'id': q,
                'executions': [{'id': q, 'count': n}]} for q, n in counts.items()]})
            save(folder / 'plans/generation-summary.json', {'candidate_count': 1,
                'pending_plan_count': 2, 'budget_admission': {}})
            save(folder / 'estimated/problem.json', {'candidates': [{'id': 'v'}],
                'queries': [{'id': q, 'frequency': str(Fraction(n, 10)),
                            'baseline_cost': 10, 'plans': []} for q, n in counts.items()],
                'execution_policy': {'runtime_measurements_used_for_selection': False}})
            save(folder / 'selection/selection-summary.json', [
                {'budget_bytes': 100, 'method': m} for m in ('plan-approx', 'plan-exact')])
            for method in ('plan-approx', 'plan-exact'):
                save(folder / 'selection/100' / method / 'selection.json', {
                    'statistics': {'status': 'OPTIMAL', 'strict_improvement_status': 'INFEASIBLE'}})
                save(folder / 'selection/100' / method / 'deployment-selection.json', {
                    'selected': ['v'], 'query_plans': [{'query': q, 'plan': 'p'} for q in counts]})
            save(folder / 'baseline/completed.json', {'q1': {'median_ms': 2}, 'q2': {'median_ms': 10}})
            good = {'status': 'complete', 'method': 'plan-approx', 'budget_bytes': 100,
                    'weighted_selected_ms': counts['q1'] + 4 * counts['q2'],
                    'history_count': 10, 'requests': 2, 'qualified_requests': 2,
                    'mismatches': [], 'selected_count': 1, 'storage_bytes': 50, 'directory': str(folder)}
            save(folder / 'measurement/results.json', [good, dict(good, method='plan-exact',
                status='over_budget', weighted_selected_ms=None, history_count=0, requests=0,
                qualified_requests=0, storage_bytes=101)])
            save(folder / 'manual/results.json', [dict(good, method='fixed-manual', budget_bytes=None)])

    def test_weighted_means_and_failed_cases_are_separate(self):
        with tempfile.TemporaryDirectory() as tmp, patch('selection.lsqb_history_report.config', return_value=self.cfg):
            root = Path(tmp)
            self.fixture(root)
            report = collect(root)
            uniform, failed, manual, hot = report['rows'][:4]
            self.assertEqual(uniform['baseline_mean_ms'], 6)
            self.assertEqual(uniform['selected_mean_ms'], 2.5)
            self.assertEqual(hot['baseline_mean_ms'], 2.8)
            self.assertEqual(hot['selected_mean_ms'], 1.3)
            self.assertIsNone(failed['selected_mean_ms'])
            self.assertIsNone(failed['speedup'])
            self.assertIsNone(failed['simulated_total_seconds'])

    def test_selection_frequency_mismatch_is_rejected(self):
        with tempfile.TemporaryDirectory() as tmp, patch('selection.lsqb_history_report.config', return_value=self.cfg):
            root = Path(tmp)
            self.fixture(root)
            path = root / 'hotspot/estimated/problem.json'
            model = json.loads(path.read_text())
            model['queries'][0]['frequency'] = '1/2'
            save(path, model)
            with self.assertRaisesRegex(ValueError, 'Selection weights'):
                collect(root)

    def test_uncertified_exact_result_cannot_be_published(self):
        with tempfile.TemporaryDirectory() as tmp, patch('selection.lsqb_history_report.config', return_value=self.cfg):
            root = Path(tmp)
            self.fixture(root)
            save(root / 'uniform/selection/100/plan-exact/selection.json', {
                'statistics': {'status': 'FEASIBLE', 'strict_improvement_status': 'UNKNOWN'}})
            with self.assertRaisesRegex(ValueError, 'optimality certificate'):
                collect(root)


if __name__ == '__main__':
    unittest.main()
