"""Production certification adapter contracts; probe calls are mocked."""

import copy
import json
from pathlib import Path
import sys
import tempfile
import unittest

import yaml

from selection.check_automatic_rewrites import audit, require_automatic_witnesses

sys.path.insert(0, str(Path(__file__).parent))
from test_index_native_cost_catalog import fixture as native_fixture


def fixture():
    enumeration, schema, _, _ = native_fixture()
    enumeration['input']['queries'] = [dict(id='q' + str(i), cypher=
        'MATCH (p:P)-[:R]->(m:M) RETURN p.id AS key, count(*) AS n', parameter_types={}) for i in range(3)]
    enumeration['uses'] = [dict(source=f'q{i}/0/0', candidate_ids=[candidate['id']],
        bindings={'DO_NOT_FORWARD': 'bound_alias'}, rewritten_query='DO_NOT_FORWARD',
        reads=[{'covered_relationships': [0]}]) for i, candidate in enumerate(enumeration['candidates'])]
    return enumeration, schema


def success_result(request):
    candidate = request['candidates'][0]
    reads = [dict(item, kind='property') for item in candidate['properties']]
    reads += [dict(table=table, kind='relationship') for table in candidate['relations']]
    columns = [dict(name='key', type='INT64'), dict(name='n', type='INT64')]
    return dict(compile_only=True, executes_queries=False, executes_fills=False, opens_database=False,
        contract_source='GResultSchema_alias_contract', discovery_input='original_query_and_registered_fill_catalog',
        candidates=[dict(id=candidate['id'], registered=True, covered=True, physical_reads=reads)],
        queries=[dict(id=query['id'], planned=True, automatic_rewrite_success=True,
            output_contract_preserved=True, columns=columns, baseline_columns=copy.deepcopy(columns),
            candidate_ids=[candidate['id']], introduced_reads=reads[:1]) for query in request['queries']])


class AutomaticRewriteAuditTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.calls = []

    def probe(self, binary, schema_path, input_path, output_path, *, timeout):
        request = json.loads(input_path.read_text())
        self.calls.append((request, yaml.safe_load(schema_path.read_text())))
        return success_result(request)

    def run_audit(self, enumeration=None, schema=None, **kwargs):
        default_enumeration, default_schema = fixture()
        return audit(enumeration or default_enumeration, schema or default_schema,
                     self.root / ('audit-' + str(len(list(self.root.iterdir())))),
                     probe_runner=kwargs.pop('probe_runner', self.probe), **kwargs)

    def test_original_queries_only_and_raw_candidate_denominator_are_preserved(self):
        enumeration, schema = fixture()
        before = copy.deepcopy((enumeration, schema))
        result = self.run_audit(enumeration, schema)
        self.assertEqual((enumeration, schema), before)
        self.assertEqual(result['raw_candidate_count'], 3)
        self.assertEqual(result['automatic_witness_count'], 3)
        self.assertTrue(result['all_candidates_have_complete_request_witness'])
        self.assertEqual([row['id'] for row in result['candidates']], ['I-a', 'I-b', 'I-c'])
        for i, (request, _) in enumerate(self.calls):
            self.assertEqual(request['queries'], [enumeration['input']['queries'][i]])
            self.assertEqual(len(request['candidates']), 1)
            self.assertEqual(set(request), {'candidates', 'queries'})
            self.assertEqual(set(request['candidates'][0]), {'id', 'fills', 'properties', 'relations'})
            self.assertNotIn('DO_NOT_FORWARD', json.dumps(request))
        self.assertFalse(result['validates_execution_equivalence'])

    def test_explicit_truncation_keeps_all_raw_candidates_and_unattempted_ids(self):
        result = self.run_audit(max_candidates=1)
        self.assertEqual(result['raw_candidate_count'], 3)
        self.assertEqual(result['attempted_candidate_count'], 1)
        self.assertEqual(result['not_attempted_candidate_ids'], ['I-b', 'I-c'])
        self.assertEqual(result['status_counts']['not_attempted'], 2)
        self.assertFalse(result['all_candidates_have_automatic_witness'])
        empty = self.run_audit(max_candidates=0)
        self.assertEqual(empty['attempted_candidate_count'], 0)
        self.assertEqual(empty['automatic_witness_count'], 0)
        self.assertFalse(empty['all_candidates_have_automatic_witness'])
        for invalid in (-1, True, 1.5):
            with self.assertRaises(ValueError):
                self.run_audit(max_candidates=invalid)

    def test_native_conversion_failures_do_not_remove_candidates(self):
        enumeration, schema = fixture()
        enumeration['candidates'][1]['source_query'] = 'RETURN 1'
        result = self.run_audit(enumeration, schema)
        self.assertEqual(result['raw_candidate_count'], 3)
        self.assertEqual(result['attempted_candidate_count'], 3)
        self.assertEqual(result['candidates'][1]['status'], 'native_conversion_failed')
        self.assertEqual(result['automatic_witness_count'], 2)
        self.assertEqual(len(self.calls), 2)

    def test_registration_plan_output_and_read_failures_are_retained_separately(self):
        for failure in ('register', 'plan', 'output_contract', 'no_index_read'):
            def failed_probe(binary, schema_path, input_path, output_path, *, timeout):
                result = success_result(json.loads(input_path.read_text()))
                if failure == 'register':
                    result['candidates'][0].update(registered=False, covered=False,
                                                   failure_stage='register', error='Unsupported FILL')
                else:
                    result['queries'][0].update(automatic_rewrite_success=False,
                                                failure_stage=failure, error='Not proved')
                return result
            with self.subTest(failure=failure):
                report = self.run_audit(max_candidates=1, probe_runner=failed_probe)
                candidate = report['candidates'][0]
                self.assertFalse(candidate['automatic_witness'])
                self.assertEqual(candidate['status'], 'registration_failed' if failure == 'register'
                                 else 'no_witness_in_isolated_catalog')
                evidence = candidate['registration'] if failure == 'register' else candidate['query_results'][0]
                self.assertEqual(evidence['failure_stage'], failure)

    def test_covered_flag_without_new_owned_read_and_identical_contract_is_not_a_witness(self):
        for defect in ('no_read', 'foreign_read', 'output', 'candidate', 'planned'):
            def dishonest_probe(binary, schema_path, input_path, output_path, *, timeout):
                result = success_result(json.loads(input_path.read_text()))
                row = result['queries'][0]
                if defect == 'no_read': row['introduced_reads'] = []
                elif defect == 'foreign_read': row['introduced_reads'] = [dict(table='P', kind='property', property='id')]
                elif defect == 'output': row['columns'] = [dict(name='wrong', type='INT64')]
                elif defect == 'candidate': row['candidate_ids'] = ['some_other_candidate']
                else: row['planned'] = False
                return result
            with self.subTest(defect=defect):
                report = self.run_audit(max_candidates=1, probe_runner=dishonest_probe)
                self.assertEqual(report['automatic_witness_count'], 0)
                self.assertFalse(report['candidates'][0]['automatic_witness'])

    def test_producer_select_and_dependent_consumer_remain_component_witnesses(self):
        enumeration, schema = fixture()
        enumeration['input']['queries'][0]['role'] = 'computation_source'
        enumeration['input']['queries'][1]['computation_source_query_ids'] = ['q0']
        result = self.run_audit(enumeration, schema)
        self.assertEqual(result['automatic_witness_count'], 3)
        self.assertEqual(result['complete_request_witness_count'], 1)
        self.assertEqual(result['planned_index_read_count'], 3)
        self.assertEqual(result['planned_index_read_with_output_contract_count'], 3)
        self.assertEqual(result['complete_request_planned_index_read_with_output_contract_count'], 1)
        self.assertEqual([row['status'] for row in result['candidates']],
                         ['component_rewrite_witness', 'component_rewrite_witness', 'complete_request_rewrite_witness'])
        self.assertFalse(result['all_candidates_have_complete_request_witness'])
        self.assertEqual(result['candidates'][0]['query_results'][0]['witness_scope'], 'component_only')

    def test_parameter_failure_preserves_a_real_plan_read_without_certifying_it(self):
        def parameter_probe(binary, schema_path, input_path, output_path, *, timeout):
            result = success_result(json.loads(input_path.read_text()))
            row = result['queries'][0]
            row.update(automatic_rewrite_success=False, failure_stage='parameter_contract',
                       error='Declared type differs from production inference')
            # The probe stops before setting its final output-contract flag
            # and candidate IDs, but already reports typed reads and columns.
            row.pop('output_contract_preserved')
            row.pop('candidate_ids')
            return result
        report = self.run_audit(max_candidates=1, probe_runner=parameter_probe)
        self.assertEqual(report['automatic_witness_count'], 0)
        self.assertEqual(report['complete_request_witness_count'], 0)
        self.assertEqual(report['planned_index_read_count'], 1)
        self.assertEqual(report['planned_index_read_with_output_contract_count'], 1)
        self.assertEqual(report['complete_request_planned_index_read_with_output_contract_count'], 1)
        candidate = report['candidates'][0]
        self.assertTrue(candidate['planned_index_read_with_output_contract'])
        self.assertFalse(candidate['automatic_witness'])
        self.assertEqual(candidate['query_results'][0]['failure_stage'], 'parameter_contract')

    def test_catalog_uses_declarations_with_no_tuple_rows_or_ddl_execution(self):
        _, original = fixture()
        result = self.run_audit()
        self.assertFalse(result['executes_ddl'])
        for index, (request, schema) in enumerate(self.calls):
            self.assertEqual(len(schema['schema']['vertex_types']), 3)
            if index < 2:
                self.assertEqual(len(schema['schema']['edge_types']), 1)
                self.assertFalse(request['candidates'][0]['relations'])
            else:
                self.assertEqual(len(schema['schema']['edge_types']), 3)
                self.assertEqual(len(request['candidates'][0]['relations']), 2)
                self.assertEqual({edge['vertex_type_pair_relations'][0]['destination_vertex']
                                  for edge in schema['schema']['edge_types'][1:]}, {'M', 'N'})
            self.assertTrue(request['candidates'][0]['fills'])
            self.assertTrue(all(fill.startswith('FILL ') for fill in request['candidates'][0]['fills']))
        self.assertEqual(original['schema']['edge_types'][0]['properties'], [])

    def test_namespace_collision_is_a_retained_declaration_failure(self):
        enumeration, schema = fixture()
        schema['schema']['vertex_types'][0]['properties'].append(dict(
            property_id=1, property_name='iv_a-native_v0', property_type={'primitive_type': 'DT_SIGNED_INT64'}))
        result = self.run_audit(enumeration, schema)
        self.assertEqual(result['candidates'][0]['status'], 'metadata_declaration_failed')
        self.assertIn('collision', result['candidates'][0]['reason'])
        self.assertEqual(result['automatic_witness_count'], 2)

    def test_unsafe_catalog_domain_and_missing_owner_do_not_disappear(self):
        enumeration, schema = fixture()
        enumeration['input']['queries'][0]['cypher'] = 'MATCH (p) RETURN p'
        enumeration['uses'] = enumeration['uses'][:2]
        result = self.run_audit(enumeration, schema)
        self.assertEqual(result['candidates'][0]['query_results'][0]['failure_stage'], 'catalog_isolation')
        self.assertEqual(result['candidates'][0]['status'], 'no_witness_in_isolated_catalog')
        self.assertEqual(result['candidates'][2]['status'], 'no_related_original_query')
        self.assertEqual(result['raw_candidate_count'], 3)
        self.assertEqual(result['automatic_witness_count'], 1)

    def test_missing_probe_safety_evidence_cannot_certify_any_candidate(self):
        def wrong_probe(*args, **kwargs):
            return {'complete': True, 'covered_candidate_count': 1}
        result = self.run_audit(max_candidates=1, probe_runner=wrong_probe)
        self.assertEqual(result['candidates'][0]['status'], 'probe_failed')
        self.assertEqual(result['automatic_witness_count'], 0)

    def test_generation_readiness_requires_each_raw_candidates_owned_read(self):
        report = self.run_audit()
        ready = require_automatic_witnesses(report)
        self.assertEqual(ready['status'], 'automatic_rewrite_ready')
        self.assertEqual(ready['raw_candidate_count'], 3)
        for defect in ('truncate', 'missing_read', 'missing_query', 'claim_only'):
            broken = copy.deepcopy(report)
            if defect == 'truncate':
                broken['attempted_all_raw_candidates'] = False
            elif defect == 'missing_read':
                broken['candidates'][1]['query_results'][0]['introduced_reads'] = []
            elif defect == 'missing_query':
                broken['candidates'][1]['query_results'] = []
            else:
                broken['candidates'][1]['automatic_witness'] = False
            with self.subTest(defect=defect), self.assertRaises(ValueError):
                require_automatic_witnesses(broken)

    def test_generation_blocks_before_budget_or_rendering_and_retains_denominator(self):
        from unittest.mock import patch
        from selection.generate_rewrites import generate
        enumeration, schema = fixture()
        report = self.run_audit(enumeration, schema)
        report['candidates'][1]['automatic_witness'] = False
        report['automatic_witness_count'] = 2
        ep, sp, output = self.root / 'input.json', self.root / 'schema.yaml', self.root / 'generation'
        ep.write_text(json.dumps(enumeration))
        sp.write_text(yaml.safe_dump(schema))
        with patch('selection.generate_rewrites.check', return_value=report) as certify, \
             patch('selection.generate_rewrites.prepare_joint_jobs') as compose, \
             patch('selection.budget.admit') as admit:
            with self.assertRaisesRegex(ValueError, 'I-b'):
                generate(ep, sp, output, budget_bytes=1, storage_estimates={},
                         verify_automatic_rewrites=True)
        self.assertEqual(certify.call_args.args[:2], (ep, sp))
        compose.assert_not_called()
        admit.assert_not_called()
        self.assertFalse((output / 'prepared.json').exists())
        self.assertEqual(json.loads((output / 'generation-summary.json').read_text())['candidate_count'], 3)
        self.assertEqual(json.loads(ep.read_text()), enumeration)


if __name__ == '__main__':
    unittest.main()
