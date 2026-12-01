import copy
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock, patch

from myscripts.estimate_bi_index_costs import Statistics, estimate_plan
from myscripts.index_cost_preparation import VERSION, cost_job, validate
from selection.estimate import priced_problem
from selection.hetionet_implicit_prepare import _metadata
from selection.tests.test_coverage_provenance import fixture


def row(identifier='q', stage='execution_preparation'):
    return {'id': identifier, 'ok': True, 'logical_plan_stage': stage,
            'cardinality': 10, 'cost': 10,
            'operators': {'type': 'SCAN_NODE_TABLE', 'cardinality': 10, 'children': []},
            'execution_cost': {'model': 'execution-work-v2', 'unit': 'estimated_execution_work',
                'stage': 'execution_preparation', 'supported': True, 'work': 123, 'reason': ''}}


class CostPreparationTests(unittest.TestCase):
    def test_complete_cost_jobs_use_execution_preparation_in_every_model(self):
        original = {'id': 'baseline:q', 'cypher': 'RETURN 1'}
        for model in (None, 'typed-ndv-fd-v2', 'physical-work-v1', 'execution-work-v2'):
            with self.subTest(model=model):
                stats = {'selection_statistics': {'cost_model_version': model}}
                actual = cost_job(original, 'q', stats)
                self.assertTrue(actual['execution_plan'])
                self.assertEqual(actual['cost_preparation_version'], VERSION)
                self.assertEqual(actual.get('physical_features', False), model == 'physical-work-v1')
        self.assertEqual(original, {'id': 'baseline:q', 'cypher': 'RETURN 1'})

    def test_missing_parameter_context_cannot_receive_pre_optimizer_cost(self):
        original = {'id': 'baseline:q', 'cypher': 'RETURN $x', 'parameter_types': {'x': 'INT64'}}
        with self.assertRaisesRegex(ValueError, 'bound parameter values'):
            cost_job(original, 'q')
        actual = cost_job(original, 'q', {'selection_statistics': {'query_parameters': {'q': {'x': 7}}}})
        self.assertNotIn('$x', actual['cypher'])
        self.assertNotIn('parameter_types', actual)
        self.assertEqual(original['cypher'], 'RETURN $x')

    def test_stage_validation_rejects_old_missing_duplicate_and_unsuccessful_records(self):
        jobs = [cost_job({'id': 'q', 'cypher': 'RETURN 1'})]
        for result in ({'complete': True, 'queries': [row(stage='before_optimizer')]},
                       {'complete': True, 'queries': [{**row(), 'logical_plan_stage': None}]},
                       {'complete': True, 'queries': []},
                       {'complete': True, 'queries': [row(), row()]},
                       {'complete': True, 'queries': [{**row(), 'ok': False}]}):
            with self.subTest(result=result), self.assertRaises(ValueError):
                validate(jobs, result)
        good = {'complete': True, 'queries': [row()]}
        self.assertIs(validate(jobs, good), good)
        self.assertIs(validate(jobs, {'complete': False, 'queries': []}, allow_partial=True)['complete'], False)
        with self.assertRaisesRegex(ValueError, 'before_optimizer'):
            validate(jobs, {'complete': False, 'queries': [row(stage='before_optimizer')]}, allow_partial=True)

    def test_hetionet_prices_both_baseline_and_alternative_after_optimization(self):
        with tempfile.TemporaryDirectory() as directory:
            folder = Path(directory)
            stats = folder / 'statistics.json'
            stats.write_text('{}')
            request = {'stats_path': str(stats), 'queries': [
                {'id': 'baseline:q', 'cypher': 'RETURN 1'}, {'id': 'alternative:q', 'cypher': 'RETURN 1'}]}
            def run(argv, **kwargs):
                payload = json.loads(Path(argv[1]).read_text())
                self.assertTrue(all(job['execution_plan'] for job in payload['queries']))
                Path(argv[2]).write_text(json.dumps({'complete': True, 'executes_queries': False,
                    'queries': [row(job['id']) for job in payload['queries']]}))
            with patch('selection.hetionet_implicit_prepare.subprocess.run', side_effect=run):
                result = _metadata('probe', request, folder, 'cost', Mock(), for_cost=True)
            self.assertEqual(len(result['queries']), 2)
            self.assertNotIn('execution_plan', request['queries'][0])

    def test_binding_metadata_keeps_its_non_cost_mode(self):
        with tempfile.TemporaryDirectory() as directory:
            folder = Path(directory)
            def run(argv, **kwargs):
                payload = json.loads(Path(argv[1]).read_text())
                self.assertNotIn('execution_plan', payload['queries'][0])
                Path(argv[2]).write_text(json.dumps({'complete': True, 'executes_queries': False,
                    'queries': [row(stage='before_optimizer')]}))
            with patch('selection.hetionet_implicit_prepare.subprocess.run', side_effect=run):
                _metadata('probe', {'queries': [{'id': 'q', 'cypher': 'RETURN $x',
                    'parameter_types': {'x': 'INT64'}}]}, folder, 'binding', Mock())


