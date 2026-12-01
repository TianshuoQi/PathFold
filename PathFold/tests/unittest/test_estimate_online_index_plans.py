"""Complete adapter composition with fake metadata plans, never a database."""
import copy
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import yaml

from myscripts import estimate_online_index_plans as adapter
from myscripts.rewrite_index_query import Unsupported
from tests.unittest.test_index_online_request_costs import UPDATE, SOURCE, source, model, lookup, sha


class OnlineAdapterTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.base, self.out = self.root / 'base', self.root / 'output'
        self.base.mkdir()
        self.sources = []
        for i in range(2):
            s = source(UPDATE.replace('score', 'score' + str(i)), SOURCE.replace('score', 'score' + str(i)))
            s['id'], s['role'] = 'source' + str(i), 'computation_source'
            s['computation_source_spec']['catalog_projections'][0]['property'] = 'score' + str(i)
            s['computation_source_spec']['provenance']['file'] = 'update' + str(i) + '.cypher'
            (self.root / ('update' + str(i) + '.cypher')).write_text(UPDATE.replace('score', 'score' + str(i)))
            self.sources.append(s)
        self.consumer = {'id': 'request', 'cypher': 'MATCH(a:STOP) RETURN a.id AS answer',
                         'computation_source_query_ids': ['source0', 'source1']}
        self.ordinary = {'id': 'ordinary', 'cypher': 'RETURN 1 AS answer'}
        self.native = {'input': {'queries': self.sources + [self.consumer, self.ordinary],
                                'constraints': {'relationships': [{'types': ['LINK'], 'unique_endpoints': True}]}},
                       'candidates': [{'id': 'partial'}, {'id': 'full0'}, {'id': 'full1'}],
                       'uses': [{'source': 'source0/0/0'}, {'source': 'source1/0/0'}], 'coverage': []}
        self.schema = {'schema': {'edge_types': [{'type_name': 'LINK', 'vertex_type_pair_relations': [
            {'source_vertex': 'STOP', 'destination_vertex': 'STOP'}]}]}}
        self.stats = {'vertex_type_statistics': [{'type_name': 'STOP', 'count': 4}],
                      'edge_type_statistics': [{'type_name': 'LINK', 'vertex_type_pair_statistics': [
                          {'source_vertex': 'STOP', 'destination_vertex': 'STOP', 'count': 4}]}]}
        self.catalog = {'enumeration': self.native, 'schema': self.schema, 'statistics': self.stats,
                        'accesses': {'partial': {}, 'full0': {}, 'full1': {}}}
        self.columns = [{'name': 'answer', 'type': 'INT64'}]
        self.profile = {'cost_unit': adapter.UNIT, 'context': {'id': 'base'},
            'candidate_costs': {c['id']: {'storage': {'value': '1', 'unit': 'bytes', 'context_id': 'base'}} for c in self.native['candidates']},
            'query_costs': {'request': {'baseline': {'value': None}, 'alternatives': []},
                            'ordinary': {'baseline': {'value': '7'}, 'alternatives': []}},
            'plan_generation': {'complete': False, 'truncated': False}}
        self.job = {'id': 'rewrite-source0', 'cypher': 'MATCH(a:STOP)-[:LINK]->(b:STOP) RETURN a,b,2.0 AS score0'}
        self.plan = {'id': 'partial-plan', 'query_id': 'source0', 'requires': ['partial'],
                     'explicit_views': ['partial'], 'read_use_count': 1, 'semantic_check': 'passed',
                     'cost_scope': 'whole_query_pipeline',
                     'evidence': {'components': [{'owner': 'source0', 'job_id': self.job['id']}],
                                  'full_query_replanned': True}}
        self.prepared = {'jobs': [self.job], 'job_records': {self.job['id']: {'owner': 'source0', 'requires': ['partial']}}}
        self.priced = {'alternatives': [self.plan],
                       'component_estimates': {self.job['id']: {'work': 20, 'rows': 1}},
                       'plan_generation': {'complete': False, 'truncated': False}}
        self.diag = {'id': 'materialized-consumer', 'cypher': 'MATCH(a:STOP) RETURN a.id AS answer /* materialized */'}
        self.proposal = {'id': 'full-plan', 'query_id': 'request', 'source_ids': ['source0', 'source1'],
                         'job_id': self.diag['id'], 'requires': ['full0', 'full1'],
                         'evidence': {'use_indices': [0, 1]}}
        self.rendered = {'cypher': self.diag['cypher'], 'requires': ['full0', 'full1'],
                         'evidence': {'producer_substitutions': [
                             {'source_id': s['id'], 'source_sha256': sha(s['cypher']), 'candidate_id': 'full' + str(i),
                              'producer_execution': 'eliminated_by_complete_materialization',
                              'domain': {'total_carrier_domain': True, 'unique_endpoints': True}}
                             for i, s in enumerate(self.sources)]}}
        self.failed_sources = set()
        self.wrong_value_type = set()
        self.proof_error = None
        self.model = model()
        self.model.update(degree_assumption='uniform_typed_in_and_out_degree', lookup_counts=lookup())
        self.write_inputs()

    def dump(self, path, value):
        path.write_text(json.dumps(value))

    def write_inputs(self):
        self.dump(self.base / 'status.json', {'status': 'needs_cost_data'})
        self.dump(self.base / 'cost-profile.json', self.profile)
        self.dump(self.base / 'native-enumeration.json', self.native)
        self.dump(self.base / 'cost-evidence.json', {'candidate_storage': {}, 'query_estimates': {
            'request': {'work': 10, 'rows': 1}, 'ordinary': {'work': 7, 'rows': 1},
            'source0': {'work': 100, 'rows': 1}, 'source1': {'work': 100, 'rows': 1}}})
        self.dump(self.base / 'source-output.json', {'queries': [{'id': 'baseline:' + q['id'], 'columns': self.columns}
                                                               for q in self.native['input']['queries']]})
        self.dump(self.base / 'prepared.json', {'diagnostic_jobs': [self.diag], 'unpriced_pipeline_proposals': [self.proposal]})
        self.dump(self.base / 'planner-engine.json', {'digest': 'fake-engine'})
        for path in (self.root / 'stats.json', self.base / 'native-statistics.json'):
            self.dump(path, self.stats)
        for path in (self.root / 'schema.yaml', self.base / 'native-schema.yaml'):
            path.write_text(yaml.safe_dump(self.schema))

    def run_adapter(self):
        def probe(_probe, job, _directory, stem, *_args):
            return {'complete': True, 'queries': [{'id': q['id'], 'ok': q['id'] not in self.failed_sources,
                'error': 'fake producer bind failed', 'columns': self.columns if stem == 'materialized-consumers' else [
                    {'name': '__online_carrier', 'type': 'REL'},
                    {'name': '__online_value', 'type': 'STRING' if q['id'] in self.wrong_value_type else 'DOUBLE'}],
                'work': 5 if stem == 'materialized-consumers' else 100, 'rows': 1} for q in job['queries']]}

        def estimate(raw, *_args):
            if raw.get('ok') is not True:
                raise ValueError(raw.get('error', 'Missing complete plan'))
            return {k: raw[k] for k in ('work', 'rows')}

        def prepare(enum, *_args, **_kwargs):
            self.prepared_sources = {q['id'] for q in enum['input']['queries']}
            self.assertTrue(all(q['role'] == 'workload' for q in enum['input']['queries']))
            return copy.deepcopy(self.prepared)

        def prove(*_args):
            if self.proof_error:
                raise self.proof_error
            return copy.deepcopy(self.rendered)

        def evaluate(_native, profile):
            missing = [qid for qid, row in profile['query_costs'].items() if row['baseline']['value'] is None]
            return {'status': 'needs_cost_data' if missing else 'ready', 'missing': missing}

        with patch.object(adapter, 'hypothetical_native_catalog', return_value=copy.deepcopy(self.catalog)), \
             patch.object(adapter, 'EngineGuard') as guard, \
             patch.object(adapter, 'catalog_properties', return_value=[]), \
             patch.object(adapter, 'run_probe', side_effect=probe), \
             patch.object(adapter, 'estimate_plan', side_effect=estimate), \
             patch.object(adapter, 'prepare_joint_jobs', side_effect=prepare), \
             patch.object(adapter, 'plan_batches', return_value={'queries': []}), \
             patch.object(adapter, 'price_joint_jobs', return_value=copy.deepcopy(self.priced)), \
             patch.object(adapter, 'materialized_source_consumer', side_effect=prove) as reprove, \
             patch.object(adapter, 'evaluate_cost_profile', side_effect=evaluate), \
             patch.object(adapter, 'known_problem', side_effect=lambda _n, _p, e: (None, e['missing'])):
            guard.return_value.digest = 'fake-engine'
            result = adapter.extend_profile(self.native, self.base, self.root / 'schema.yaml', self.root / 'stats.json',
                                            self.root, self.model, self.root / 'fake-probe', self.out)
            self.reproof_calls = reprove.call_count
            return result

    def test_full_request_partial_source_and_full_materialization_are_distinct(self):
        profile, evaluation = self.run_adapter()
        self.assertEqual(evaluation['status'], 'ready')
        # Each original: read100 + lookups4+4+4 + writes4 + records8 + fixed3 =127.
        self.assertEqual(profile['query_costs']['request']['baseline']['value'], '265')
        alts = {p['source_plan'] if 'source_plan' in p else p['id']: p for p in profile['query_costs']['request']['alternatives']}
        # Partial normalized source: read20 + same online work27 + recovery4; other producer127, consumer11.
        self.assertEqual(alts['partial-plan']['cost']['value'], '189')
        self.assertEqual(alts['full-plan']['cost']['value'], '6')
        self.assertEqual(profile['query_costs']['ordinary']['baseline']['value'], '8')
        self.assertTrue(all(p['execution_validated'] is False for p in alts.values()))
        self.assertFalse(profile['plan_generation']['complete'])
        self.assertEqual(self.reproof_calls, 1)
        evidence = json.loads((self.out / 'request-cost-evidence.json').read_text())
        changed = evidence['source_alternatives'][0]['changed_producer']
        self.assertEqual(changed['assignment_rows'], 4)
        self.assertEqual(changed['terms']['scalar_write']['work'], '4')
        self.assertIsNone(evidence['runtime_guarantee'])

    def test_complete_pipeline_costs_resolve_only_the_recorded_pipeline_gap(self):
        self.profile['cost_coverage'] = {'complete': False, 'planner_complete': True,
            'unpriced_pipeline_queries': {'request': {'reason': 'unknown full request costs'}},
            'component_errors': {}, 'failed_plans': [], 'missing_baselines': {}}
        self.write_inputs()
        profile, _ = self.run_adapter()
        self.assertTrue(profile['cost_coverage']['complete'])
        self.assertFalse(profile['cost_coverage']['upstream']['complete'])
        self.assertIn('request', profile['cost_coverage']['upstream']['unpriced_pipeline_queries'])
        self.assertFalse(profile['coverage_summary']['complete'])
        self.assertEqual(set(profile['candidate_costs']), {'partial', 'full0', 'full1'})

    def test_known_baselines_cannot_hide_failed_supplied_alternatives(self):
        self.profile['cost_coverage'] = {'complete': False, 'planner_complete': True,
            'failed_plans': [{'id': 'ordinary-unpriced-plan', 'query': 'ordinary'}]}
        self.write_inputs()
        profile, _ = self.run_adapter()
        self.assertFalse(profile['cost_coverage']['complete'])
        self.assertEqual(profile['cost_coverage']['ordinary_failed_plans'][0]['id'], 'ordinary-unpriced-plan')
        self.assertEqual(set(profile['candidate_costs']), {'partial', 'full0', 'full1'})

    def test_current_typed_estimator_refuses_unversioned_base_costs(self):
        self.stats['selection_statistics'] = {'version': 1}
        self.write_inputs()
        with self.assertRaisesRegex(ValueError, 'Cost-model version differs'):
            self.run_adapter()

    def test_legacy_batch_refuses_partial_physical_feature_costs(self):
        self.stats['selection_statistics'] = {'version': 1, 'cost_model_version': 'physical-work-v1'}
        self.write_inputs()
        with self.assertRaisesRegex(ValueError, 'complete physical request pricing'):
            self.run_adapter()

    def test_one_failed_producer_never_leaves_a_partial_or_zero_baseline(self):
        self.failed_sources = {'source1'}
        profile, evaluation = self.run_adapter()
        self.assertEqual(self.prepared_sources, {'source0'})
        self.assertIsNone(profile['query_costs']['request']['baseline']['value'])
        self.assertEqual(profile['query_costs']['request']['alternatives'], [])
        self.assertEqual(evaluation['missing'], ['request'])
        errors = profile['online_request_estimation']['errors']
        self.assertIn('source1', errors)
        self.assertNotIn('source0', errors)
        self.assertIn('request', errors)

    def test_unsupported_original_provenance_is_recorded_as_that_source(self):
        (self.root / 'update1.cypher').write_text('different producer')
        profile, _ = self.run_adapter()
        self.assertEqual(self.prepared_sources, {'source0'})
        self.assertIn('source1', profile['online_request_estimation']['errors'])
        self.assertIsNone(profile['query_costs']['request']['baseline']['value'])

    def test_wrong_original_scalar_type_cannot_become_a_priced_update(self):
        self.wrong_value_type = {'source1'}
        profile, _ = self.run_adapter()
        self.assertEqual(self.prepared_sources, {'source0'})
        self.assertIsNone(profile['query_costs']['request']['baseline']['value'])
        self.assertIn('declared scalar type', profile['online_request_estimation']['errors']['source1'])

    def test_missing_materialized_job_is_a_recorded_local_failure(self):
        self.proposal['job_id'] = 'missing-materialized-job'
        self.write_inputs()
        profile, _ = self.run_adapter()
        self.assertEqual(len(profile['query_costs']['request']['alternatives']), 1)
        self.assertIn('full-plan', profile['online_request_estimation']['errors'])

    def test_missing_typed_edge_count_is_unknown_not_zero_writes(self):
        self.stats['edge_type_statistics'] = []
        self.write_inputs()
        profile, _ = self.run_adapter()
        self.assertEqual(self.prepared_sources, set())
        self.assertIsNone(profile['query_costs']['request']['baseline']['value'])
        self.assertIn('unknown count is not zero', profile['online_request_estimation']['errors']['source0'])

    def test_malformed_partial_plan_is_local_failure_other_alternative_survives(self):
        bad = copy.deepcopy(self.plan)
        bad['id'] = 'bad'
        bad['evidence']['components'][0]['job_id'] = 'missing-job'
        self.priced['alternatives'].insert(0, bad)
        profile, _ = self.run_adapter()
        alts = profile['query_costs']['request']['alternatives']
        self.assertEqual(len(alts), 2)
        self.assertIn('request/source-plan/bad', profile['online_request_estimation']['errors'])
        self.assertNotIn('request', profile['online_request_estimation']['errors'])

    def test_current_rule_rejection_blocks_saved_full_materialization(self):
        self.proof_error = Unsupported('Current carrier proof fails')
        profile, _ = self.run_adapter()
        self.assertEqual(len(profile['query_costs']['request']['alternatives']), 1)
        self.assertIn('full-plan', profile['online_request_estimation']['errors'])
        self.assertIsNotNone(profile['query_costs']['request']['baseline']['value'])

    def test_saved_consumer_or_source_hash_drift_cannot_eliminate_online_writes(self):
        for mode in ('consumer', 'source', 'requires'):
            with self.subTest(mode=mode):
                old = copy.deepcopy(self.rendered)
                if mode == 'consumer':
                    self.rendered['cypher'] += ' changed'
                elif mode == 'source':
                    self.rendered['evidence']['producer_substitutions'][0]['source_sha256'] = 'wrong'
                else:
                    self.rendered['requires'] = ['full0']
                profile, _ = self.run_adapter()
                self.assertEqual(len(profile['query_costs']['request']['alternatives']), 1)
                self.assertIn('full-plan', profile['online_request_estimation']['errors'])
                self.rendered = old

    def test_different_native_statistics_are_rejected_before_any_planning(self):
        self.dump(self.base / 'native-statistics.json', {})
        with self.assertRaisesRegex(ValueError, 'Schema/statistics differ'):
            self.run_adapter()

    def test_changed_workload_is_rejected_even_when_candidates_match(self):
        self.catalog = copy.deepcopy(self.catalog)
        self.catalog['enumeration']['input']['queries'][-1]['cypher'] = 'RETURN 2'
        with self.assertRaisesRegex(ValueError, 'Usage proofs or workload inputs changed'):
            self.run_adapter()


if __name__ == '__main__':
    unittest.main()
