import copy
import unittest
import sys

from selection.engine_root import engine_available, engine_root
if not engine_available():
    raise unittest.SkipTest('needs the PathFold engine source (PATHFOLD_SOURCE)')
if str(engine_root()) not in sys.path:
    sys.path.append(str(engine_root()))  # engine tests/ only; myscripts stays this copy

from myscripts import estimate_joint_index_plans as joint
from selection.manual_plan_coverage import (
    acceptance_summary, audit_manual_plan_coverage, automatic_reads, extend_distinct_counterparts,
    baseline_output_columns, manual_read_obligations, match_read_obligations,
    source_key_uniqueness, text_fingerprint, verify_fixture_batch, verify_generated_plan)
from myscripts.rewrite_index_query import render_query
from tests.unittest.test_joint_index_plan_estimation import enumeration_fixture, fixture_module


class CompletePlanReplayTests(unittest.TestCase):
    def setUp(self):
        self.enumeration = enumeration_fixture()
        _, _, self.accesses, _ = fixture_module.count_fixture()
        self.prepared = joint.prepare_joint_jobs(self.enumeration,
            {c['id']: c for c in self.enumeration['candidates']}, self.accesses)
        self.plan = next(p for p in self.prepared['pending_plans'] if len(p['requires']) == 2)

    def test_real_two_stage_renderer_is_replayed_without_costs(self):
        result = verify_generated_plan(self.enumeration, self.prepared, self.plan, self.accesses)
        self.assertEqual(result['status'], 'replayed_from_original_query')
        self.assertEqual(len(result['use_indices']), 2)
        self.assertEqual(len(result['components']), 1)
        self.assertFalse(result['manual_text_used_by_generator'])
        self.assertIsNone(self.plan['baseline'])

    def test_success_flags_and_cheap_cost_cannot_hide_changed_complete_query(self):
        self.plan.update(semantic_check='passed', cost=0)
        job_id = self.plan['evidence']['components'][0]['job_id']
        next(j for j in self.prepared['jobs'] if j['id'] == job_id)['cypher'] = 'RETURN 0'
        with self.assertRaisesRegex(ValueError, 'not the automatic renderer output'):
            verify_generated_plan(self.enumeration, self.prepared, self.plan, self.accesses)

    def test_missing_component_duplicate_use_or_dependency_is_rejected(self):
        for mutation, message in [
            (lambda p: p['evidence'].update(components=[]), 'components'),
            (lambda p: p['evidence'].update(use_indices=[0, 0]), 'use_indices'),
            (lambda p: p.update(requires=['likes']), 'dependency closure'),
        ]:
            with self.subTest(message=message):
                plan = copy.deepcopy(self.plan)
                mutation(plan)
                with self.assertRaisesRegex(ValueError, message):
                    verify_generated_plan(self.enumeration, self.prepared, plan, self.accesses)

    def test_use_from_unrelated_request_is_rejected(self):
        self.enumeration['uses'][0]['source'] = 'other/0/0'
        with self.assertRaisesRegex(ValueError, 'different request pipeline'):
            verify_generated_plan(self.enumeration, self.prepared, self.plan, self.accesses)

    def test_baseline_cannot_satisfy_indexed_manual_target(self):
        q = self.enumeration['input']['queries'][0]['cypher']
        manual = {'policies': [{'query_id': 'test', 'read_requires': ['M-likes'],
                              'selected': {'cypher': q}}]}
        catalog = {'candidates': [{'id': 'M-likes', 'table': 'Message', 'properties': ['likeCount']}]}
        result = audit_manual_plan_coverage(manual, catalog, self.enumeration,
            {'pending_plans': [], 'jobs': []}, {'rows': []}, self.accesses)
        self.assertFalse(result['all_generator_replays_verified'])
        self.assertFalse(result['all_manual_reads_have_counterparts'])

    def test_output_column_claim_needs_matching_original_query_and_provenance(self):
        query = self.enumeration['input']['queries'][0]
        record = {**query, 'ok': True, 'columns': [{'name': n, 'type': 'INT64'} for n in ['id', 'likeCount', 'replyCount']],
                  'query_sha256': text_fingerprint(query['cypher'])}
        prepared = {'baseline_plans': {'baseline:test': record}}
        with self.assertRaisesRegex(ValueError, 'binding provenance'):
            baseline_output_columns(prepared, query)
        prepared['baseline_binding_evidence'] = {'input_sha256': 'evidence'}
        record['cypher'] = 'RETURN 1'
        with self.assertRaisesRegex(ValueError, 'not bound to the original'):
            baseline_output_columns(prepared, query)

    def test_fixture_check_replays_text_and_compares_typed_ordered_results(self):
        query = self.enumeration['input']['queries'][0]['cypher']
        columns = ['id', 'likeCount', 'replyCount']
        rewritten = render_query(query, self.enumeration['uses'], self.accesses,
            {c['id']: c for c in self.enumeration['candidates']}, output_columns=columns)['cypher']
        policies = {'policies': [{'query_id': 'test', 'selected': {'cypher': query}}]}
        inputs = {'queries': [{'id': 'b', 'cypher': query}, {'id': 'm', 'cypher': query},
                              {'id': 'a', 'cypher': rewritten}]}
        outputs = {'queries': [{'id': name, 'ok': True, 'columns': columns,
                               'types': ['int64_array'] * 3, 'rows': [[1, 2, 3], [2, 0, 0]]}
                              for name in ('b', 'm', 'a')]}
        cases = [{'query_id': 'test', 'queries': ['b', 'm', 'a'], 'parameters': {}, 'claimed_equal': True}]
        witnesses = [{'query_id': 'test', 'use_indices': [0, 1]}]
        args = (self.enumeration, self.accesses, policies, inputs, outputs, cases, witnesses)
        self.assertEqual(verify_fixture_batch(*args)['status'], 'passed')
        for entry in inputs['queries']: entry['parameters'] = {}
        runtime = verify_fixture_batch(*args)
        self.assertEqual(runtime['cases'][0]['parameter_mode'], 'runtime_parameters')
        inputs['queries'][0]['parameters'] = {'unclaimed': 1}
        with self.assertRaisesRegex(ValueError, 'runtime parameters differ'):
            verify_fixture_batch(*args)
        for entry in inputs['queries']: entry.pop('parameters')
        oracle = {'input': {'commands': [], 'queries': [copy.deepcopy(inputs['queries'][0])]},
                  'output': {'queries': [copy.deepcopy(outputs['queries'][0])]}}
        self.assertTrue(verify_fixture_batch(*args, baseline_oracle=oracle)['cases'][0]['unindexed_baseline_verified'])
        oracle['output']['queries'][0]['rows'] = []
        self.assertEqual(verify_fixture_batch(*args, baseline_oracle=oracle)['status'], 'failed')
        oracle['input']['commands'] = ['FILL Person(value) FROM (RETURN 1,2)']
        with self.assertRaisesRegex(ValueError, 'contains FILL'):
            verify_fixture_batch(*args, baseline_oracle=oracle)
        outputs['queries'][-1]['rows'].reverse()
        self.assertEqual(verify_fixture_batch(*args)['status'], 'failed')
        outputs['queries'][-1]['rows'].reverse()
        outputs['queries'][-1]['types'][0] = 'double_array'
        # Lists were separately allocated; equal values cannot hide wire types.
        self.assertEqual(verify_fixture_batch(*args)['status'], 'failed')
        inputs['queries'][-1]['cypher'] = 'RETURN 0'
        with self.assertRaisesRegex(ValueError, 'Execution text does not match'):
            verify_fixture_batch(*args)


