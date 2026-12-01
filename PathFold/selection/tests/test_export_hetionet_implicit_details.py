"""Pure-file checks for the final-round exporter; no database is opened."""
import copy
import csv
import io
import json
from pathlib import Path
import tempfile
import unittest
from contextlib import redirect_stdout

from selection import export_hetionet_implicit_details as details
from selection import hetionet_implicit_campaign as campaign
from selection.select import METHODS, digest, save


class DetailExportTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.source = Path(self.temp.name) / 'campaign'
        self.root = self.source / 'final-round'
        self.root.mkdir(parents=True)
        self.cfg = {'runs': 5, 'warmup': 1, 'budgets_bytes': [0, 1000],
            'methods': list(METHODS), 'query_timeout_seconds': 600, 'engine_digest': 'fake-engine'}
        self.queries = [{'id': 'q' + str(i), 'model_query_id': 'model' + str(i),
            'cypher': 'RETURN ' + str(i), 'count': 3846 if i < 25 else 3850} for i in range(26)]
        self.builds = {'I-a': {'branches': [{'ddl': ['CREATE A;'], 'fill': 'FILL A;',
            'target': 'IVF_A', 'value_columns': ['v'], 'presence_column': None}],
            'commands': ['CREATE A;', 'FILL A;']}}
        save(self.source / 'workload.json', self.queries)
        save(self.source / 'plans/native-builds.json', self.builds)
        self.baseline = self.measurement(self.source / 'baseline', self.source / 'prepare/base-db', [], None)
        save(self.source / 'prepare/base-db-snapshot.json',
             details.load(self.source / 'baseline/database-snapshot.json'))
        self.folder = self.source / 'configurations/a'
        selected = ['I-a']
        self.indexed = self.measurement(self.folder / 'measurements', self.folder / 'database',
                                        selected, self.baseline)
        save(self.folder / 'selected.json', {'selected': selected, 'engine_digest': self.cfg['engine_digest'],
            'builds_sha256': digest(self.builds)})
        save(self.folder / 'build-complete.json', {'selected': selected, 'storage': {'I-a': {'value': 400}},
            'storage_bytes': 400, 'database_snapshot': campaign.database_snapshot(self.folder / 'database')})
        self.document = {'configuration': self.cfg, 'budget_round': {'source_campaign': str(self.source)},
            'baseline_weighted_total_ms': self.baseline['weighted_total_ms'], 'results': []}
        for budget in self.cfg['budgets_bytes']:
            for method in METHODS.values():
                result = self.indexed if budget else self.baseline
                self.document['results'].append({'budget_bytes': budget, 'method': method, 'status': 'passed',
                    'selected_count': 1 if budget else 0, 'selected': selected if budget else [],
                    'configuration_id': digest(selected)[:20] if budget else 'no-index',
                    'configuration_path': str(self.folder if budget else self.source / 'baseline'),
                    'estimated_storage_bytes': 512 if budget else 0, 'actual_storage_bytes': 400 if budget else 0,
                    'weighted_total_seconds': result['weighted_total_ms'] / 1000,
                    'weighted_average_ms': result['weighted_total_ms'] / 100000,
                    'speedup': self.baseline['weighted_total_ms'] / result['weighted_total_ms'],
                    'validated_queries': 26, 'queries_with_selected_target_in_plan': 26 if budget else 0})
        self.save_results()

    def save_results(self):
        save(self.root / 'results.json', self.document)

    def measurement(self, folder, database, selected, baseline):
        database.mkdir(parents=True)
        (database / 'schema').write_text('A fake snapshot, never opened by an engine.')
        snapshot = campaign.database_snapshot(database)
        save(folder / 'database-snapshot.json', snapshot)
        targets = campaign.targets(self.builds, selected)
        context = digest({'experiment': self.cfg, 'selected_targets': targets, 'database_snapshot': snapshot,
            'baseline_signatures': None if baseline is None else
            {qid: q['signature'] for qid, q in baseline['queries'].items()}})
        result = {'status': 'passed', 'failures': [], 'database': str(database),
            'implicit_rewrite': baseline is not None, 'validated_queries': 26, 'queries': {},
            'queries_with_selected_target_in_plan': 26 if selected else 0,
            'used_candidates_in_plans': selected}
        for query in self.queries:
            qid = query['id']
            samples = [{'phase': phase, 'ok': True, 'elapsed_ms': 2.0 if selected else 4.0,
                'row_count': 1, 'result_sha256': 'a' * 64, 'schema_sha256': 'b' * 64}
                for phase in ['warmup'] + ['timed'] * 5]
            raw_query = {'id': qid, 'ok': True, 'columns': ['count'], 'types': [3], 'samples': samples,
                'plan_capture_ok': True, 'plan_source': 'opened_database_catalog',
                'NEUG_DISABLE_INDEX_REWRITE': '0' if selected else '1', 'NEUG_INDEX_REWRITE_ALLOW_TARGETS': None,
                'catalog_directory': str(database), 'logical_plan': 'IVF_A.v' if selected else 'SCAN',
                'ready_fill_indexes': [{'table': 'IVF_A', 'state': 'READY', 'target_columns': ['v']}]
                    if selected else []}
            raw = {'complete': True, 'process_status': 0, 'queries': [raw_query]}
            request = {'database': str(database), 'queries': [{'id': qid, 'cypher': query['cypher'],
                'ordered': False, 'capture_logical_plan': True}], 'commands': [], 'runs': 5, 'warmup': 1,
                'max_rows': 100000, 'index_rewrite_policy': details.IMPLICIT_INDEX_REWRITE_POLICY
                    if selected else details.INDEX_REWRITE_POLICY}
            save(folder / (qid + '-input.json'), request)
            save(folder / (qid + '-output.json'), raw)
            save(folder / (qid + '-checkpoint.json'), {'key': details.fingerprint(
                [request, 600, context, self.cfg['engine_digest']]), 'result': raw})
            result['queries'][qid] = {**campaign.measured(raw, 5, 1),
                **campaign.verify_plan(raw_query, targets, bool(selected)), 'count': query['count'],
                'model_query_id': query['model_query_id'], 'result_matches_baseline': bool(selected),
                'samples': samples}
        result['weighted_total_ms'] = sum(q['count'] * q['median_ms'] for q in result['queries'].values())
        save(folder / 'validated.json', result)
        return result

    def test_exports_all_commands_and_counts_shared_samples_only_once(self):
        summary = details.export(self.root)
        self.assertEqual(summary['status'], 'passed', summary['failures'])
        self.assertEqual(summary['validated_passed_groups'], 8)
        self.assertEqual(summary['unique_configurations'], 2)
        self.assertEqual(summary['selected_union_candidates'], ['I-a'])
        self.assertEqual(summary['actual_samples'], {'timed': 260, 'warmup': 52, 'total': 312})
        with (self.root / 'query-results.csv').open() as stream:
            rows = list(csv.DictReader(stream))
        self.assertEqual(len(rows), 8 * 26)
        self.assertTrue(all(row['matched_result'] == 'True' for row in rows))
        indexed = [row for row in rows if row['budget_bytes'] == '1000']
        self.assertTrue(all(float(row['speedup']) == 2 for row in indexed))
        self.assertEqual(json.loads(indexed[0]['plan_mentioned_candidate_ids']), ['I-a'])
        text = (self.root / 'indexes/1000-plan-exact.cypher').read_text()
        self.assertIn('Budget bytes: 1000', text)
        self.assertIn('Actual charged storage bytes: 400', text)
        self.assertIn('CREATE A;\nFILL A;', text)
        self.assertIn('No indexes selected', (self.root / 'indexes/0-frequency-first.cypher').read_text())

    def test_actual_budget_violation_blocks_publication_and_exits_nonzero(self):
        deployed = details.load(self.folder / 'build-complete.json')
        deployed['storage']['I-a']['value'] = deployed['storage_bytes'] = 1001
        save(self.folder / 'build-complete.json', deployed)
        for row in self.document['results'][4:]:
            row['actual_storage_bytes'] = 1001
        self.save_results()
        with redirect_stdout(io.StringIO()):
            self.assertEqual(details.main(['--root', str(self.root)]), 1)
        summary = details.load(self.root / 'detail-summary.json')
        self.assertEqual(len(summary['failures']), 4)
        self.assertTrue(all('Actual storage exceeds budget' in f['error'] for f in summary['failures']))
        self.assertFalse((self.root / 'query-results.csv').exists())
        self.assertFalse((self.root / 'indexes').exists())

    def test_weighted_total_cannot_hide_inconsistent_query_medians(self):
        self.document['results'][4]['weighted_total_seconds'] += 1
        self.save_results()
        summary = details.export(self.root)
        self.assertEqual(summary['status'], 'failed')
        self.assertIn('Weighted seconds differs', summary['failures'][0]['error'])

    def test_changed_typed_result_rejected_even_when_stable_and_locally_consistent(self):
        folder = self.folder / 'measurements'
        raw = details.load(folder / 'q0-output.json')
        for sample in raw['queries'][0]['samples']:
            sample['schema_sha256'] = 'c' * 64
        raw['queries'][0]['types'] = [4]
        save(folder / 'q0-output.json', raw)
        checkpoint = details.load(folder / 'q0-checkpoint.json')
        checkpoint['result'] = raw
        save(folder / 'q0-checkpoint.json', checkpoint)
        validated = details.load(folder / 'validated.json')
        validated['queries']['q0'].update(campaign.measured(raw, 5, 1), samples=raw['queries'][0]['samples'])
        save(folder / 'validated.json', validated)
        summary = details.export(self.root)
        self.assertEqual(summary['status'], 'failed')
        self.assertIn('Typed result differs', summary['failures'][0]['error'])

    def test_unstable_sample_and_missing_raw_evidence_are_failures(self):
        folder = self.folder / 'measurements'
        raw = details.load(folder / 'q0-output.json')
        raw['queries'][0]['samples'][0]['result_sha256'] = 'c' * 64
        save(folder / 'q0-output.json', raw)
        checkpoint = details.load(folder / 'q0-checkpoint.json')
        checkpoint['result'] = raw
        save(folder / 'q0-checkpoint.json', checkpoint)
        summary = details.export(self.root)
        self.assertIn('stable in every', summary['failures'][0]['error'])
        (folder / 'q0-output.json').unlink()
        summary = details.export(self.root)
        self.assertTrue(summary['failures'])
        self.assertFalse((self.root / 'query-results.csv').exists())

    def test_incomplete_grid_and_failed_rows_are_never_exported_as_success(self):
        self.document['results'].pop()
        self.save_results()
        summary = details.export(self.root)
        self.assertIn('each expected budget/method', summary['failures'][0]['error'])
        self.document['results'].append(copy.deepcopy(self.document['results'][-1]))
        self.document['results'][-1]['method'] = 'single-gain-density'
        self.document['results'][-1]['status'] = 'actual_storage_budget_exceeded'
        self.save_results()
        summary = details.export(self.root)
        self.assertIn('Configuration status is actual_storage_budget_exceeded', summary['failures'][0]['error'])

    def test_snapshot_change_invalidates_cached_measurements(self):
        (self.folder / 'database/schema').write_text('Changed since measurement')
        summary = details.export(self.root)
        self.assertIn('Owned deployment changed', summary['failures'][0]['error'])


if __name__ == '__main__':
    unittest.main()
