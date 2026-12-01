"""Native what-if metadata must price the actual carrier without building it."""
import copy
import hashlib
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from myscripts.index_native_cost_catalog import hypothetical_native_catalog
from myscripts.estimate_native_index_costs import known_problem, validate_source_layout, plan_batches


def fixture():
    schema = {'schema': {'vertex_types': [
        {'type_name': name, 'type_id': i, 'primary_keys': ['id'], 'properties': [
            {'property_name': 'id', 'property_id': 0, 'property_type': {'primitive_type': 'DT_SIGNED_INT64'}}]}
        for i, name in enumerate(['P', 'M', 'N'])], 'edge_types': [
            {'type_id': 0, 'type_name': 'R', 'properties': [], 'vertex_type_pair_relations': [
                {'source_vertex': 'P', 'destination_vertex': 'M', 'relation': 'MANY_TO_MANY'}]}]}}
    statistics = {'vertex_type_statistics': [
        {'type_name': name, 'type_id': i, 'count': n} for i, (name, n) in enumerate([('P', 5), ('M', 2), ('N', 3)])],
        'edge_type_statistics': [{'type_id': 0, 'type_name': 'R', 'vertex_type_pair_statistics': [
            {'source_vertex': 'P', 'destination_vertex': 'M', 'count': 4}]}],
        'total_vertex_count': 10, 'total_edge_count': 4}
    candidates = []
    for cid, kind in [('I-a', 'vertex'), ('I-b', 'edge'), ('I-c', 'derived_edge')]:
        keys = ['key_0'] if kind == 'vertex' else ['key_0', 'key_1']
        nodes = [{'binding': 'key_0', 'labels': ['P']}]
        if kind != 'vertex':
            nodes.append({'binding': 'key_1', 'labels': ['M'] if kind == 'edge' else ['M', 'N']})
        source = ('MATCH (p:P) RETURN p AS key_0, count(*) AS value_0' if kind == 'vertex' else
                  'MATCH (p:P)-[:R]->(m:M:N) RETURN p AS key_0, m AS key_1, count(*) AS value_0')
        candidates.append({'id': cid, 'kind': 1, 'keys': keys, 'nodes': nodes,
            'columns': [{'type': 'INT64'}], 'source_query': source, 'definition_key': cid,
            'storage': {'kind': kind, 'relationship_type': 'R', 'source_labels': ['P'],
                        'destination_labels': ['M', 'N']}})
    enumeration = {'candidates': candidates, 'uses': [], 'input': {'queries': []}}
    storage = {c['id']: {'estimated_materialized_rows': 7} for c in candidates}
    return enumeration, schema, statistics, storage


