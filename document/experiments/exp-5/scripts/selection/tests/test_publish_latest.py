import unittest

from selection.publish_latest import normalize


class PublicationGate(unittest.TestCase):
    def record(self, **changes):
        return {'status': 'complete', 'method': 'plan-approx', 'budget_bytes': '1048576',
                'selected_count': 1, 'storage_bytes': 8192, 'requests': 2, 'mismatches': [],
                'weighted_baseline_ms': 100, 'weighted_selected_ms': 50, **changes}

    def test_weighted_mean_uses_history_count_not_request_count(self):
        row = normalize('fixture', self.record(), 10)
        self.assertEqual(row['baseline_mean_ms'], 10)
        self.assertEqual(row['selected_mean_ms'], 5)
        self.assertEqual(row['speedup'], 2)

    def test_failed_or_wrong_result_never_publishes_latency_or_speedup(self):
        for status in ('execution_failed', 'result_mismatch', 'over_budget', 'incomplete'):
            with self.subTest(status=status):
                row = normalize('fixture', self.record(status=status, mismatches=['q2']), 10)
                self.assertIsNone(row['selected_mean_ms'])
                self.assertIsNone(row['speedup'])
                self.assertEqual(row['qualified_requests'], 1)
        row = normalize('fixture', self.record(status='execution_failed', weighted_selected_ms=None), 10)
        self.assertIsNone(row['selected_mean_ms'])

    def test_bi_means_are_already_normalized_and_manual_has_no_budget(self):
        row = normalize('ldbc-bi', self.record(status='measured', baseline_weighted_mean_ms=20,
            weighted_mean_ms=4, budget_bytes=None), 971000)
        self.assertEqual(row['selected_mean_ms'], 4)
        self.assertEqual(row['speedup'], 5)
        self.assertIsNone(row['budget_bytes'])


if __name__ == '__main__':
    unittest.main()
