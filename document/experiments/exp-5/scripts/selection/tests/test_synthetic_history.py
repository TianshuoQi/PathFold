from collections import Counter
from fractions import Fraction
import json
from pathlib import Path
import tempfile
import unittest

from selection.synthetic_history import design_history, write_history


class SyntheticHistoryTests(unittest.TestCase):
    def setUp(self):
        self.queries = [{'id': f'q{i}', 'cypher': f'RETURN {i}', 'parameter_types': {}}
                        for i in range(1, 10)]

    def test_exact_total_positive_support_and_frequency_normalization(self):
        for distribution in ('uniform', 'hotspot'):
            history, design, sequence = design_history(self.queries, distribution=distribution)
            self.assertEqual(sum(design['counts'].values()), 100000)
            self.assertEqual(Counter(sequence), design['counts'])
            self.assertEqual(sum(Fraction(f) for f in design['frequencies'].values()), 1)
            self.assertTrue(all(n > 0 for n in design['counts'].values()))
            self.assertEqual({k: v[0]['count'] for k, v in history.items()}, design['counts'])
            if distribution == 'uniform':
                self.assertEqual(set(design['counts'].values()), {11111, 11112})
            else:
                self.assertEqual(sum(design['counts'][q] for q in design['hot_queries']), 80000)

    def test_reproducible_seed_and_independence_from_latency_or_input_order(self):
        result = design_history(self.queries, distribution='hotspot')
        changed = [dict(q, latency_ms=1000) for q in reversed(self.queries)]
        other = design_history(changed, distribution='hotspot')
        self.assertEqual(result, other)
        self.assertNotEqual(result[2], design_history(self.queries, distribution='hotspot', seed=7)[2])

    def test_trace_matches_aggregated_history(self):
        with tempfile.TemporaryDirectory() as tmp:
            history, design = write_history(tmp, self.queries, distribution='uniform', total=90)
            rows = [json.loads(line) for line in (Path(tmp) / 'history-trace.jsonl').read_text().splitlines()]
            self.assertEqual([r['sequence'] for r in rows], list(range(90)))
            self.assertEqual(Counter(r['query_id'] for r in rows), design['counts'])
            self.assertEqual(len(design['trace_sha256']), 64)

    def test_invalid_or_parameterized_histories_are_rejected(self):
        for changes in ({'total': 0}, {'total': True}, {'distribution': 'invalid'}):
            with self.assertRaises(ValueError):
                design_history(self.queries, **{'distribution': 'uniform', **changes})
        with self.assertRaises(ValueError):
            design_history([dict(self.queries[0], parameter_types={'id': 'INT64'})], distribution='uniform')


if __name__ == '__main__':
    unittest.main()