class NativeCatalogTest(unittest.TestCase):
    def test_actual_native_carriers_and_source_immutability(self):
        args = fixture()
        before = copy.deepcopy(args)
        out = hypothetical_native_catalog(*args)
        self.assertEqual(args, before)
        self.assertEqual(len(out['enumeration']['candidates']), 3)
        self.assertEqual(len(out['accesses']), 3)
        self.assertEqual(out['failures'], {})
        vertices = out['schema']['schema']['vertex_types']
        self.assertEqual(len(vertices), 3)  # No synthetic tuple-row tables.
        self.assertIn('iv_a-native_v0', [p['property_name'] for p in vertices[0]['properties']])
        self.assertNotIn('iv_a-native_present', [p['property_name'] for p in vertices[0]['properties']])
        self.assertEqual(out['accesses']['I-a-native']['presence_count_property'], 'iv_a-native_v0')
        rel = out['schema']['schema']['edge_types'][0]
        self.assertEqual([p['property_name'] for p in rel['properties']], ['iv_b-native_v0'])
        self.assertFalse(out['evidence']['executes_ddl'])
        self.assertFalse(out['evidence']['changes_source_database'])

    def test_typed_derived_branch_counts_preserve_total(self):
        out = hypothetical_native_catalog(*fixture())
        counts = out['evidence']['derived_cardinalities']
        self.assertEqual(sum(c['count'] for c in counts.values()), 7)
        self.assertEqual(sorted(c['count'] for c in counts.values()), [3, 4])
        self.assertEqual(out['statistics']['total_edge_count'], 11)
        self.assertTrue(all(c['evidence'] == 'estimated' for c in counts.values()))

    def test_missing_storage_retains_candidate_but_no_fictitious_access(self):
        e, s, t, storage = fixture()
        del storage['I-c']
        out = hypothetical_native_catalog(e, s, t, storage)
        self.assertEqual(len(out['enumeration']['candidates']), 3)
        self.assertNotIn('I-c-native', out['accesses'])
        self.assertIn('I-c-native', out['failures'])
        self.assertEqual(len(out['schema']['schema']['edge_types']), 1)

    def test_namespace_collision_rejected_without_overwriting_existing_edge(self):
        e, s, t, storage = fixture()
        collision = copy.deepcopy(s['schema']['edge_types'][0])
        collision.update(type_name='IVF_c-native_P_M', type_id=1)
        s['schema']['edge_types'].append(collision)
        out = hypothetical_native_catalog(e, s, t, storage)
        self.assertIn('I-c-native', out['failures'])
        self.assertNotIn('I-c-native', out['accesses'])
        self.assertEqual(out['schema']['schema']['edge_types'][1], collision)

    def test_zero_rows_and_empty_domain_remain_zero(self):
        e, s, t, storage = fixture()
        for v in t['vertex_type_statistics']:
            v['count'] = 0
        for value in storage.values():
            value['estimated_materialized_rows'] = 0
        out = hypothetical_native_catalog(e, s, t, storage)
        self.assertEqual(out['failures'], {})
        self.assertEqual(sum(v['count'] for v in out['evidence']['derived_cardinalities'].values()), 0)

    def test_existing_value_column_is_not_assumed_to_contain_the_index(self):
        e, s, t, storage = fixture()
        s['schema']['vertex_types'][0]['properties'].append({'property_id': 1,
            'property_name': 'iv_a-native_v0', 'property_type': {'primitive_type': 'DT_SIGNED_INT64'}})
        out = hypothetical_native_catalog(e, s, t, storage)
        self.assertIn('I-a-native', out['failures'])
        self.assertNotIn('I-a-native', out['accesses'])
        self.assertNotIn('iv_a-native_present',
                         [p['property_name'] for p in out['schema']['schema']['vertex_types'][0]['properties']])

    def test_ambiguous_typed_branch_names_reject_before_mutation(self):
        from myscripts.index_native_materialization import native_realizations
        e, s, t, storage = fixture()
        native, accesses, builds, failures = native_realizations(e, {'P': 'id', 'M': 'id', 'N': 'id'})
        builds['I-c-native']['branches'][1]['target'] = builds['I-c-native']['branches'][0]['target']
        with patch('myscripts.index_native_cost_catalog.native_realizations',
                   return_value=(native, accesses, builds, failures)):
            out = hypothetical_native_catalog(e, s, t, storage)
        self.assertIn('I-c-native', out['failures'])
        self.assertEqual(len(out['schema']['schema']['edge_types']), 1)

    def test_runtime_unsupported_primary_key_is_not_a_hypothetical_access(self):
        e, s, t, storage = fixture()
        s['schema']['vertex_types'][0]['properties'][0]['property_type'] = {'primitive_type': 'DT_DOUBLE'}
        out = hypothetical_native_catalog(e, s, t, storage)
        self.assertEqual(len(out['enumeration']['candidates']), 3)
        self.assertEqual(out['accesses'], {})
        self.assertEqual(len(out['failures']), 3)

    def test_multi_pair_edge_ddl_is_explicitly_unsupported(self):
        e, s, t, storage = fixture()
        s['schema']['edge_types'][0]['vertex_type_pair_relations'].append(
            {'source_vertex': 'P', 'destination_vertex': 'N', 'relation': 'MANY_TO_MANY'})
        out = hypothetical_native_catalog(e, s, t, storage)
        self.assertIn('I-b-native', out['failures'])
        self.assertNotIn('I-b-native', out['accesses'])
        self.assertEqual(out['schema']['schema']['edge_types'][0]['properties'], [])


