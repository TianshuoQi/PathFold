import copy
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from selection.lsqb_plan_cost_experiment import Experiment, alignment, batch_costs, completed_preparation
from selection.lsqb_implicit_experiment import BUDGETS, HISTORIES
from selection.select import METHODS, save
from myscripts.index_cost_preparation import cost_job


class GeneratedPlanPricingTest(unittest.TestCase):
    def problem(self):
        return {'queries': [{'id': 'q1', 'frequency': '1/2', 'baseline_cost': 100,
                            'plans': [{'id': 'p', 'requires': ['i'], 'cost': 10}]},
                           {'id': 'q2', 'frequency': '1/2', 'baseline_cost': 20, 'plans': []}]}

    def test_explicit_prices_reject_implicit_search_or_query_execution(self):
        jobs = [cost_job({'id': 'p', 'cypher': 'RETURN 1', 'wire_columns': True})]
        raw = {'complete': True, 'executes_queries': False, 'uses_fill_rewriter': False,
            'queries': [{'id': 'p', 'ok': True, 'logical_plan_stage': 'execution_preparation',
                'execution_cost': {'model': 'execution-work-v2', 'unit': 'estimated_execution_work',
                    'stage': 'execution_preparation', 'supported': True, 'work': 17},
                'index_rewrite_search': {'compared': False, 'alternatives': 0},
                'wire_column_source': 'GResultSchema_alias_contract',
                'wire_columns': [{'name': '1', 'type': 'INT64'}]}]}
        self.assertEqual(batch_costs(jobs, raw)['p']['work'], 17)
        mutated = copy.deepcopy(raw)
        mutated['queries'][0]['index_rewrite_search'] = {'compared': True, 'alternatives': 2}
        with self.assertRaisesRegex(ValueError, 'searched implicit'):
            batch_costs(jobs, mutated)
        mutated = copy.deepcopy(raw)
        mutated['executes_queries'] = True
        with self.assertRaisesRegex(ValueError, 'must not execute'):
            batch_costs(jobs, mutated)

    def test_pending_generation_baselines_require_complete_successful_prices(self):
        prepared = {'jobs': [{'id': 'p'}], 'missing_baselines': {'q1': ['q1']},
                    'unpriced_pipeline_queries': {'q2': 'unsupported'}, 'output_contract': {}}
        costs = {'baseline:q1': {'work': 100}, 'p': {'work': 10}}
        result = completed_preparation(prepared, {'q1': {}}, costs)
        self.assertEqual(result['missing_baselines'], [])
        self.assertEqual(prepared['missing_baselines'], {'q1': ['q1']})
        self.assertEqual(result['unpriced_pipeline_queries'], prepared['unpriced_pipeline_queries'])
        with self.assertRaises(ValueError):
            completed_preparation(prepared, {'q1': {}}, {'p': {'work': 10}})
        with self.assertRaises(ValueError):
            completed_preparation(prepared, {'q1': {}}, {**costs, 'baseline:q1': {'work': None}})
    def test_validation_never_reprices_or_reselects_for_either_cost_difference(self):
        problem = self.problem()
        before = copy.deepcopy(problem)
        row = {'cost': 10, 'baseline_cost': 100, 'evidence': '/example', 'used_candidates': ['i']}
        self.assertEqual(alignment(problem, {(('i',), 'q1'): row})['status'], 'passed')
        for cost, status in [(8, 'implicit_cheaper'), (12, 'implicit_more_expensive')]:
            audit = alignment(problem, {(('i',), 'q1'): {**row, 'cost': cost}})
            self.assertEqual(audit['status'], 'cost_differences_require_diagnosis')
            self.assertEqual(audit['regressions'][0]['status'], status)
            self.assertFalse(audit['model_modified'])
            self.assertFalse(audit['rewrite_costs_used_for_selection'])
            self.assertEqual(problem, before)

    def test_selection_finishes_without_a_rewrite_probe_or_catalog_call(self):
        with tempfile.TemporaryDirectory() as directory:
            instance = Experiment.__new__(Experiment)
            instance.root = Path(directory)
            instance.enumeration = {}
            instance.histories = {h: {'counts': {'q1': 80000, 'q2': 20000}} for h in HISTORIES}
            instance.args = type('Args', (), {'exact_timeout': 1})()
            instance.verify_inputs = lambda: None
            save(instance.root / 'estimated/problem.json', self.problem())

            def solve(problem, budgets, output, **kwargs):
                rows = []
                for budget in budgets:
                    for method in METHODS.values():
                        save(output / str(budget) / method / 'deployment-selection.json', {'selected': []})
                        rows.append(dict(budget_bytes=budget, method=method, selection_status='completed'))
                return rows

            with patch('selection.lsqb_plan_cost_experiment.solve_budgets', side_effect=solve), \
                    patch.object(instance, 'catalogs', side_effect=AssertionError('selection must not compile catalogs')):
                instance.select()
            import json
            saved = json.loads((instance.root / 'selection-complete.json').read_text())
            self.assertEqual(saved['method_budget_cases'], 40)
            self.assertEqual(saved['implicit_rewrite_searches'], 0)
            self.assertFalse((instance.root / 'selected-plans').exists())


if __name__ == '__main__':
    unittest.main()
