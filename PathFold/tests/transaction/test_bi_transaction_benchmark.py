"""Check benchmark contract, history selection, and aggregate throughput math."""
import json
from pathlib import Path
import tempfile
import unittest

import benchmark_bi_transactions as benchmark


class BenchmarkTest(unittest.TestCase):
    def test_only_18_maintainable_indexes_and_their_setup(self):
        config = benchmark.maintainable_definitions('2012-11-30')
        self.assertEqual(len(config['targets']), 18)
        self.assertEqual(len([b for b in config['build'] if b['target']]), 18)
        statements = '\n'.join(b['sql'] for b in config['build'])
        for excluded in ('BI4_MESSAGE_COUNT', 'bi4MaxCountryMemberCount', 'bi20_weight'):
            self.assertNotIn(excluded, statements)
        self.assertIn('ROOT_POST', statements)
        self.assertIn('weight_bi19', statements)

    def test_contiguous_prefix_keeps_warmup_and_its_dependencies(self):
        with tempfile.TemporaryDirectory() as temp:
            source, dest = Path(temp) / 'source.jsonl', Path(temp) / 'selected.jsonl'
            rows = [dict(id=str(i), sequence=i, kind='create' if i < 2 else 'delete',
                         operations=[dict(op='delete_vertex')]) for i in range(5)]
            source.write_text(''.join(json.dumps(row) + '\n' for row in rows))
            selected = benchmark.select_history(source, dest, limit=2, warmup=2)
            self.assertEqual([json.loads(row)['id'] for row in dest.read_text().splitlines()], ['0', '1', '2', '3'])
            self.assertEqual(selected['measured_by_kind'], {'delete': 2})
            self.assertEqual(selected['measured'], 2)
            with self.assertRaises(ValueError):
                benchmark.select_history(source, dest, limit=5, warmup=1)

    def test_out_of_order_history_rejected(self):
        with tempfile.TemporaryDirectory() as temp:
            source, dest = Path(temp) / 'source', Path(temp) / 'dest'
            source.write_text('\n'.join(json.dumps(dict(id=str(i), sequence=i, kind='x',
                                                    operations=[{}])) for i in (2, 1)))
            with self.assertRaisesRegex(ValueError, 'increasing'):
                benchmark.select_history(source, dest, limit=0, warmup=0)

    def test_tps_uses_reciprocal_of_mean_not_mean_of_reciprocals(self):
        rows = [dict(total_ns=1_000_000_000, maintenance_ns=200_000_000,
                     pure_transaction_ns=800_000_000, commit_ns=1),
                dict(total_ns=3_000_000_000, maintenance_ns=800_000_000,
                     pure_transaction_ns=2_200_000_000, commit_ns=1)]
        result = benchmark.timing_metrics(rows)
        self.assertEqual(result['tps_total'], .5)
        self.assertAlmostEqual(result['tps_pure_estimate'], 2 / 3)
        self.assertEqual(result['maintenance_ns'], 1_000_000_000)
        self.assertEqual(result['mean_total_us'], 2_000_000)
        rows[0]['maintenance_ns'] += 1
        with self.assertRaises(ValueError):
            benchmark.timing_metrics(rows)


if __name__ == '__main__':
    unittest.main()
