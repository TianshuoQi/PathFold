import copy
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock, patch

from selection.budget import admit, budget_value, estimate_candidates, require_deployment_budget
from selection.coverage import summarize_coverage
from selection.select import digest
from selection.select import save
from selection.generate_rewrites import generate
from selection import indexed
from myscripts.index_native_materialization import native_realizations
from myscripts.measure_index_runtime import materialize_native, StorageBudgetExceeded, NativeMaterializationFailed


def candidate(cid, **kwargs):
    return {'id': cid, 'definition_key': 'definition:' + cid,
            'source_query': 'MATCH (a:A) RETURN a, count(*)', **kwargs}


def estimate(c, size):
    return {'definition_key': c['definition_key'], 'source_query_sha256': digest(c['source_query']),
            'status': 'estimated', 'estimated_bytes': size}


class BudgetAdmission(unittest.TestCase):
    def test_interfaces_are_independent_and_rejected_uses_disappear(self):
        huge, small, boundary = [candidate(cid, keys=keys) for cid, keys in
            [('huge', ['comment', 'post']), ('small', ['person1', 'person2']), ('boundary', ['person1'])]]
        original = {'candidates': [huge, small, boundary], 'uses': [
            {'candidate_ids': ['huge']}, {'candidate_ids': ['small']},
            {'candidate_ids': ['small', 'huge']}, {'candidate_ids': ['boundary']}]}
        before = copy.deepcopy(original)
        filtered, audit = admit(original, {'huge': estimate(huge, 284799811584),
            'small': estimate(small, 61673472), 'boundary': estimate(boundary, 134217728)}, 134217728)
        self.assertEqual([c['id'] for c in filtered['candidates']], ['small', 'boundary'])
        self.assertEqual([u['candidate_ids'] for u in filtered['uses']], [['small'], ['boundary']])
        self.assertEqual(audit['decisions']['huge']['status'], 'budget_exceeded_estimate')
        self.assertFalse(audit['hard_storage_bound'])
        self.assertEqual(original, before)

    def test_missing_space_is_unknown_and_dependencies_are_closed(self):
        original = {'candidates': [candidate('unknown'), candidate('dependent', requires=['unknown']),
                                  candidate('transitive', requires=['dependent'])], 'uses': []}
        estimates = {c['id']: estimate(c, 5) for c in original['candidates'][1:]}
        filtered, audit = admit(original, estimates, 10)
        self.assertEqual(filtered['candidates'], [])
        self.assertEqual(audit['decisions']['unknown']['status'], 'budget_unknown')
        self.assertEqual(audit['decisions']['transitive']['status'], 'dependency_unavailable')

    def test_failed_or_pending_source_is_not_admitted_even_with_affordable_estimate(self):
        candidates = [candidate('failed', validation={'source_binding':'failed'}),
                      candidate('pending', validation={'source_binding':'pending'}),
                      candidate('dependent', requires=['failed']),
                      candidate('transitive', requires=['dependent']),
                      candidate('legacy'), candidate('passed', validation={'source_binding':'passed'})]
        original = {'candidates':candidates,
                    'uses':[{'candidate_ids':[c['id']]} for c in candidates]}
        prices = {c['id']:estimate(c,1) for c in candidates}
        filtered, audit = admit(original, prices, 8_000_000_000)
        self.assertEqual([c['id'] for c in filtered['candidates']], ['legacy','passed'])
        self.assertEqual([u['candidate_ids'] for u in filtered['uses']], [['legacy'],['passed']])
        for cid in ('failed','pending'):
            self.assertEqual(audit['decisions'][cid]['status'], 'source_binding_unavailable')
        for cid in ('dependent','transitive'):
            self.assertEqual(audit['decisions'][cid]['status'], 'dependency_unavailable')

    def test_zero_budget_needs_no_source_estimation(self):
        filtered, audit = admit({'candidates': [candidate('a')], 'uses': []}, {}, 0)
        self.assertEqual(filtered['candidates'], [])
        self.assertEqual(audit['decisions']['a']['status'], 'budget_exceeded')

    def test_invalid_budget_and_stale_estimate_cannot_admit(self):
        for value in (True, -1, 'NaN', 'Infinity', 1.5, None):
            with self.subTest(value=value), self.assertRaises(ValueError):
                budget_value(value)
        c = candidate('a')
        stale = estimate(c, 1)
        c['source_query'] = 'RETURN 999'
        with self.assertRaisesRegex(ValueError, 'different candidate'):
            admit({'candidates': [c]}, {'a': stale}, 10)

    def test_budget_exclusion_does_not_certify_true_feasible_pool_completeness(self):
        c = candidate('a')
        e, _ = admit({'candidates': [c], 'uses': [], 'candidate_generation': {'complete': True}},
                     {'a': estimate(c, 11)}, 10)
        coverage = summarize_coverage(e)
        self.assertFalse(coverage['candidate_generation']['complete'])
        self.assertTrue(coverage['candidate_generation']['complete_before_budget_admission'])

    def test_deployment_sum_counts_shared_candidate_once_and_checks_smaller_b(self):
        storage = {'a': {'value': 10}, 'b': {'value': 20}}
        self.assertEqual(require_deployment_budget(['a', 'a'], storage, 10), 10)
        with self.assertRaisesRegex(ValueError, 'budget_exceeded'):
            require_deployment_budget(['a', 'b'], storage, 29)
        with self.assertRaisesRegex(ValueError, 'unknown storage'):
            require_deployment_budget(['missing'], storage, 100)

    def test_unknown_planner_result_never_runs_fill_to_measure_size(self):
        c = candidate('a')
        with tempfile.TemporaryDirectory() as directory:
            folder = Path(directory)
            path = folder / 'statistics.json'
            path.write_text(json.dumps({'vertex_type_statistics': [], 'edge_type_statistics': []}))
            raw = {'executes_queries': False, 'complete': True, 'queries': [
                {'id': 'candidate:a', 'ok': False, 'error': 'unsupported'}]}
            with patch('selection.budget.run_probe', return_value=raw) as probe:
                estimates = estimate_candidates({'input': {'queries': []}, 'candidates': [c]},
                    folder / 'schema.yaml', path, folder / 'probe', folder)
            self.assertNotIn('database_path', probe.call_args.args[1])
            self.assertEqual(probe.call_args.args[1]['checkpoint_every'], 64)
            self.assertIs(probe.call_args.args[1]['include_statistics_output'], False)
            self.assertEqual(estimates['a']['status'], 'unknown')
            self.assertIsNone(estimates['a']['estimated_bytes'])

    def test_partial_source_checkpoint_stops_admission_and_preserves_evidence(self):
        original = {'input': {'queries': []}, 'candidates': [candidate('a'), candidate('b')]}
        for complete in (False, None):
            with self.subTest(complete=complete), tempfile.TemporaryDirectory() as directory:
                folder = Path(directory)
                path = folder / 'statistics.json'
                save(path, {'vertex_type_statistics': [], 'edge_type_statistics': []})
                raw = {'executes_queries': False, 'queries': [
                    {'id': 'candidate:a', 'ok': False, 'error': 'explicit source failure'}]}
                if complete is not None:
                    raw['complete'] = complete
                evidence = folder / 'source-storage-output.json'
                save(evidence, raw)
                with patch('selection.budget.run_probe', return_value=raw), \
                     patch('selection.budget.price_candidate_storage') as price:
                    with self.assertRaisesRegex(ValueError, 'complete metadata-only'):
                        estimate_candidates(original, folder / 'schema.yaml', path,
                                            folder / 'probe', folder)
                price.assert_not_called()
                self.assertEqual(json.loads(evidence.read_text()), raw)
                self.assertFalse((folder / 'storage-estimates.json').exists())

    def test_completed_probe_rejects_missing_duplicate_extra_and_invalid_ids(self):
        original = {'input': {'queries': []}, 'candidates': [candidate('a'), candidate('b')]}
        a = {'id': 'candidate:a', 'ok': False, 'error': 'unsupported'}
        b = {'id': 'candidate:b', 'ok': False, 'error': 'unsupported'}
        for rows in ([a], [a, a], [a, b, {'id': 'candidate:unexpected'}],
                     [a, {'id': None}], None):
            with self.subTest(rows=rows), tempfile.TemporaryDirectory() as directory:
                folder = Path(directory)
                path = folder / 'statistics.json'
                save(path, {'vertex_type_statistics': [], 'edge_type_statistics': []})
                raw = {'complete': True, 'executes_queries': False, 'queries': rows}
                with patch('selection.budget.run_probe', return_value=raw), \
                     patch('selection.budget.price_candidate_storage') as price:
                    with self.assertRaisesRegex(ValueError, 'source query'):
                        estimate_candidates(original, folder / 'schema.yaml', path,
                                            folder / 'probe', folder)
                price.assert_not_called()
                self.assertFalse((folder / 'storage-estimates.json').exists())

    def test_empty_source_pool_needs_no_probe(self):
        with tempfile.TemporaryDirectory() as directory:
            folder = Path(directory)
            path = folder / 'statistics.json'
            save(path, {'vertex_type_statistics': [], 'edge_type_statistics': []})
            with patch('selection.budget.run_probe') as probe:
                estimates = estimate_candidates({'input': {'queries': []}, 'candidates': []},
                    folder / 'schema.yaml', path, folder / 'probe', folder)
            probe.assert_not_called()
            self.assertEqual(estimates, {})

    def test_native_storage_model_counts_dense_columns_and_presence(self):
        c = candidate('dense', kind=1, keys=['a'], nodes=[{'binding': 'a', 'labels': ['A']}],
                      columns=[{'type': 'INT64'}, {'type': 'DOUBLE'}], storage={'kind': 'vertex'})
        with tempfile.TemporaryDirectory() as directory:
            folder = Path(directory)
            path = folder / 'statistics.json'
            path.write_text(json.dumps({'vertex_type_statistics': [{'type_name': 'A', 'count': 10000}],
                                        'edge_type_statistics': []}))
            raw = {'complete': True, 'executes_queries': False, 'queries': [{'id': 'candidate:dense', 'ok': True,
                'columns': [{'type': 'NODE'}, {'type': 'INT64'}, {'type': 'DOUBLE'}]}]}
            with patch('selection.budget.run_probe', return_value=raw), \
                 patch('selection.budget.estimate_plan', return_value={'rows': 1}):
                estimates = estimate_candidates({'input': {'queries': []}, 'candidates': [c]},
                    folder / 'schema.yaml', path, folder / 'probe', folder)
            size = estimates['dense']
            self.assertEqual(size['status'], 'estimated')
            self.assertGreater(size['estimated_bytes'], 10000 * 17)
            self.assertEqual(size['physical_estimate']['shared_catalog_reserve_bytes'], 3 * 4096)

    def test_entry_point_filters_before_composing_complete_plans(self):
        with tempfile.TemporaryDirectory() as directory:
            folder = Path(directory)
            candidates = [candidate(cid, kind=1, keys=['a'], nodes=[{'binding': 'a', 'labels': ['A']}],
                columns=[{'type': 'INT64'}], storage={'kind': 'vertex'}) for cid in ('huge', 'small')]
            enumeration = {'input': {'queries': []}, 'candidates': candidates, 'uses': []}
            ep, sp = folder / 'enumeration.json', folder / 'schema.yaml'
            save(ep, enumeration)
            save(sp, {'schema': {'vertex_types': [{'type_name': 'A', 'primary_keys': ['id']}]}})
            estimates = {c['id']: estimate(c, 100 if c['id'] == 'huge' else 10) for c in candidates}
            with patch('selection.generate_rewrites.check', side_effect=AssertionError('Generation must not run implicit search')) as rewrite, \
                 patch('selection.generate_rewrites.require_automatic_witnesses'), \
                 patch('selection.generate_rewrites.prepare_joint_jobs', side_effect=RuntimeError('reached plans')) as compose:
                with self.assertRaisesRegex(RuntimeError, 'reached plans'):
                    generate(ep, sp, folder / 'plans', budget_bytes=10, storage_estimates=estimates)
            rewrite.assert_not_called()
            self.assertEqual(set(compose.call_args.args[1]), {'small-native'})

    def test_catalog_stage_is_metadata_only(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            c = candidate('I-a', kind=1, keys=['a'], nodes=[{'binding': 'a', 'labels': ['A']}],
                          columns=[{'type': 'INT64'}], storage={'kind': 'vertex'})
            e = {'input': {'queries': []}, 'candidates': [c], 'uses': []}
            schema = {'schema': {'vertex_types': [{'type_name': 'A', 'type_id': 0,
                'primary_keys': ['id'], 'properties': [{'property_id': 0, 'property_name': 'id',
                    'property_type': {'primitive_type': 'DT_SIGNED_INT64'}}]}], 'edge_types': []}}
            stats = {'vertex_type_statistics': [{'type_id': 0, 'type_name': 'A', 'count': 5}],
                     'edge_type_statistics': [], 'total_vertex_count': 5, 'total_edge_count': 0}
            save(root / 'plans/admitted-enumeration.json', e)
            save(root / 'plans/budget-admission.json', {'budget_bytes': 100000})
            save(root / 'plans/native-builds.json', native_realizations(e, {'A': 'id'})[2])
            save(root / 'prepare/schema.yaml', schema)
            save(root / 'prepare/statistics.json', stats)
            save(root / 'enumeration/budget/storage-estimates.json',
                 {'I-a': {**estimate(c, 40000), 'estimated_materialized_rows': 5}})
            with patch('selection.indexed.config', return_value={'engine_digest': 'engine'}), \
                 patch('selection.indexed.clone_owned_database') as clone, \
                 patch('selection.indexed.materialize_native') as fill:
                result = indexed.materialize(root)
            clone.assert_not_called()
            fill.assert_not_called()
            self.assertEqual(result['physical_builds'], 0)
            self.assertFalse((root / 'catalog/sandbox-db').exists())
            state = json.loads((root / 'catalog/completed.json').read_text())
            self.assertEqual(state['storage']['I-a-native']['value'], 40000)


class BudgetBuildStop(unittest.TestCase):
    def test_build_failure_is_unknown_and_other_configurations_continue(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            query = {'id': 'q', 'cypher': 'RETURN 1 AS value', 'parameter_types': {},
                     'executions': [{'id': 'r', 'parameters': {}, 'count': 1}]}
            baseline = {'signature': ['same'], 'median_ms': 1, 'columns': ['value'], 'row_count': 1}
            save(root / 'prepare/sources.json', {'queries': [query]})
            save(root / 'prepare/job.json', {'queries': [query]})
            save(root / 'baseline/completed.json', {'r': baseline})
            save(root / 'plans/native-builds.json', {'a': {}})
            save(root / 'plans/prepared.json', {'pending_plans': [], 'jobs': []})
            save(root / 'catalog/completed.json', {'storage': {'a': {'value': 1}}})
            cases = [{'budget_bytes': b, 'method': m} for b, m in
                     [(10, 'plan-approx'), (20, 'plan-approx'), (20, 'plan-exact')]]
            save(root / 'selection/selection-summary.json', cases)
            for case in cases:
                save(root / 'selection' / str(case['budget_bytes']) / case['method'] / 'deployment-selection.json',
                     {'budget_bytes': case['budget_bytes'],
                      'selected': [] if case['method'] == 'plan-exact' else ['a'],
                      'query_plans': [{'query': 'q', 'plan': None}]})
            cfg = {'engine_digest': 'engine', 'runner': 'runner', 'database': 'db', 'build_timeout': 1}
            with patch('selection.indexed.config', return_value=cfg), \
                 patch('selection.indexed.EngineGuard', return_value=Mock(digest='engine')), \
                 patch('selection.indexed.baseline'), \
                 patch('selection.indexed.clone_owned_database'), \
                 patch('selection.indexed.normalize_owned_clone'), \
                 patch('selection.indexed.materialize_native', side_effect=[
                     NativeMaterializationFailed('a', {}, 1), {}]) as build, \
                 patch('selection.indexed.measure_requests', return_value={'r': baseline}) as measure:
                results = indexed.measure(root)
                resumed = indexed.measure(root, resume=True)
            self.assertEqual(build.call_count, 2)
            self.assertEqual(measure.call_count, 1)
            self.assertEqual([r['status'] for r in results], ['build_failed', 'build_failed', 'complete'])
            self.assertEqual([r['status'] for r in resumed], [r['status'] for r in results])
            self.assertTrue(results[1]['reused_identical_configuration'])
            self.assertIsNone(results[0]['storage_bytes'])
            self.assertIsNone(results[0]['weighted_selected_ms'])

    def test_native_failure_stops_builds_and_preserves_diagnostics(self):
        builds = {key: {'commands': ['ALTER TABLE A ADD x INT64']} for key in ('a', 'b')}
        with tempfile.TemporaryDirectory() as directory:
            folder = Path(directory)
            with patch('myscripts.measure_index_runtime.run_batch', return_value={
                    'complete': False, 'process_status': 1}) as run, \
                 patch('myscripts.measure_index_runtime.allocation_snapshot', return_value={}):
                with self.assertRaises(NativeMaterializationFailed):
                    materialize_native(Path('runner'), folder / 'db', builds, builds, folder,
                                       guard=None, timeout=1)
            self.assertEqual(run.call_count, 1)
            audit = json.loads((folder / 'native-build-failure.json').read_text())
            self.assertEqual(audit['remaining_candidates_not_built'], ['b'])
            self.assertIsNone(audit['deployment_storage_bytes'])

    def test_stopped_configuration_is_not_timed_or_reused_for_a_larger_budget(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            query = {'id': 'q', 'cypher': 'RETURN 1 AS value', 'parameter_types': {},
                     'executions': [{'id': 'r', 'parameters': {}, 'count': 1}]}
            baseline = {'signature': ['same'], 'median_ms': 1, 'columns': ['value'], 'row_count': 1}
            save(root / 'prepare/sources.json', {'queries': [query]})
            save(root / 'prepare/job.json', {'queries': [query]})
            save(root / 'baseline/completed.json', {'r': baseline})
            save(root / 'plans/native-builds.json', {'a': {}, 'b': {}})
            save(root / 'plans/prepared.json', {'pending_plans': [], 'jobs': []})
            save(root / 'catalog/completed.json', {'storage': {'a': {'value': 1}, 'b': {'value': 1}}})
            cases = [{'budget_bytes': b, 'method': m} for b, m in
                     [(10, 'plan-approx'), (10, 'plan-exact'), (20000, 'plan-approx')]]
            save(root / 'selection/selection-summary.json', cases)
            for case in cases:
                save(root / 'selection' / str(case['budget_bytes']) / case['method'] / 'deployment-selection.json',
                     {'budget_bytes': str(case['budget_bytes']), 'selected': ['a', 'b'],
                      'query_plans': [{'query': 'q', 'plan': None}]})
            cfg = {'engine_digest': 'engine', 'runner': 'runner', 'database': 'db', 'build_timeout': 1}
            guard = Mock(digest='engine')
            with patch('selection.indexed.config', return_value=cfg), \
                 patch('selection.indexed.EngineGuard', return_value=guard), \
                 patch('selection.indexed.baseline'), \
                 patch('selection.indexed.clone_owned_database'), \
                 patch('selection.indexed.normalize_owned_clone'), \
                 patch('selection.indexed.materialize_native', side_effect=[
                     StorageBudgetExceeded(10, {'a': {'value': 12288}}, 'a'),
                     {'a': {'value': 8000}, 'b': {'value': 8000}}]) as build, \
                 patch('selection.indexed.measure_requests', return_value={'r': baseline}) as measure:
                results = indexed.measure(root)
            self.assertEqual(build.call_count, 2)
            self.assertEqual(measure.call_count, 1)
            self.assertEqual([r['status'] for r in results], ['over_budget', 'over_budget', 'complete'])
            self.assertEqual([c.kwargs['budget_bytes'] for c in build.call_args_list], [10, 20000])
            self.assertTrue(all(type(c.kwargs['budget_bytes']) is int for c in build.call_args_list))
            self.assertTrue(results[1]['reused_identical_configuration'])
            self.assertIsNone(results[0]['weighted_selected_ms'])

    def test_actual_overshoot_stops_remaining_builds_and_records_budget_reason(self):
        builds = {key: {'commands': ['ALTER TABLE A ADD x INT64', 'FILL A(x) FROM (...)']}
                  for key in ('a', 'b')}
        with tempfile.TemporaryDirectory() as directory:
            folder = Path(directory)
            with patch('myscripts.measure_index_runtime.run_batch', return_value={
                    'complete': True, 'process_status': 0}) as run, \
                 patch('myscripts.measure_index_runtime.allocation_snapshot', return_value={}), \
                 patch('myscripts.measure_index_runtime.allocation_growth', return_value={
                     'allocated_file_growth_bytes': 8192}):
                with self.assertRaises(StorageBudgetExceeded) as caught:
                    materialize_native(Path('runner'), folder / 'db', builds, builds, folder,
                                       guard=None, timeout=1, budget_bytes=10000)
            self.assertEqual(run.call_count, 1)
            self.assertEqual(caught.exception.storage['a']['value'], 12288)
            audit = json.loads((folder / 'budget-stop.json').read_text())
            self.assertEqual(audit['remaining_candidates_not_built'], ['b'])
            self.assertEqual(audit['status'], 'budget_exceeded')

    def test_zero_budget_cannot_issue_first_ddl(self):
        with patch('myscripts.measure_index_runtime.run_batch') as run:
            with self.assertRaises(StorageBudgetExceeded):
                materialize_native(Path('runner'), Path('db'), {'a': {}}, ['a'], Path('/unused'),
                                   guard=None, timeout=1, budget_bytes=0)
        run.assert_not_called()


if __name__ == '__main__':
    unittest.main()
