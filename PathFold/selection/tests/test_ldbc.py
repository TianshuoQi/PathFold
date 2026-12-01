import unittest
import tempfile
from pathlib import Path

from selection.ldbc import choose_requests, selected_scratch_schema, exclude_workload
from selection.ldbc_audit import assigned_field, path_weight
from selection.ldbc_run import _run_locked
from selection.history import save
from fractions import Fraction


class LdbcProtocolTests(unittest.TestCase):
    def test_exclusion_removes_objective_and_requests_but_keeps_shared_candidates(self):
        candidates = [{'id': 'shared', 'requires': ['helper']}, {'id': 'helper'}]
        problem = {'candidates': candidates, 'queries': [
            {'id': 'q15', 'frequency': '3/2'}, {'id': 'q19', 'frequency': '7/3'}]}
        requests = [{'template_id': 'bi15a', 'shared_query_id': 'q15', 'weight': '3/2'},
                    {'template_id': 'bi19', 'shared_query_id': 'q19', 'weight': '7/3'}]
        auto, manual, retained, excluded = exclude_workload(problem, problem, requests, ['bi15'])
        self.assertEqual(excluded, ['bi15a'])
        self.assertEqual(retained, requests[1:])
        for filtered in (auto, manual):
            self.assertEqual(filtered['queries'], problem['queries'][1:])
            self.assertEqual(filtered['candidates'], candidates)
        self.assertEqual(len(problem['queries']), 2)
        with self.assertRaisesRegex(ValueError, 'Unknown excluded'):
            exclude_workload(problem, problem, requests, ['bi150'])
        with self.assertRaisesRegex(ValueError, 'entire workload'):
            exclude_workload(problem, problem, requests, ['bi15', 'bi19'])

    def test_manual_build_keeps_its_nonzero_default(self):
        schema = ['ALTER TABLE `KNOWS` ADD `weight` DOUBLE;',
                  'ALTER TABLE `KNOWS` ADD `bi20_weight` DOUBLE;']
        builds = {'manual': {'commands': ['ALTER TABLE KNOWS ADD IF NOT EXISTS bi20_weight DOUBLE DEFAULT 10000000000000.0']}}
        self.assertEqual(selected_scratch_schema(schema, builds, ['manual']), schema[:1])
        self.assertEqual(selected_scratch_schema(schema, builds, []), schema)
        self.assertEqual(len(schema), 2)

    def test_unresolved_attempt_cannot_start_another_campaign(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            save(root / 'session.json', {})
            save(root / 'unique-policies.json', [{'id': 'baseline', 'selected_count': 0}])
            save(root / 'execution-status.json', {'baseline': {'status': 'running'}})
            with self.assertRaisesRegex(RuntimeError, 'refuse duplicate'):
                _run_locked(root)

    def test_parameter_sampling_preserves_total_query_weight(self):
        pool = {'requests': [{'id': f'{sid}-{i}', 'shared_query_id': sid, 'weight': '999'}
                             for sid in ('a', 'b') for i in (3, 1, 2)]}
        problem = {'queries': [{'id': 'a', 'frequency': '10/3'}, {'id': 'b', 'frequency': '2/7'}]}
        chosen = choose_requests(pool, problem, 2)
        self.assertEqual([r['id'] for r in chosen], ['a-1', 'a-2', 'b-1', 'b-2'])
        for q in problem['queries']:
            self.assertEqual(sum(Fraction(r['weight']) for r in chosen if r['shared_query_id'] == q['id']),
                             Fraction(q['frequency']))
        self.assertEqual(pool['requests'][0]['weight'], '999')

    def test_audit_binds_written_and_read_weight(self):
        self.assertEqual(assigned_field(['MATCH ()-[k:KNOWS]->() SET k.`weight_bi19` = 1.0']), 'weight_bi19')
        self.assertEqual(path_weight('MATCH ()-[p:KNOWS* WSHORTEST(`iv_weight`)(r,n| WHERE true)]-()'), 'iv_weight')
        with self.assertRaises(ValueError):
            assigned_field(['SET r.a = 1', 'SET r.b = 2'])
        with self.assertRaises(ValueError):
            path_weight('WSHORTEST(a) WSHORTEST(b)')


if __name__ == '__main__':
    unittest.main()
