"""Pure controller tests: qualification cannot be bypassed by cheap/empty reads."""
import copy
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from myscripts import measure_index_pipeline as measure
from myscripts.index_pipeline_catalog import make_pipeline_catalog


def raw_query(qid, rows, *, runs=1, warmup=0, elapsed=10, online=()):
    result = {'id': qid, 'ok': True, 'rows': rows, 'columns': ['value'], 'types': [5],
        'samples': [{'phase': 'warmup' if i < warmup else 'timed', 'ok': True,
                     'elapsed_ms': elapsed * (1 + i % 3), 'row_count': len(rows),
                     'result_sha256': measure.runtime.fingerprint(rows),
                     'schema_sha256': 'a' * 64} for i in range(warmup + runs)]}
    if online:
        result.update(cost_scope='sequential_complete_request',
                      online_commands_sha256=measure.runtime.fingerprint(list(online)))
    return result


class FakeGuard:
    digest = 'b' * 64

    def __init__(self, runner):
        pass

    def verify(self, full=False):
        pass


class FakeRunner:
    def __init__(self, *, weight_mismatch=False, empty=False, fail_stem=None,
                 truncated=False, wrong_actual_set=False, missing_online_evidence=False):
        self.calls = []
        self.weight_mismatch, self.empty = weight_mismatch, empty
        self.fail_stem, self.truncated = fail_stem, truncated
        self.wrong_actual_set, self.missing_online_evidence = wrong_actual_set, missing_online_evidence

    def __call__(self, runner, database, queries, folder, stem, *, commands=(), runs=1,
                 warmup=0, max_rows=1000000, timeout=300, guard=None, resume=False, **kwargs):
        call = {'database': str(database), 'queries': copy.deepcopy(queries), 'commands': list(commands),
                'runs': runs, 'warmup': warmup, 'stem': stem, 'resume': resume}
        self.calls.append(call)
        rows = []
        for query in queries:
            qid = query['id']
            if qid == 'edge_count':
                values = [[1]]
            elif qid == 'unique_knows_endpoint_violations':
                values = []
            elif qid == 'weights':
                values = [[1, 2, 3.0, 4.0 if self.weight_mismatch else 3.0]]
            elif ' AS weight ORDER BY sourceId,targetId' in query['cypher']:
                values = [[1, 2, 5.0 if self.wrong_actual_set and stem == 'actual-set-weights' else 3.0]]
            else:
                values = [] if self.empty else [[3.0]]
            online = query.get('online_commands', [])
            row = raw_query(qid, values, runs=runs, warmup=warmup,
                            elapsed=100 if online else 10, online=online)
            if self.truncated and qid == 'weights':
                row['rows'] = []
            if self.missing_online_evidence and online:
                row.pop('cost_scope')
            rows.append(row)
        result = {'complete': True, 'process_status': 0, 'queries': rows}
        if self.fail_stem == stem:
            result.update(complete=False, process_status='timeout')
        folder.mkdir(parents=True, exist_ok=True)
        measure.runtime.dump(folder / (stem + '-input.json'), call)
        measure.runtime.dump(folder / (stem + '-output.json'), result)
        return result