def definitions(properties=('country',)):
    return {'rows': [{'manual_id': 'M', 'matches': [{
        'automatic_id': 'A', 'definition_status': 'conditional', 'conditions': ['total_domain'],
        'comparison_recipe': {'columns': [{'manual_column': p, 'automatic_column_index': i}
                                          for i, p in enumerate(properties)]}}]}]}


def obligation(binding='person', prop='country'):
    return {'manual_id': 'M', 'kind': 'vertex_property', 'property': prop, 'keys': [binding],
            'direction_known': True, 'binding_resolved': True}


def read(keys=('person',), columns=(0,), **extra):
    return {'candidate_id': 'A', 'source': 'q/0/0', 'use_index': 0, 'read_index': 0,
            'keys': list(keys), 'columns': list(columns), **extra}


class ManualOccurrenceTests(unittest.TestCase):
    def test_derived_edge_data_field_is_a_value_read_not_only_topology(self):
        policy = {'read_requires': ['M'], 'selected': {'cypher':
            'MATCH (a:A)-[r:SUMMARY]->(:B) RETURN r.messageCount'}}
        catalog = {'candidates': [{'id': 'M', 'table': 'SUMMARY', 'properties': [],
            'schema_statements': ['CREATE REL TABLE SUMMARY(FROM A TO B, messageCount INT64 DEFAULT 0)']}]}
        need, = manual_read_obligations(policy, catalog)
        self.assertEqual(need['kind'], 'edge_property')
        self.assertEqual(need['property'], 'messageCount')
        self.assertEqual(need['keys'], ['a', None])
        self.assertEqual(need['key_domains'], [['A'], ['B']])

    def test_three_inline_country_maps_are_three_binding_reads(self):
        policy = {'read_requires': ['M'], 'selected': {'cypher':
            'MATCH (a:PERSON {country:$country})-[:KNOWS]-(b:PERSON {country:$country}), '
            '(b)-[:KNOWS]-(c:PERSON {country:$country}) RETURN count(*)'}}
        catalog = {'candidates': [{'id': 'M', 'table': 'PERSON', 'properties': ['country']}]}
        rows = manual_read_obligations(policy, catalog)
        self.assertEqual([r['keys'] for r in rows], [['a'], ['b'], ['c']])

    def test_two_repeated_edge_occurrences_need_two_automatic_reads(self):
        needs = [{'manual_id': 'M', 'kind': 'derived_edge', 'keys': ['a', 'b'],
                  'binding_resolved': True, 'direction_known': True} for _ in range(2)]
        rows = match_read_obligations(needs, [read(keys=('a', 'b'))], definitions(), [{'id': 'A'}])
        self.assertEqual(sum(r['distinct_occurrence_matched'] for r in rows), 1)

    def test_multi_output_read_can_cover_two_properties(self):
        rows = match_read_obligations([obligation(prop='x'), obligation(prop='y')],
            [read(columns=(0, 1))], definitions(('x', 'y')), [{'id': 'A'}])
        self.assertTrue(all(r['distinct_occurrence_matched'] for r in rows))

    def test_stored_but_unused_column_is_not_read_coverage(self):
        rows = match_read_obligations([obligation(prop='y')], [read(columns=(0,))],
                                     definitions(('x', 'y')), [{'id': 'A'}])
        self.assertFalse(rows[0]['distinct_occurrence_matched'])

    def test_weighted_producer_prefix_with_reads_is_full_domain_output(self):
        enumeration = enumeration_fixture()
        enumeration['uses'][0].update(scope='prefix', source='producer/0/0')
        plan = {'query_id': 'test', 'evidence': {'use_indices': [0]}}
        self.assertEqual(automatic_reads(enumeration, plan)[0]['kind'], 'producer_output')
        need = {**obligation(), 'keys': [], 'kind': 'producer_property'}
        rows = match_read_obligations([need], [read(keys=('a', 'b'), kind='producer_output')],
                                     definitions(), [{'id': 'A'}])
        self.assertTrue(rows[0]['distinct_occurrence_matched'])

    def test_distinct_variant_has_explicit_uniqueness_condition(self):
        candidates = [{'id': 'A', 'keys': ['n'], 'nodes': [{'binding': 'n', 'labels': ['N']}],
                       'columns': [], 'storage': {'kind': 'derived_edge'},
                       'source_query': 'MATCH (n:N) RETURN DISTINCT n AS key_0'}]
        candidates.append({**candidates[0], 'id': 'B',
                           'source_query': 'MATCH (n:N) RETURN n AS key_0'})
        result = extend_distinct_counterparts(definitions(), candidates)
        added = next(m for m in result['rows'][0]['matches'] if m['automatic_id'] == 'B')
        self.assertEqual(added['definition_status'], 'conditional')
        self.assertIn('source_has_at_most_one_row_per_storage_key', added['conditions'])
        self.assertEqual(len(definitions()['rows'][0]['matches']), 1)

    def test_presence_metadata_cannot_hide_invalid_build_or_missing_read_guard(self):
        unit = {'id': 'M', 'table': 'PERSON', 'properties': ['country', 'present'],
                'build_statement': 'FILL PERSON(country, present) FROM (MATCH (p:PERSON) RETURN p.id, p.name, true)',
                'schema_statements': ['ALTER TABLE PERSON ADD IF NOT EXISTS country STRING DEFAULT \'\'',
                                      'ALTER TABLE PERSON ADD IF NOT EXISTS present BOOL DEFAULT false'],
                'presence': {'property': 'present', 'projection_index': 2, 'matched_value': True, 'default': False}}
        policy = {'read_requires': ['M'], 'selected': {'cypher':
            'MATCH (p:PERSON {country:$country,present:true}) RETURN p.id'}}
        rows = manual_read_obligations(policy, {'candidates': [unit]})
        self.assertEqual(len(rows), 1)
        self.assertTrue(rows[0]['presence_protocol']['read_guard_verified'])
        policy['selected']['cypher'] = 'MATCH (p:PERSON {country:$country}) RETURN p.id'
        rows = manual_read_obligations(policy, {'candidates': [unit]})
        self.assertFalse(rows[0]['presence_protocol']['read_guard_verified'])
        unit['build_statement'] = unit['build_statement'].replace(', true)', ', false)')
        with self.assertRaisesRegex(ValueError, 'Invalid manual presence protocol'):
            manual_read_obligations(policy, {'candidates': [unit]})

    def test_source_uniqueness_requires_actual_relationship_contract(self):
        candidate = {'keys': ['p'], 'source_query': 'MATCH (p:P)-[:R]->(q:P) RETURN p AS key_0, q.id AS value_0',
                     'storage': {'unique_key': True}}
        schema = {'vertex_types': [{'type_name': 'P', 'primary_keys': ['id']}], 'edge_types': [
            {'type_name': 'R', 'vertex_type_pair_relations': [{'source_vertex': 'P', 'destination_vertex': 'P'}]}]}
        enumeration = {'input': {'schema': schema, 'constraints': {'relationships': []}}}
        self.assertIsNone(source_key_uniqueness(candidate, enumeration))
        enumeration['input']['constraints']['relationships'] = [{'types': ['R'], 'at_most_one_outgoing': True}]
        self.assertIsNotNone(source_key_uniqueness(candidate, enumeration))


