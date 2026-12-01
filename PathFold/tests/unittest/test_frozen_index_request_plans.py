"""Frozen complete-request preparation without executing a graph query."""
import copy
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from myscripts import frozen_index_request_plans as frozen
from myscripts.index_online_request_costs import compile_terminal_edge_update
from myscripts.rewrite_index_query import Unsupported
from tests.unittest.test_index_online_request_costs import UPDATE, source, carrier, sha


class FrozenRequestPlanTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        (self.root / 'original-update.cypher').write_text(UPDATE)
        self.source = source()
        self.source['role'] = 'computation_source'
        self.query = {'id': 'route', 'cypher': 'MATCH(a:STOP {id:$start}),(b:STOP {id:$end}) '
                      'OPTIONAL MATCH(a)-[p:LINK* WSHORTEST(score)]-(b) RETURN cost(p) AS answer',
                      'parameter_types': {'start': 'INT64', 'end': 'INT64'},
                      'computation_source_query_ids': [self.source['id']]}
        self.native = {'input': {'queries': [self.source, self.query],
                                'constraints': {'relationships': [{'types': ['LINK'], 'unique_endpoints': True}]}},
                       'candidates': [{'id': 'C'}]}
        self.schema = {'schema': {'edge_types': [{'type_name': 'LINK', 'properties': [],
            'vertex_type_pair_relations': [{'source_vertex': 'STOP', 'destination_vertex': 'STOP'}]}]}}
        self.compiled = compile_terminal_edge_update(self.source, UPDATE, carrier())
        self.proof = {'producer_substitutions': [{'source_id': self.source['id'], 'candidate_id': 'C'}],
                      'execution_equivalence': 'must_be_checked_separately'}
        self.job = {'id': 'consumer-job', 'cypher': self.query['cypher'].replace('WSHORTEST(score)', 'WSHORTEST(auto_score)')}
        self.prepared = {'diagnostic_jobs': [self.job], 'unpriced_pipeline_proposals': [{
            'id': 'full-plan', 'query_id': 'route', 'job_id': 'consumer-job',
            'source_ids': [self.source['id']], 'requires': ['C']}]}
        self.alternative = {'id': 'full-plan', 'requires': ['C'], 'cost': {'value': '3'},
                            'cost_scope': 'whole_query_pipeline', 'semantic_check': 'rule_checked_under_declared_contracts'}
        self.profile = {'context': {'id': 'point-model-frozen'}, 'query_costs': {
            'route': {'baseline': {'value': '10'}, 'alternatives': [self.alternative]}}}
        self.evidence = {'compiled': {self.source['id']: self.compiled}, 'source_alternatives': [],
                         'materialized_alternatives': [{'query': 'route', 'plan': 'full-plan', 'proof': self.proof,
                            'estimate': {'consumer_sha256': sha(self.job['cypher']), 'producer_source_ids': [], 'work': '3'}}]}
        self.rendered = {'cypher': self.job['cypher'], 'requires': ['C'], 'evidence': self.proof}

    def prepare(self, plan_id=None, selected=None):
        decision = {'query': 'route', 'plan': plan_id, 'baseline_cost': '10',
                    'cost': '10' if plan_id is None else '3'}
        with patch.object(frozen, 'validate_materialized_proposal', return_value=copy.deepcopy(self.rendered)) as validate:
            result = frozen.prepare_frozen_pipeline_plan(self.native, query_id='route', decision=decision,
                selected_candidates=['C'] if selected is None else selected, profile=self.profile,
                native_prepared=self.prepared, online_evidence=self.evidence, accesses={'C': {}},
                source_schema=self.schema, source_root=self.root)
            self.proof_calls = validate.call_count
            return result

    def test_baseline_keeps_original_update_once_per_request_and_explicit_schema(self):
        plan = self.prepare()
        ddl = ['ALTER TABLE `LINK` ADD `score` DOUBLE;']
        self.assertEqual(plan['baseline_schema_commands'], ddl)
        self.assertEqual(plan['selected_schema_commands'], ddl)
        request = frozen.instantiate_frozen_pipeline_request(plan, self.query, {'start': 1, 'end': 2}, request_id='instance', weight='3/2')
        self.assertEqual(request['weight'], '3/2')
        for arm in ('baseline', 'selected'):
            self.assertEqual(request[arm]['online_commands'], [UPDATE])
            self.assertEqual(request[arm]['requires'], [])
            self.assertEqual(request[arm]['pipeline_contract'], 'full_request')
            self.assertNotIn('$start', request[arm]['cypher'])
        self.assertEqual(self.proof_calls, 0)

    def test_full_materialization_rechecks_proof_and_removes_only_selected_online_stages(self):
        plan = self.prepare('full-plan')
        self.assertEqual(self.proof_calls, 1)
        self.assertEqual(plan['baseline']['online_commands'], [UPDATE])
        self.assertEqual(plan['selected']['online_commands'], [])
        self.assertEqual(plan['selected']['requires'], ['C'])
        self.assertEqual(plan['selected_schema_commands'], [])
        self.assertFalse(plan['selected']['prerequisites_verified'])
        self.assertEqual(plan['selected']['evidence']['full_domain_presence_and_value_validation'], 'unknown_until_executed')

    def test_missing_selected_candidate_is_not_replaced_by_baseline_or_consumer_only(self):
        with self.assertRaisesRegex(Unsupported, 'outside the selected deployment'):
            self.prepare('full-plan', selected=[])

    def test_partial_estimated_source_rewrite_remains_explicitly_unsupported(self):
        self.alternative['source_plan'] = 'source-partial'
        with self.assertRaisesRegex(Unsupported, 'no proved executable carrier writeback'):
            self.prepare('full-plan')

    def test_parameter_changes_never_reselect_or_change_producer_definitions(self):
        plan = self.prepare('full-plan')
        first = frozen.instantiate_frozen_pipeline_request(plan, self.query, {'start': 1, 'end': 2}, request_id='a', weight=1)
        second = frozen.instantiate_frozen_pipeline_request(plan, self.query, {'start': 3, 'end': 4}, request_id='b', weight=2)
        self.assertNotEqual(first['selected']['cypher'], second['selected']['cypher'])
        self.assertEqual(first['baseline']['online_commands'], second['baseline']['online_commands'])
        self.assertEqual(first['selected']['requires'], second['selected']['requires'])
        self.assertEqual(first['frozen_pipeline_fingerprint'], second['frozen_pipeline_fingerprint'])

    def test_existing_output_field_requires_exact_type_and_needs_no_ddl(self):
        props = self.schema['schema']['edge_types'][0]['properties']
        props.append({'property_name': 'score', 'property_type': {'primitive_type': 'DT_DOUBLE'}})
        self.assertEqual(self.prepare()['baseline_schema_commands'], [])
        props[0]['property_type'] = {'primitive_type': 'DT_SIGNED_INT64'}
        with self.assertRaisesRegex(Unsupported, 'conflicting property type'):
            self.prepare()

    def test_source_provenance_or_uniqueness_drift_is_rejected(self):
        (self.root / 'original-update.cypher').write_text(UPDATE + ' ')
        with self.assertRaisesRegex(ValueError, 'hash mismatch'):
            self.prepare()
        (self.root / 'original-update.cypher').write_text(UPDATE)
        self.native['input']['constraints']['relationships'] = []
        with self.assertRaisesRegex(Unsupported, 'uniqueness is no longer declared'):
            self.prepare()

    def test_frozen_plan_mutation_is_detected_before_parameter_binding(self):
        plan = self.prepare()
        plan['selected']['online_commands'] = []
        with self.assertRaisesRegex(Unsupported, 'changed before parameter binding'):
            frozen.instantiate_frozen_pipeline_request(plan, self.query, {'start': 1, 'end': 2}, request_id='a', weight=1)

    def test_cost_or_materialization_evidence_drift_is_rejected(self):
        self.profile['query_costs']['route']['baseline']['value'] = '9'
        with self.assertRaisesRegex(Unsupported, 'baseline cost differs'):
            self.prepare()
        self.profile['query_costs']['route']['baseline']['value'] = '10'
        self.evidence['materialized_alternatives'][0]['estimate']['consumer_sha256'] = 'other-consumer'
        with self.assertRaisesRegex(Unsupported, 'evidence differs'):
            self.prepare('full-plan')


if __name__ == '__main__':
    unittest.main()