class KnownProblemTest(unittest.TestCase):
    def test_candidate_value_types_must_match_source_plan(self):
        candidate = {'keys': ['key_0'], 'columns': [{'type': 'STRING'}]}
        plan = {'ok': True, 'columns': [{'type': 'NODE(LABELS(P,))'}, {'type': 'INT64'}]}
        with self.assertRaisesRegex(ValueError, 'value type'):
            validate_source_layout(candidate, plan)
        plan['columns'][1]['type'] = 'STRING'
        validate_source_layout(candidate, plan)
        plan['columns'].append({'type': 'BOOL'})
        with self.assertRaisesRegex(ValueError, 'arity'):
            validate_source_layout(candidate, plan)

    def test_unknown_query_weight_not_renormalized_and_all_candidates_retained(self):
        enumeration = {'input': {'queries': [
            {'id': 'q', 'executions': [{'count': 30}]}, {'id': 'unknown', 'executions': [{'count': 70}]}]},
            'candidates': [{'id': cid, 'definition_key': cid} for cid in ['a', 'b']], 'uses': []}
        profile = {'history_window_seconds': 10, 'budget_bytes': 5, 'conflicts': [], 'plan_generation': {},
            'candidate_costs': {cid: {'storage': {'value': '5'}, 'requires': []} for cid in ['a', 'b']},
            'query_costs': {'q': {'baseline': {'value': '10'}, 'alternatives': [
                {'id': 'p', 'requires': ['a'], 'explicit_views': ['a'], 'read_use_count': 1, 'cost': {'value': '1'}}]},
                'unknown': {'baseline': {'value': None}, 'alternatives': []}}}
        evaluation = {'missing_cost_data': [{'field': 'candidate_costs.b.read_cost_alternative'},
            {'field': 'query_costs.unknown.baseline.value'}], 'plan_universe': {}}
        problem, unknown = known_problem(enumeration, profile, evaluation)
        self.assertEqual([c['id'] for c in problem['candidates']], ['a', 'b'])
        self.assertEqual(problem['queries'][0]['frequency'], '3')
        self.assertEqual(unknown, ['unknown'])
        evaluation['missing_cost_data'].append({'field': 'candidate_costs.b.storage.value'})
        self.assertIsNone(known_problem(enumeration, profile, evaluation)[0])