class AcceptanceSummaryTests(unittest.TestCase):
    def test_finite_runtime_acceptance_is_separate_from_universal_proof(self):
        coverage = {'all_manual_equivalences_proved': False, 'queries': [
            {'query_id': 'q', 'manual_read_requires': ['M'], 'generator_replay_verified': True,
             'manual_read_coverage': True, 'manual_equivalence_proved': False,
             'replay': {'use_indices': [3]}}]}
        case = {'query_id': 'q', 'use_indices': [3], 'complete_texts_replayed': True,
                'ordered_typed_results_equal': True, 'parameter_mode': 'runtime_parameters', 'row_count': 1,
                'unindexed_baseline_verified': True}
        batch = {'status': 'passed', 'cases': [case], 'execution_input_sha256': 'a', 'execution_output_sha256': 'b'}
        result = acceptance_summary(coverage, {'fixture': batch}, original_query_count=1, declared_contracts={})
        self.assertTrue(result['accepted'])
        self.assertFalse(result['universal_equivalence_proved'])
        case['parameter_mode'] = 'inline_literals'
        self.assertFalse(acceptance_summary(coverage, {'fixture': batch}, original_query_count=1, declared_contracts={})['accepted'])
        case['parameter_mode'] = 'runtime_parameters'
        batch['cases'].append({**case, 'ordered_typed_results_equal': False})
        self.assertFalse(acceptance_summary(coverage, {'fixture': batch}, original_query_count=1, declared_contracts={})['accepted'])


if __name__ == '__main__':
    unittest.main()