class RequestAndEvidenceTests(unittest.TestCase):
    def test_arrivals_are_aggregated_and_pilot_coverage_is_not_extrapolated(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'requests.jsonl'
            records = [
                {'template_id': 'bi15a', 'parameters': {'person1Id': 1, 'person2Id': 2}, 'count': 7},
                {'template_id': 'bi15a', 'parameters': {'person1Id': 1, 'person2Id': 2}, 'count': 3},
                {'template_id': 'bi15a', 'parameters': {'person1Id': 3, 'person2Id': 4}, 'count': 20},
                {'template_id': 'bi15a', 'parameters': {'person1Id': 1, 'person2Id': 2},
                 'parameter_split': 'holdout', 'count': 1},
                {'template_id': 'bi3', 'parameters': {}, 'count': 1000},
            ]
            path.write_text('\n'.join(json.dumps(r) for r in records))
            all_rows, coverage = measure.load_requests([path], ['bi15a'])
            self.assertEqual(len(all_rows), 3)
            self.assertEqual(sorted(r['count'] for r in all_rows), [1, 10, 20])
            rows, coverage = measure.load_requests([path], ['bi15a'], 1)
            self.assertEqual(len(rows), 1)
            self.assertEqual(coverage['templates']['bi15a']['arrivals'], 31)
            self.assertEqual(coverage['templates']['bi15a']['unscheduled_arrivals'], 31 - rows[0]['count'])

    def test_partial_failed_duplicate_and_malformed_exports_are_rejected(self):
        row = raw_query('q', [[1, 2, 3.0]])
        good = {'complete': True, 'process_status': 0, 'queries': [row]}
        self.assertEqual(measure.successful_rows(good, ['q'])['q'], row)
        for changed in ({**good, 'complete': False}, {**good, 'process_status': 'timeout'},
                        {**good, 'queries': [row, row]}, {**good, 'queries': []},
                        {**good, 'queries': [{**row, 'ok': False}]}):
            with self.subTest(changed=changed):
                with self.assertRaises(measure.Unqualified):
                    measure.successful_rows(changed, ['q'])
        with self.assertRaisesRegex(measure.Unqualified, 'truncated'):
            measure.complete_export({**row, 'rows': []}, 3)

    def test_empty_and_missing_consumers_never_admit_equivalence(self):
        requests = [{'id': 'q', 'template_id': 'bi15a'}]
        empty = {'q': raw_query('q', [])}
        self.assertEqual(measure.compare_consumers(empty, empty, requests)['status'], 'unknown')
        nonempty = {'q': raw_query('q', [[-1.0]])}
        result = measure.compare_consumers(nonempty, nonempty, requests)
        self.assertEqual(result['status'], 'passed')
        self.assertEqual(result['existing_disconnected_bi15_instances'], 1)
        self.assertEqual(measure.compare_consumers(nonempty, {}, requests)['status'], 'unknown')
        different = {'q': raw_query('q', [[2.0]])}
        self.assertEqual(measure.compare_consumers(nonempty, different, requests)['status'], 'failed')

    def test_unknown_measurements_have_no_speedup_or_zero_substitution(self):
        requests = [{'id': 'q', 'count': 8}, {'id': 'missing', 'count': 2}]
        measured = {'q': {'status': 'passed', 'contract_id': 'full_request',
                          'baseline': {'seconds': '2'}, 'manual': {'seconds': '1'}}}
        result = measure.weighted_summary(measured, requests, contract_id='full_request')
        self.assertEqual(result['status'], 'unknown')
        self.assertEqual(result['observed_weighted_baseline_seconds'], '16')
        self.assertEqual(result['measured_arrivals'], 8)
        self.assertIsNone(result['speedup'])
        self.assertIsNone(result['weighted_saved_seconds'])
        with self.assertRaisesRegex(ValueError, 'mix'):
            measure.weighted_summary(measured, requests[:1], contract_id='consumer_only')

    def test_storage_shared_original_weight_is_only_free_for_consumer_contract(self):
        pipeline = make_pipeline_catalog()['pipelines']['bi20']
        growth = {'allocated_file_growth_bytes': 0, 'file_growth_bytes': {}, 'net_allocated_change_bytes': 0}
        full = measure.storage_estimate(pipeline, 'full_request', 100, growth)
        consumer = measure.storage_estimate(pipeline, 'consumer_only', 100, growth)
        self.assertEqual(full['cardinality_payload_estimate_bytes'], 813)
        self.assertEqual(full['conservative_budget_bytes'], 813 + 4096)
        self.assertEqual(full['allocated_file_growth_bytes'], 0)
        self.assertEqual(consumer['conservative_budget_bytes'], 0)
        self.assertEqual(consumer['charged_fields'], [])
        self.assertIn('mixed', full['evidence'])
        self.assertNotIn('value', full)


class CollectorMockTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.folder = Path(self.temporary.name)
        self.database = self.folder / 'source'
        self.database.mkdir()
        (self.database / 'data.bin').write_bytes(b'original immutable input')
        self.catalog = make_pipeline_catalog()
        self.catalog['pipelines'] = {'bi15a': self.catalog['pipelines']['bi15a']}
        self.requests = [{'id': 'bi15a-p1', 'template_id': 'bi15a', 'parameters': {'person1Id': 1, 'person2Id': 2},
                          'count': 17, 'parameter_split': 'train'}]

    def collect(self, fake=None, *, guard_type=FakeGuard, **kwargs):
        fake = fake or FakeRunner()
        with patch.object(measure.runtime, 'EngineGuard', guard_type), patch.object(measure.runtime, 'run_batch', fake):
            collector = measure.PipelineCollector(self.folder / 'unused-runner', self.database,
                self.folder / 'output', runs=3, warmup=1)
            report = collector.collect(self.catalog, self.requests, **kwargs)
        return report, fake

    def test_full_request_and_consumer_only_have_separate_clones_and_joint_samples(self):
        report, fake = self.collect()
        self.assertEqual(report['status'], 'finished')
        pipeline = report['pipelines']['bi15a']
        self.assertEqual(pipeline['status'], 'passed')
        self.assertTrue(report['source_unchanged'])
        self.assertTrue(report['engine_unchanged'])
        full, consumer = pipeline['contracts']['full_request'], pipeline['contracts']['consumer_only']
        self.assertEqual(full['summary']['speedup'], '10')
        self.assertEqual(consumer['summary']['speedup'], '1')
        self.assertEqual(full['measurements']['bi15a-p1']['baseline']['seconds'], '1/5')
        self.assertEqual(full['measurements']['bi15a-p1']['baseline']['sample_count'], 3)
        self.assertEqual(full['measurements']['bi15a-p1']['baseline']['warmup_count'], 1)
        online = [call for call in fake.calls if any(q.get('online_commands') for q in call['queries'])]
        self.assertEqual(len(online), 1)
        self.assertEqual(online[0]['stem'], 'full_request-bi15a-p1')
        self.assertEqual(online[0]['commands'], [])
        self.assertTrue(online[0]['database'].endswith('/baseline'))
        self.assertFalse(any(call['database'] == str(self.database) for call in fake.calls))
        self.assertFalse(any(call['resume'] for call in fake.calls))
        prereq = [c for c in fake.calls if c['stem'] == 'shared-original-prerequisite']
        self.assertEqual(len(prereq), 1)
        self.assertIn('consumer_only-manual', prereq[0]['database'])
        self.assertIn('original_set_vs_reference', pipeline['qualification'])

    def test_different_full_weights_block_all_timing_before_empty_consumers(self):
        report, fake = self.collect(FakeRunner(weight_mismatch=True, empty=True))
        row = report['pipelines']['bi15a']
        self.assertEqual(row['status'], 'failed')
        self.assertEqual(row['qualification']['manual_vs_reference']['mismatch_count'], 1)
        self.assertFalse(row['contracts'])
        self.assertFalse(any(c['runs'] > 1 for c in fake.calls))

    def test_actual_set_weights_must_also_match_read_only_reference(self):
        report, _ = self.collect(FakeRunner(wrong_actual_set=True))
        row = report['pipelines']['bi15a']
        self.assertEqual(row['status'], 'failed')
        self.assertEqual(row['qualification']['original_set_vs_reference']['status'], 'failed')
        self.assertFalse(row['contracts'])

    def test_truncated_export_and_timeouts_stay_unknown(self):
        report, _ = self.collect(FakeRunner(truncated=True))
        self.assertEqual(report['pipelines']['bi15a']['status'], 'unknown')
        self.assertIn('truncated', report['pipelines']['bi15a']['reason'])

    def test_only_empty_results_remain_unqualified_even_after_full_weight_equality(self):
        report, _ = self.collect(FakeRunner(empty=True))
        row = report['pipelines']['bi15a']
        self.assertEqual(row['status'], 'unknown')
        self.assertEqual(row['qualification']['manual_vs_reference']['status'], 'passed')
        self.assertEqual(row['qualification']['audit_consumers']['status'], 'unknown')
        self.assertFalse(row['contracts'])

    def test_timeout_in_weight_audit_records_raw_output_and_no_measurements(self):
        report, _ = self.collect(FakeRunner(fail_stem='audit-complete-weights'))
        row = report['pipelines']['bi15a']
        self.assertEqual(row['status'], 'unknown')
        self.assertIn('timeout', row['reason'])
        evidence = next(r for r in report['raw_runs'] if r['stem'] == 'audit-complete-weights')
        self.assertEqual(evidence['process_status'], 'timeout')
        self.assertTrue(Path(evidence['output']).is_file())

    def test_missing_complete_request_scope_cannot_be_used_as_baseline_cost(self):
        report, _ = self.collect(FakeRunner(missing_online_evidence=True))
        contracts = report['pipelines']['bi15a']['contracts']
        self.assertEqual(contracts['full_request']['summary']['status'], 'unknown')
        self.assertIsNone(contracts['full_request']['summary']['speedup'])
        self.assertEqual(contracts['consumer_only']['status'], 'passed')

    def test_qualification_only_never_reports_a_cost(self):
        report, fake = self.collect(qualification_only=True)
        row = report['pipelines']['bi15a']
        self.assertEqual(row['status'], 'qualified_unmeasured')
        self.assertFalse(row['contracts'])
        self.assertFalse(any(call['runs'] > 1 for call in fake.calls))

    def test_output_cannot_be_source_or_descendant(self):
        with self.assertRaisesRegex(ValueError, 'outside'):
            measure.PipelineCollector(self.folder / 'runner', self.database, self.database / 'logs')

    def test_engine_drift_revokes_every_previously_passing_cost(self):
        class ChangedEngine(FakeGuard):
            def verify(self, full=False):
                if full:
                    raise RuntimeError('Engine changed during collection')
        report, _ = self.collect(guard_type=ChangedEngine)
        self.assertEqual(report['status'], 'invalidated')
        self.assertEqual(report['admission_status'], 'invalidated')
        for contract in report['pipelines']['bi15a']['contracts'].values():
            self.assertEqual(contract['status'], 'invalidated')
            self.assertIsNone(contract['summary']['speedup'])
            self.assertEqual(contract['measurements']['bi15a-p1']['status'], 'invalidated')

    def test_source_change_revokes_every_previously_passing_cost(self):
        source = self.database
        class ChangedSource(FakeRunner):
            def __call__(self, *args, **kwargs):
                result = super().__call__(*args, **kwargs)
                (source / 'data.bin').write_bytes(b'externally changed test source')
                return result
        report, _ = self.collect(ChangedSource())
        self.assertEqual(report['status'], 'invalidated')
        self.assertFalse(report['source_unchanged'])
        self.assertEqual(report['pipelines']['bi15a']['status'], 'invalidated')


if __name__ == '__main__':
    unittest.main()
