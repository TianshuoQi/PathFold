import copy
from fractions import Fraction as F
import importlib.util
import unittest

from selection.manual import audit_manual_coverage, make_problem, manual_definition, path_signature
from selection.manual_replay import available_timing
from selection.optimizer import optimize, evaluate
from selection.exact import solve_exact


def fixture():
    prefix = 'MATCH (c:Compound)-[:BINDS]-(g1:Gene)-[:INTERACTS]-(g2:Gene)'
    commands = ['ALTER TABLE Gene ADD IF NOT EXISTS prefix_count INT64 DEFAULT 0',
                'FILL Gene(prefix_count) FROM (\n' + prefix + '\nRETURN g2.id, count(*) AS prefix_count\n)']
    base = 'MATCH (c:Compound)-[:BINDS]-(g1:Gene)\nMATCH (g1)-[:INTERACTS]-(g2:Gene)\nMATCH (g2)-[:ASSOCIATES]-(d:Disease)\nRETURN count(*) AS count\n'
    explicit = 'MATCH (g2:Gene)-[:ASSOCIATES]-(d:Disease)\nRETURN CASE WHEN SUM(g2.prefix_count) IS NULL THEN 0 ELSE SUM(g2.prefix_count) END AS count'
    queries = [{'id': 'old', 'name': 'old', 'baseline': base, 'explicit': explicit, 'requires': ['manual-a']},
               {'id': 'new', 'name': 'new', 'baseline': base.replace('ASSOCIATES', 'DOWNREGULATES'),
                'explicit': base.replace('ASSOCIATES', 'DOWNREGULATES'), 'requires': []}]
    inputs = {'builds': {'manual-a': {'commands': commands}}, 'queries': queries}
    enumeration = {'candidates': [{'id': 'auto-a', 'kind': 1, 'keys': ['g2'], 'columns': [{'distinct': False}],
        'source_query': prefix + '\nRETURN g2 AS key_0, COUNT(*) AS value_0'}],
        'input': {'queries': [{'id': q['id'], 'shared_query_id': q['id'], 'cypher': q['baseline']} for q in queries]}}
    prepared = {'pending_plans': [{'id': q['id'] + '-plan', 'query_id': q['id'], 'requires': ['auto-a']} for q in queries]}
    return inputs, enumeration, prepared


class ManualPoolTests(unittest.TestCase):
    def test_all_query_reuse_includes_read_missing_from_manual_files(self):
        original, enumeration, prepared = fixture()
        expanded, definitions, audit = audit_manual_coverage(original, enumeration, prepared)
        self.assertEqual(original['queries'][1]['requires'], [])
        self.assertEqual(expanded['queries'][1]['requires'], ['manual-a'])
        self.assertIn('SUM(g2.prefix_count)', expanded['queries'][1]['explicit'])
        self.assertEqual(audit['manual_candidates'], 1)
        self.assertEqual(audit['manual_rewrites'], 2)
        self.assertEqual(audit['additional_cross_query_reuse'][0]['query'], 'new')

    def test_mapping_is_keyed_and_rejects_other_semantics(self):
        original, enumeration, _ = fixture()
        definition = manual_definition(original['builds']['manual-a'])
        self.assertNotEqual(path_signature(enumeration['candidates'][0]['source_query'], 'c'), definition['signature'])
        self.assertIsNone(path_signature(enumeration['candidates'][0]['source_query'].replace('-[:BINDS]-', '-[:BINDS]->'), 'g2'))
        bad = copy.deepcopy(original['builds']['manual-a'])
        bad['commands'][1] = bad['commands'][1].replace('count(*)', 'count(DISTINCT c)')
        with self.assertRaises(ValueError):
            manual_definition(bad)

    def test_new_unhandled_plan_is_not_silently_dropped(self):
        inputs, enumeration, prepared = fixture()
        prepared['pending_plans'].append(copy.deepcopy(prepared['pending_plans'][0]))
        with self.assertRaisesRegex(ValueError, 'Extend manual read adapter'):
            audit_manual_coverage(inputs, enumeration, prepared)

    def test_same_objective_and_real_manual_sizes_with_all_query_gains(self):
        inputs, enumeration, prepared = fixture()
        inputs, _, _ = audit_manual_coverage(inputs, enumeration, prepared)
        auto = {'mode': 'plans', 'cost_unit': 'estimated_row_work', 'budget_bytes': 10,
            'execution_policy': {'runtime_measurements_used_for_selection': False},
            'queries': [{'id': 'old', 'frequency': '1/4', 'baseline_cost': 100},
                        {'id': 'new', 'frequency': '3/4', 'baseline_cost': 100}]}
        estimates = {k + ':' + q: {'work': 100 if k == 'baseline' else 20} for q in ('old', 'new') for k in ('baseline', 'manual')}
        problem = make_problem(auto, enumeration, inputs, {'manual-a': {'value': 7}}, estimates)
        self.assertEqual(problem['candidates'][0]['size_bytes'], 7)
        self.assertEqual(F(evaluate(problem, ['manual-a'])['objective']), 80)
        problem['budget_bytes'] = 6
        self.assertEqual(optimize(problem)['selected'], [])
        estimates['baseline:new']['work'] = 101
        with self.assertRaisesRegex(ValueError, 'baseline estimates differ'):
            make_problem(auto, enumeration, inputs, {'manual-a': {'value': 7}}, estimates)

    def test_replay_never_uses_unselected_view_or_a_different_plan(self):
        inputs, _, _ = fixture()
        query = inputs['queries'][0]
        signature = [1, 'values', 'types']
        original = {'input': query, 'measurement': {'status': 'measured', 'policy': {'seconds': '1/1000', 'signature': signature}},
                    'selected': ['manual-a'], 'source': 'old.json'}
        with self.assertRaisesRegex(ValueError, 'unselected'):
            available_timing(query, original, {'signature': signature}, None, [])
        fallback = {**query, 'explicit': query['baseline'], 'requires': []}
        self.assertIsNone(available_timing(fallback, original, {'signature': signature}, None, []))
        self.assertEqual(available_timing(query, original, {'signature': signature}, None, ['manual-a'])['reuse'], 'same_index_set')

    @unittest.skipUnless(importlib.util.find_spec('ortools'), 'Optional exact solver dependency')
    def test_budgeted_manual_pool_uses_the_same_solver_and_can_choose_a_subset(self):
        problem = {'mode': 'plans', 'candidate_pool': 'manual', 'budget_bytes': 5,
            'candidates': [{'id': 'shared', 'size_bytes': 5}, {'id': 'other', 'size_bytes': 4}],
            'queries': [{'id': str(i), 'baseline_cost': 10, 'frequency': 1,
                        'plans': [{'id': 'read', 'requires': ['shared' if i < 2 else 'other'], 'cost': 1}]}
                        for i in range(3)]}
        for solver in (optimize, solve_exact):
            selected = solver(problem)
            self.assertEqual(selected['selected'], ['shared'])
            self.assertEqual(F(selected['objective']), 18)
            self.assertIsNone(next(q for q in selected['query_plans'] if q['query'] == '2')['plan'])


if __name__ == '__main__':
    unittest.main()
