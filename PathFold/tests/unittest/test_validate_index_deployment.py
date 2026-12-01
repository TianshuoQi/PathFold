"""Training-only frozen plan policies and honest held-out weighted coverage."""
import copy
from fractions import Fraction
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from myscripts import validate_index_deployment as deployment
from myscripts.index_runtime_workload import expand_execution_workload
from myscripts.validate_index_deployment import freeze_policy, deployment_query, deployment_weights, deployment_summary, selection_training_support


class DeploymentPolicyTests(unittest.TestCase):
    def setUp(self):
        self.shared = {'candidates': [], 'uses': [], 'input': {'queries': [
            {'id': 'shape', 'templates': ['bi'], 'parameter_types': {'id': 'INT64'},
             'cypher': 'RETURN $id AS result', 'executions': [
                 {'template': 'bi', 'parameters': {'id': 1}, 'count': 90},
                 {'template': 'bi', 'parameters': {'id': 2}, 'count': 10}]}]}}
        self.training, _ = expand_execution_workload(self.shared)
        self.profile = {'budget_bytes': 200, 'context': {'physical_access_context': 'rows'},
                        'candidate_costs': {'a': {'storage': {'value': '100', 'unit': 'bytes'}, 'requires': []},
                                            'b': {'storage': {'value': '100', 'unit': 'bytes'}, 'requires': []}},
                        'query_costs': {}}
        for q in self.training['input']['queries']:
            one = q['parameters']['id'] == 1
            self.profile['query_costs'][q['id']] = {'baseline': {'value': '10'}, 'alternatives': [
                {'id': 'stable', 'requires': ['a'], 'cost': {'value': '2' if one else '8'}},
                {'id': 'rare-fast', 'requires': ['b'], 'cost': {'value': '9' if one else '1'}}]}
        self.prepared = {'pending_plans': [
            {'id': name, 'query_id': 'shape', 'requires': [cid],
             'evidence': {'components': [{'owner': 'shape', 'job_id': name}]}}
            for name, cid in [('stable', 'a'), ('rare-fast', 'b')]],
            'jobs': [{'id': name, 'cypher': 'RETURN $id AS result'} for name in ('stable', 'rare-fast')]}

    def policy(self, **kwargs):
        return freeze_policy(self.training, self.profile, self.prepared, ['a', 'b'], **kwargs)

    def holdout(self):
        source = copy.deepcopy(self.shared)
        source['input']['queries'][0]['executions'] = [
            {'template': 'bi', 'parameters': {'id': 3}, 'count': 1},
            {'template': 'bi', 'parameters': {'id': 4}, 'count': 1}]
        return expand_execution_workload(source)[0]['input']['queries']

    def test_policy_uses_training_arrivals_and_does_not_select_using_holdout(self):
        policy = self.policy()
        decision = policy['decisions']['shape']
        self.assertEqual(decision['plan_id'], 'stable')
        self.assertEqual(decision['training_weighted_baseline_seconds'], '1000')
        self.assertEqual(decision['training_weighted_policy_seconds'], '260')
        for query in self.holdout():
            text, selected = deployment_query(query, policy)
            self.assertEqual(selected, 'stable')
            self.assertNotIn('$id', text)
        self.assertFalse(policy['holdout_plan_selection'])

    def test_missing_slow_training_sample_cannot_make_a_plan_look_faster(self):
        expensive = next(q for q in self.training['input']['queries'] if q['parameters']['id'] == 1)
        entry = self.profile['query_costs'][expensive['id']]
        entry['alternatives'] = [p for p in entry['alternatives'] if p['id'] != 'rare-fast']
        self.assertEqual(self.policy()['decisions']['shape']['plan_id'], 'stable')
        entry['alternatives'] = []
        self.assertIsNone(self.policy()['decisions']['shape']['plan_id'])

    def test_budget_and_dependency_closure_are_checked(self):
        with self.assertRaisesRegex(ValueError, 'exceeds'):
            self.policy(budget_bytes=150)
        self.profile['candidate_costs']['a']['requires'] = ['b']
        policy = freeze_policy(self.training, self.profile, self.prepared, ['a'])
        self.assertEqual(policy['selected'], ['a', 'b'])
        self.profile['candidate_costs']['b']['requires'] = ['a']
        with self.assertRaisesRegex(ValueError, 'cycle'):
            self.policy()

    def test_comparison_support_is_frozen_instead_of_reselecting_on_full_profile(self):
        rare = next(q['id'] for q in self.training['input']['queries'] if q['parameters']['id'] == 2)
        self.assertEqual(self.policy()['decisions']['shape']['plan_id'], 'stable')
        selection = {'comparison_common_query_ids': [rare],
            'execution_policy': {'groups': {'shape': {'training_instances': [rare]}}}}
        support = selection_training_support(selection)
        frozen = self.policy(training_instance_ids=support,
                             expected_query_plans=[{'query': 'shape', 'plan': 'rare-fast', 'cost': '1'}])
        self.assertEqual(frozen['decisions']['shape']['plan_id'], 'rare-fast')
        self.assertEqual(frozen['training_support_instance_ids'], [rare])
        self.assertEqual(frozen['training_arrivals_by_template']['bi'], 100)
        with self.assertRaisesRegex(ValueError, 'differs from the frozen'):
            self.policy(training_instance_ids=support,
                        expected_query_plans=[{'query': 'shape', 'plan': 'stable'}])
        selection['comparison_common_query_ids'] = []
        with self.assertRaisesRegex(ValueError, 'support differs'):
            selection_training_support(selection)

    def test_holdout_parameters_must_be_disjoint_and_source_must_match(self):
        policy = self.policy()
        with self.assertRaisesRegex(ValueError, 'overlaps training'):
            deployment_query(self.training['input']['queries'][0], policy)
        query = self.holdout()[0]
        query['shared_query_sha256'] = 'different'
        with self.assertRaisesRegex(ValueError, 'source differs'):
            deployment_query(query, policy)

    def test_fixed_workload_is_explicit_and_keeps_the_frozen_source(self):
        policy = self.policy()
        query = self.training['input']['queries'][0]
        _, plan = deployment_query(query, policy, validation_mode='fixed-workload')
        self.assertEqual(plan, policy['decisions'][query['shared_query_id']]['plan_id'])
        with self.assertRaisesRegex(ValueError, 'frozen training parameters'):
            deployment_query(self.holdout()[0], policy, validation_mode='fixed-workload')
        changed = copy.deepcopy(query)
        changed['shared_query_sha256'] = 'changed'
        with self.assertRaisesRegex(ValueError, 'source differs'):
            deployment_query(changed, policy, validation_mode='fixed-workload')

    def test_holdout_mix_and_missing_costs_keep_full_weight(self):
        policy, queries = self.policy(), self.holdout()
        weights = deployment_weights(queries, policy, 'training-template-mix')
        self.assertEqual(set(weights.values()), {Fraction(50)})
        self.assertEqual(sum(weights.values()), 100)
        observed = deployment_weights(queries, policy, 'observed')
        self.assertEqual(sum(observed.values()), 2)
        measured = {queries[0]['id']: {'status': 'measured', 'baseline': {'seconds': '10'}, 'policy': {'seconds': '2'}}}
        report = deployment_summary(queries, measured, weights)
        self.assertEqual(report['weighted_speedup_on_measured_instances'], '5')
        self.assertIsNone(report['full_workload_speedup'])
        self.assertEqual(report['unmeasured_weight'], '50')
        self.assertEqual(report['status'], 'partial_unknown_costs')
        measured[queries[1]['id']] = {'status': 'measured', 'baseline': {'seconds': '10'}, 'policy': {'seconds': '20'}}
        report = deployment_summary(queries, measured, weights)
        self.assertEqual(report['full_workload_speedup'], '10/11')
        self.assertFalse(report['holdout_plan_selection'])

    def test_single_observation_cli_passes_zero_warmup_to_every_read(self):
        """Exercise both CLI read paths with fake execution and no database."""
        for batch_size in (1, 8):
            with self.subTest(batch_size=batch_size), tempfile.TemporaryDirectory() as temporary:
                root = Path(temporary)
                train, output, database = root / 'training', root / 'output', root / 'database'
                train.mkdir(); database.mkdir()
                source_snapshot = [('schema', 1, 1)]
                engine = 'e' * 64
                profile = copy.deepcopy(self.profile)
                profile['context'] = {
                    'id': 'training', 'physical_access_context': deployment.NATIVE_BACKEND,
                    'index_rewrite_policy': deployment.INDEX_REWRITE_POLICY,
                    'storage_baseline_policy': deployment.STORAGE_BASELINE,
                    'measurement_protocol': {'timed_runs': 1, 'warmup_runs': 0},
                    'fingerprints': {'engine': engine, 'dataset': deployment.fingerprint(source_snapshot)}}
                holdout = copy.deepcopy(self.shared)
                holdout['input']['queries'][0]['executions'] = [
                    {'template': 'bi', 'parameters': {'id': 3}, 'count': 1},
                    {'template': 'bi', 'parameters': {'id': 4}, 'count': 1}]
                values = {train / 'cost-profile.json': profile,
                          train / 'execution-enumeration.json': self.training,
                          train / 'prepared.json': self.prepared,
                          train / 'native-builds.json': {'a': {'commands': []}},
                          root / 'selection.json': {'selected': ['a'], 'budget_bytes': 200},
                          root / 'holdout.json': holdout, root / 'manifest.json': {}}
                for path, value in values.items():
                    path.write_text(json.dumps(value))
                calls = []

                def raw(jobs, *, runs, warmup):
                    self.assertEqual((runs, warmup), (1, 0))
                    calls.extend(q['id'] for q in jobs)
                    return {'complete': True, 'process_status': 0, 'queries': [
                        {'id': q['id'], 'ok': True, 'samples': [
                            {'phase': 'timed', 'elapsed_ms': 10, 'ok': True, 'row_count': 1,
                             'result_sha256': 'a' * 64, 'schema_sha256': 'b' * 64}]} for q in jobs]}

                def fake_batch(runner, db, jobs, folder, stem, **options):
                    return raw(jobs, runs=options['runs'], warmup=options['warmup'])

                def fake_reads(runner, db, entries, folder, **options):
                    return {e['stem']: raw([e['query']], runs=options['runs'], warmup=options['warmup']) for e in entries}

                class Guard:
                    digest = engine
                    def __init__(self, runner): pass
                    def verify(self, **kwargs): pass

                with patch.object(deployment, 'EngineGuard', Guard), \
                     patch.object(deployment, 'snapshot', return_value=source_snapshot), \
                     patch.object(deployment, 'clone_owned_database', side_effect=lambda src, dst, reason: dst.mkdir()), \
                     patch.object(deployment, 'normalize_owned_clone'), \
                     patch.object(deployment, 'materialize_native', return_value={'a': {'value': 100}}), \
                     patch.object(deployment, 'run_batch', side_effect=fake_batch), \
                     patch.object(deployment, 'collect_read_jobs', side_effect=fake_reads):
                    code = deployment.main(['--training', str(train), '--selection', str(root / 'selection.json'),
                        '--enumeration', str(root / 'holdout.json'), '--manifest', str(root / 'manifest.json'),
                        '--database', str(database), '--output', str(output), '--runs', '1', '--warmup', '0',
                        '--query-batch-size', str(batch_size)])
                self.assertEqual(code, 0)
                self.assertEqual(calls.count('baseline'), 4)
                self.assertEqual(calls.count('stable'), 2)
                session = json.loads((output / 'deployment-session.json').read_text())
                completed = json.loads((output / 'deployment-completed.json').read_text())
                self.assertEqual((session['runs'], session['warmup']), (1, 0))
                self.assertEqual(completed['context']['measurement_protocol'], {'timed_runs': 1, 'warmup_runs': 0})
                for row in json.loads((output / 'deployment-measurements.json').read_text()).values():
                    self.assertEqual((row['baseline']['sample_count'], row['baseline']['warmup_count']), (1, 0))
                    self.assertEqual((row['policy']['sample_count'], row['policy']['warmup_count']), (1, 0))


if __name__ == '__main__':
    unittest.main()