class ProductionExecutionWorkTests(unittest.TestCase):
    def setUp(self):
        self.statistics = {'vertex_type_statistics': [], 'edge_type_statistics': [],
                           'selection_statistics': {'cost_model_version': 'execution-work-v2'}}

    def estimate(self, plan):
        return estimate_plan(plan, 'RETURN 1', Statistics(self.statistics))

    def test_production_export_is_authoritative_and_retains_unit(self):
        estimate = self.estimate(row())
        self.assertEqual(estimate['work'], 123)
        self.assertEqual(estimate['rows'], 10)
        self.assertEqual(estimate['cost_unit'], 'estimated_execution_work')
        self.assertEqual(estimate['model_version'], 'execution-work-v2')
        self.assertEqual(estimate['operator_counts'], {'SCAN_NODE_TABLE': 1})
        self.assertFalse(estimate['runtime_measurements_used_for_selection'])

    def test_unsupported_wrong_stage_version_or_unit_never_falls_back(self):
        for field, value in (('model', 'old'), ('unit', 'estimated_row_work'),
                             ('stage', 'before_optimizer'), ('supported', False),
                             ('supported', 1), ('work', -1), ('work', True),
                             ('work', 1.5), ('work', 2**64)):
            plan = row()
            plan['execution_cost'][field] = value
            with self.subTest(field=field, value=value), self.assertRaises(ValueError):
                self.estimate(plan)
        for plan in (row(stage='before_optimizer'), {key: value for key, value in row().items()
                                                    if key != 'execution_cost'}):
            with self.assertRaises(ValueError):
                self.estimate(plan)

    def test_shared_model_versions_are_explicit_and_cannot_mix(self):
        old = row()
        old['execution_cost']['model'] = 'execution-work-v1'
        with self.assertRaises(ValueError):
            self.estimate(old)
        self.statistics['selection_statistics']['cost_model_version'] = 'execution-work-v1'
        self.assertEqual(self.estimate(old)['model_version'], 'execution-work-v1')
        with self.assertRaises(ValueError):
            self.estimate(row())

    def test_existing_models_do_not_switch_to_production_cost_implicitly(self):
        statistics = copy.deepcopy(self.statistics)
        del statistics['selection_statistics']['cost_model_version']
        estimate = estimate_plan(row(), 'RETURN 1', Statistics(statistics))
        self.assertEqual(estimate['work'], 10)
        self.assertNotIn('execution_cost', estimate)

    def test_selection_refuses_mixed_old_and_new_cost_units(self):
        enumeration, prepared, storage, costs = fixture()
        costs['baseline:q']['cost_unit'] = 'estimated_execution_work'
        with self.assertRaisesRegex(ValueError, 'same cost unit'):
            priced_problem(enumeration, prepared, storage, costs)
        costs['j']['cost_unit'] = 'estimated_execution_work'
        problem = priced_problem(enumeration, prepared, storage, costs)
        self.assertEqual(problem['cost_unit'], 'estimated_execution_work')
        self.assertEqual(problem['execution_policy']['costs'], 'estimated_execution_work')


if __name__ == '__main__':
    unittest.main()
