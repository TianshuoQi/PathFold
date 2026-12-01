from pathlib import Path
import json
from types import SimpleNamespace
import tempfile
import unittest
from unittest.mock import Mock, patch

from selection.indexed_workload import (source_inputs, make_job, archive_history, sampling_query,
                                       parameter_types, validate_manual_parameters,
                                       functional_contracts)
from selection.indexed import measured, measure_requests, query_job, ROOT
from myscripts.measure_index_runtime import run_batch


class IndexedInputs(unittest.TestCase):
    def test_automatic_lsqb_workload_does_not_omit_queries_without_manual_indexes(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            for qid in ('q1', 'q3', 'q5', 'q9'):
                path = root / 'baseline' / 'lsqb' / qid / 'query.cypher'
                path.parent.mkdir(parents=True)
                path.write_text('MATCH (n:Person) RETURN count(*) AS count;')
            inputs = source_inputs('lsqb', root, include_q5=True, automatic_only=True)
            self.assertEqual([q['id'] for q in inputs['queries']], ['q1', 'q3', 'q5', 'q9'])
            self.assertEqual(inputs['manual_builds'], {})
            self.assertTrue(inputs['automatic_only'])
            self.assertEqual(len(inputs['source_files_sha256']), 4)
            self.assertTrue(all('manual_cypher' not in q for q in inputs['queries']))
            without_q5 = source_inputs('lsqb', root, automatic_only=True)
            self.assertEqual([q['id'] for q in without_q5['queries']], ['q1', 'q3', 'q9'])
            self.assertEqual(without_q5['exclusions'][0]['query_id'], 'q5')

    def test_functional_contracts_require_full_validated_counts(self):
        jobs = [{'id': 'fd', 'relationship_type': 'R', 'expected_edges': 3}]
        def result(values):
            return {'complete': True, 'process_status': 0,
                    'queries': [{'id': 'fd', 'ok': True, 'rows': [values]}]}
        self.assertEqual(functional_contracts(jobs, result([3, 3, 1])), [{
            'types': ['R'], 'unique_endpoints': True,
            'at_most_one_outgoing': True, 'at_most_one_incoming': False}])
        self.assertEqual(functional_contracts(jobs, result([3, 1, 1])), [])
        for values in ([2, 2, 2], [3, None, 1], [3, True, 1], [3, -1, 1]):
            with self.subTest(values=values), self.assertRaises(ValueError):
                functional_contracts(jobs, result(values))
        with self.assertRaises(ValueError):
            functional_contracts(jobs, {'complete': False, 'queries': []})
        with self.assertRaises(ValueError):
            functional_contracts(jobs, {'complete': True, 'queries': []})

    def test_shared_manual_object_is_charged_once_and_q5_scope_is_explicit(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            for qid in ('q1', 'q3', 'q5'):
                for mode in ('baseline', 'optimized', 'index'):
                    path = root / mode / 'lsqb' / qid
                    path.mkdir(parents=True)
                    (path / ('index.cypher' if mode == 'index' else 'query.cypher')).write_text(
                        'ALTER TABLE Person ADD cnt INT64;' if mode == 'index' else 'MATCH (n:Person) RETURN count(*) AS count')
            inputs = source_inputs('lsqb', root)
            self.assertEqual([q['id'] for q in inputs['queries']], ['q1', 'q3'])
            self.assertEqual(len(inputs['manual_builds']), 1)
            self.assertEqual(inputs['exclusions'][0]['query_id'], 'q5')
            self.assertEqual(len(source_inputs('lsqb', root, include_q5=True)['queries']), 3)

    def test_runtime_parameters_in_build_are_rejected_but_literals_are_legal(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            for mode in ('baseline', 'optimized', 'index'):
                path = root / mode / 'finbench' / ('tcr6' if mode == 'index' else '')
                path.mkdir(parents=True)
                (path / ('index.cypher' if mode == 'index' else 'tcr-6.cypher')).write_text(
                    'FILL Account(x) FROM (MATCH (a:Account {id: $id}) RETURN a.id, 1)' if mode == 'index'
                    else 'MATCH (a:Account {id: $id}) RETURN a.id')
            with self.assertRaisesRegex(ValueError, 'runtime parameter'):
                source_inputs('finbench', root)

    def test_history_keeps_runtime_filters_and_multiple_output_interfaces(self):
        original = 'MATCH (a:A {id: $id})-[e:R]->(b:A) WHERE e.t > $start_time RETURN count(*), sum(e.x)'
        inputs = {'dataset': 'finbench', 'exclusions': [], 'queries': [
            {'id': 'q', 'cypher': original, 'parameter_types': parameter_types(original),
             'manual_cypher': 'RETURN 0', 'manual_requires': ['manual']}]}
        history = {'q': [{'parameters': {'id': 7, 'start_time': 1627020616747}, 'count': 3}]}
        schema = {'schema': {'vertex_types': [{'type_name': 'A'}]}}
        job = make_job(inputs, schema, Path('/tmp/schema.yaml'), history)
        self.assertEqual(job['queries'][0]['cypher'], original)
        self.assertNotIn('manual_cypher', job['queries'][0])
        self.assertEqual(job['history_metadata']['execution_count'], 3)
        self.assertGreater(job['limits']['columns'], 1)
        self.assertNotIn('relationships', job['constraints'])
        self.assertFalse(job['benchmark_scope']['runtime_dependent_predicates_allowed_in_views'])

    def test_archive_preserves_64_bit_ids_and_timestamps_and_labels_missing_tsr(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / 'complex_6_param.csv').write_text(
                '...\n4614782243171217523|0.0|0.0|1627020616747|1669690342640|500|TIMESTAMP_DESCENDING\n')
            types = {'id': 'INT64', 'start_time': 'TIMESTAMP', 'end_time': 'TIMESTAMP', 'threshold1': 'DOUBLE'}
            inputs = {'queries': [{'id': 'tcr6', 'parameter_types': types},
                                  {'id': 'tsr2', 'parameter_types': {'id': 'INT64'}}]}
            history, provenance, missing = archive_history(inputs, root, 10)
            params = history['tcr6'][0]['parameters']
            self.assertEqual(params['id'], 4614782243171217523)
            self.assertEqual(params['start_time'], 1627020616747)
            self.assertEqual(missing, ['tsr2'])
            self.assertEqual(provenance['tcr6']['rows'], 1)

    def test_sampler_retains_literal_map_filter_and_runtime_history_is_unchanged(self):
        text = "MATCH (s:Account)-[e:R]->(d:Account {id: $id, type: 'debit card'}) WHERE e.amount > $threshold RETURN d.id"
        query = {'id': 'tcr6', 'cypher': text}
        sampled = sampling_query(query, 3)
        self.assertIn("type: 'debit card'", sampled['cypher'])
        self.assertNotIn('$id', sampled['cypher'])
        self.assertIn('$threshold', sampled['cypher'])
        self.assertEqual(query['cypher'], text)

    def test_runtime_job_carries_parameters_without_substitution(self):
        query = {'cypher': 'RETURN $id AS id', 'parameter_types': {'id': 'INT64'}}
        job = query_job(query, {'id': 'r', 'parameters': {'id': 123}}, query['cypher'])
        self.assertEqual(job['cypher'], 'RETURN $id AS id')
        self.assertEqual(job['parameters'], {'id': 123})

    def test_manual_fixed_window_cannot_silently_follow_runtime_window_changes(self):
        queries = [{'id': 'tcr6', 'executions': [{'parameters': {'start_time': 1627020616747}}]}]
        validate_manual_parameters({'dataset': 'finbench'}, queries)
        queries[0]['executions'][0]['parameters']['start_time'] += 1
        with self.assertRaisesRegex(ValueError, 'scope differs'):
            validate_manual_parameters({'dataset': 'finbench'}, queries)

    def test_incomplete_or_unstable_timing_cannot_be_published(self):
        with self.assertRaises(ValueError):
            measured({'complete': False}, 1, 0)
        raw = {'complete': True, 'process_status': 0, 'queries': [{'ok': True, 'samples': [
            {'ok': True, 'phase': 'timed', 'elapsed_ms': 1, 'row_count': 1, 'result_sha256': 'a', 'schema_sha256': 's'},
            {'ok': True, 'phase': 'timed', 'elapsed_ms': 1, 'row_count': 1, 'result_sha256': 'b', 'schema_sha256': 's'}]}]}
        with self.assertRaises(ValueError):
            measured(raw, 2, 0)

    def test_one_manual_query_error_preserves_remaining_measurements(self):
        with tempfile.TemporaryDirectory() as tmp:
            folder = Path(tmp)
            entries = [{'stem': q, 'query': {'id': q, 'cypher': 'RETURN 1'}} for q in ('broken', 'valid')]
            rows = [{'id': 'broken', 'ok': False, 'error': 'column already set', 'samples': []},
                    {'id': 'valid', 'ok': True, 'columns': ['value'], 'types': ['INT64'], 'samples': [
                        {'ok': True, 'phase': 'timed', 'elapsed_ms': 2, 'row_count': 1,
                         'result_sha256': 'result', 'schema_sha256': 'schema'}]}]
            def execute(command, **kwargs):
                Path(command[2]).write_text(json.dumps({'complete': True, 'queries': rows}))
                return SimpleNamespace(returncode=0)
            with patch('selection.indexed.subprocess.run', side_effect=execute):
                result = measure_requests({'runner': 'runner', 'runs': 1, 'warmup': 0,
                    'timeout': 10, 'max_rows': 10}, folder / 'db', entries, folder, Mock(), implicit=True)
            self.assertIsNone(result['broken']['median_ms'])
            self.assertEqual(result['broken']['status'], 'execution_failed')
            self.assertEqual(result['valid']['median_ms'], 2)
            self.assertEqual(result['valid']['row_count'], 1)

    def test_timeout_checkpoint_remains_unknown_while_other_requests_survive(self):
        with tempfile.TemporaryDirectory() as tmp:
            folder = Path(tmp)
            raw = {'slow': {'complete': False, 'process_status': 'timeout',
                            'queries': [{'ok': False, 'error': 'deadline exceeded'}]},
                   'valid': {'complete': True, 'process_status': 0, 'queries': [
                       {'ok': True, 'samples': [{'ok': True, 'phase': 'timed', 'elapsed_ms': 2,
                         'row_count': 1, 'result_sha256': 'result', 'schema_sha256': 'schema'}]}]}}
            with patch('selection.indexed.collect_read_jobs', return_value=raw) as collect:
                result = measure_requests({'runner': 'runner', 'runs': 1, 'warmup': 0,
                    'timeout': 10, 'max_rows': 10}, folder / 'db', [], folder, Mock())
            self.assertTrue(collect.call_args.kwargs['resume'])
            self.assertIsNone(result['slow']['median_ms'])
            self.assertIn('timeout', result['slow']['reason'])
            self.assertEqual(result['valid']['median_ms'], 2)


class RuntimeParameterBenchmark(unittest.TestCase):
    @unittest.skipUnless((ROOT / 'build/examples/cpp/benchmark_index_queries').exists(), 'Build benchmark_index_queries first')
    def test_integer_identity_and_timestamp_execute_as_parameters(self):
        with tempfile.TemporaryDirectory() as tmp:
            folder = Path(tmp); db = folder / 'db'; db.mkdir()
            (db / '.index-runtime-sandbox').write_text('test')
            result = run_batch(ROOT / 'build/examples/cpp/benchmark_index_queries', db,
                [{'id': 'parameter-read', 'cypher': 'MATCH (a:A {id: $id}) WHERE a.t > $start RETURN a.id AS id',
                  'parameters': {'id': 4614782243171217523, 'start': 1627020616747},
                  'parameter_types': {'id': 'INT64', 'start': 'TIMESTAMP'}, 'export_rows': True},
                 {'id': 'nonfinite', 'cypher': 'MATCH (a:A) RETURN a.zero / a.zero AS nan, a.one / a.zero AS pos, (0.0 - a.one) / a.zero AS neg, a.missing AS missing',
                  'export_rows': True}],
                folder, 'case', commands=['CREATE NODE TABLE A(id INT64 PRIMARY KEY, t TIMESTAMP, zero DOUBLE, one DOUBLE, missing DOUBLE)',
                    "CREATE (:A {id: 4614782243171217523, t: TIMESTAMP('2022-01-01 00:00:00'), zero: 0.0, one: 1.0})"],
                runs=1, warmup=0, timeout=60)
            self.assertTrue(result['complete'], result)
            self.assertTrue(result['queries'][0]['ok'], result)
            self.assertEqual(result['queries'][0]['rows'], [[4614782243171217523]])
            self.assertTrue(result['queries'][1]['ok'], result)
            self.assertEqual(result['queries'][1]['rows'], [[{'$nonfinite': 'NaN'},
                {'$nonfinite': '+Infinity'}, {'$nonfinite': '-Infinity'}, 0.0]])


if __name__ == '__main__':
    unittest.main()
