import copy
from fractions import Fraction as F
from pathlib import Path
import sys
import unittest

from selection.history import replay_total, valid_raw_timing


class ReweightedHistoryTest(unittest.TestCase):
    def test_weighted_total_uses_execution_count_and_reports_mean(self):
        result = replay_total([{'query': 'hot', 'seconds': '1/1000'},
                               {'query': 'cold', 'seconds': '1/10'}],
                              {'hot': 900, 'cold': 100})
        self.assertEqual(F(result['weighted_seconds']), F('10.9'))
        self.assertEqual(F(result['mean_ms']), F('10.9'))
        self.assertEqual(result['covered_executions'], 1000)

    def test_missing_hot_query_cannot_be_reported_as_complete_total(self):
        result = replay_total([{'query': 'hot', 'seconds': None},
                               {'query': 'cold', 'seconds': '1/10'}],
                              {'hot': 900, 'cold': 100})
        self.assertEqual(result['status'], 'missing_plan_timings')
        self.assertIsNone(result['weighted_seconds'])
        self.assertIsNone(result['mean_ms'])
        self.assertEqual(result['covered_executions'], 100)
        self.assertEqual(F(result['covered_weighted_seconds']), 10)

    def test_duplicate_or_omitted_query_is_rejected(self):
        with self.assertRaises(ValueError):
            replay_total([{'query': 'q', 'seconds': '1'}, {'query': 'q', 'seconds': '1'}], {'q': 2})
        with self.assertRaises(ValueError):
            replay_total([{'query': 'q', 'seconds': '1'}], {'q': 2, 'other': 3})

    def test_raw_timing_requires_same_text_result_and_complete_samples(self):
        signature = [1, 'correct-result', 'correct-schema']
        request = {'queries': [{'cypher': 'RETURN 1'}], 'runs': 3,
                   'index_rewrite_policy': 'explicit_reads_without_implicit_fill_rewrite_v1'}
        samples = [{'phase': 'timed', 'ok': True, 'elapsed_ms': x,
                    'row_count': 1, 'result_sha256': signature[1], 'schema_sha256': signature[2]}
                   for x in ['1', '3', '2']]
        raw = {'complete': True, 'process_status': 0, 'queries': [{'ok': True, 'samples': samples}]}
        self.assertEqual(F(valid_raw_timing(raw, request, 'RETURN 1', signature)['seconds']), F('0.002'))
        with self.assertRaisesRegex(ValueError, 'different_query_text'):
            valid_raw_timing(raw, request, 'RETURN 2', signature)
        bad = copy.deepcopy(raw)
        bad['queries'][0]['samples'][0]['result_sha256'] = 'wrong'
        with self.assertRaisesRegex(ValueError, 'different_typed_result'):
            valid_raw_timing(bad, request, 'RETURN 1', signature)
        bad = copy.deepcopy(raw)
        bad['queries'][0]['samples'].pop()
        with self.assertRaisesRegex(ValueError, 'incomplete_timed_samples'):
            valid_raw_timing(bad, request, 'RETURN 1', signature)


if __name__ == '__main__':
    unittest.main()