class MetadataBatchTest(unittest.TestCase):
    @staticmethod
    def cost_job(identifier, cypher='RETURN 1'):
        from myscripts.index_cost_preparation import cost_job
        return cost_job({'id': identifier, 'cypher': cypher})

    @staticmethod
    def cost_row(identifier):
        return {'id': identifier, 'ok': True, 'logical_plan_stage': 'execution_preparation'}

    def test_external_metadata_cache_uses_contents_without_changing_prior_files(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            old, new = root / 'old', root / 'new'
            old.mkdir(); new.mkdir()
            executable = root / 'planner'; executable.write_text('binary')
            for folder in (old, new):
                (folder / 'schema').write_text('same schema')
                (folder / 'stats').write_text('same statistics')
            context = {'schema': str(old / 'schema'), 'stats_path': str(old / 'stats'),
                       'planner_engine_digest': 'same engine'}
            fingerprint = hashlib.sha256(b'same schemasame statistics' +
                          str(executable.stat().st_mtime_ns).encode()).hexdigest()
            job = self.cost_job('q')
            ip, op = old / 'native-plan-batch-x-input.json', old / 'native-plan-batch-x-output.json'
            ip.write_text(json.dumps({**context, 'queries': [job],
                                      'estimator_input_fingerprint': fingerprint}))
            op.write_text(json.dumps({'complete': True, 'queries': [self.cost_row('q')]}))
            before = (ip.read_bytes(), op.read_bytes())
            context.update(schema=str(new / 'schema'), stats_path=str(new / 'stats'))
            prepared = {'jobs': [job], 'job_records': {'q': {'owner': 'owner'}}}
            with patch('myscripts.estimate_native_index_costs.run_probe') as probe:
                result = plan_batches(executable, prepared, context, new, timeout=10,
                                      reuse=True, metadata_cache=(old,))
                probe.assert_not_called()
                self.assertEqual(len(result['queries']), 1)
            self.assertEqual((ip.read_bytes(), op.read_bytes()), before)
            (new / 'stats').write_text('changed statistics')
            with patch('myscripts.estimate_native_index_costs.run_probe',
                       return_value={'complete': True, 'queries': [self.cost_row('q')]}) as probe:
                plan_batches(executable, prepared, context, new, timeout=10,
                             reuse=True, metadata_cache=(old,))
                probe.assert_called_once()

    def test_reuse_requires_exact_query_schema_and_engine_identity(self):
        with tempfile.TemporaryDirectory() as temp:
            folder = Path(temp)
            schema, stats, executable = folder / 'schema', folder / 'stats', folder / 'planner'
            for path in (schema, stats, executable):
                path.write_text(path.name)
            context = {'schema': str(schema), 'stats_path': str(stats), 'planner_engine_digest': 'engine-v1'}
            expected = hashlib.sha256(schema.read_bytes() + stats.read_bytes() + str(executable.stat().st_mtime_ns).encode()).hexdigest()
            old = self.cost_job('old')
            (folder / 'native-plan-batch-old-input.json').write_text(json.dumps({**context,
                'queries': [old], 'estimator_input_fingerprint': expected}))
            (folder / 'native-plan-batch-old-output.json').write_text(json.dumps(
                {'complete': True, 'queries': [self.cost_row('old')]}))
            prepared = {'jobs': [old], 'job_records': {'old': {'owner': 'q'}}}
            with patch('myscripts.estimate_native_index_costs.run_probe') as probe:
                out = plan_batches(executable, prepared, context, folder, timeout=300, reuse=True)
                probe.assert_not_called()
                self.assertEqual(out['queries'], [self.cost_row('old')])
            for changed in [{**context, 'planner_engine_digest': 'engine-v2'}, context]:
                if changed == context:
                    prepared['jobs'] = [{'id': 'old', 'cypher': 'RETURN 2'}]
                with patch('myscripts.estimate_native_index_costs.run_probe',
                           return_value={'complete': True, 'queries': [self.cost_row('old')]}) as probe:
                    plan_batches(executable, prepared, changed, folder, timeout=300, reuse=True)
                    probe.assert_called_once()

    def test_round_robin_keeps_all_plans_and_partial_costs_stay_missing(self):
        prepared = {'jobs': [{'id': key, 'cypher': 'RETURN 1'} for key in ['a0', 'a1', 'a2', 'b0']],
                    'job_records': {key: {'owner': key[0]} for key in ['a0', 'a1', 'a2', 'b0']}}
        calls = []
        def probe(_executable, job, *_args):
            calls.append(job)
            ids = [q['id'] for q in job['queries']]
            if len(calls) == 1:
                return {'complete': False, 'queries': [self.cost_row(ids[0])]}
            return {'complete': True, 'queries': [self.cost_row(key) for key in ids]}
        with tempfile.TemporaryDirectory() as temp, patch('myscripts.estimate_native_index_costs.run_probe', side_effect=probe):
            result = plan_batches('planner', prepared, {'planner_engine_digest': 'digest'}, Path(temp),
                                  timeout=300, reuse=True, batch_size=2)
        self.assertEqual([[q['id'] for q in job['queries']] for job in calls], [['a0', 'b0'], ['a1', 'a2']])
        self.assertEqual([q['id'] for q in result['queries']], ['a0', 'a1', 'a2'])
        self.assertFalse(result['complete'])
        self.assertEqual([job['checkpoint_every'] for job in calls], [2, 2])

    def test_parallel_metadata_batches_keep_the_same_complete_model(self):
        keys = ['a0', 'a1', 'a2', 'b0', 'b1']
        prepared = {'jobs': [{'id': key, 'cypher': 'RETURN 1'} for key in keys],
                    'job_records': {key: {'owner': key[0]} for key in keys}}
        def probe(_executable, job, *_args):
            return {'complete': True, 'queries': [self.cost_row(q['id']) for q in job['queries']]}
        results = []
        for workers in (1, 3):
            with tempfile.TemporaryDirectory() as temp, patch('myscripts.estimate_native_index_costs.run_probe', side_effect=probe):
                results.append(plan_batches('planner', prepared, {'planner_engine_digest': 'digest'}, Path(temp),
                    timeout=300, reuse=False, batch_size=2, workers=workers))
        self.assertEqual(results[0], results[1])
        self.assertEqual([q['id'] for q in results[1]['queries']], ['a0', 'b0', 'a1', 'b1', 'a2'])
        self.assertTrue(results[1]['complete'])

    def test_before_optimizer_cache_is_replanned_even_with_identical_jobs_and_engine(self):
        with tempfile.TemporaryDirectory() as temp:
            folder = Path(temp)
            schema, stats, executable = folder / 'schema', folder / 'stats', folder / 'planner'
            for path in (schema, stats, executable):
                path.write_text(path.name)
            context = {'schema': str(schema), 'stats_path': str(stats), 'planner_engine_digest': 'engine'}
            fingerprint = hashlib.sha256(schema.read_bytes() + stats.read_bytes()
                + str(executable.stat().st_mtime_ns).encode()).hexdigest()
            job = self.cost_job('q')
            (folder / 'native-plan-batch-old-input.json').write_text(json.dumps({**context,
                'queries': [job], 'estimator_input_fingerprint': fingerprint}))
            (folder / 'native-plan-batch-old-output.json').write_text(json.dumps({'complete': True,
                'queries': [{**self.cost_row('q'), 'logical_plan_stage': 'before_optimizer'}]}))
            with patch('myscripts.estimate_native_index_costs.run_probe', return_value={
                    'complete': True, 'queries': [self.cost_row('q')]}) as probe:
                out = plan_batches(executable, {'jobs': [job], 'job_records': {'q': {'owner': 'q'}}},
                    context, folder, timeout=10, reuse=True)
                probe.assert_called_once()
            self.assertEqual(out['queries'], [self.cost_row('q')])


if __name__ == '__main__':
    unittest.main()
