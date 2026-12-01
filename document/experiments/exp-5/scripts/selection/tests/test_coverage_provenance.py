import copy
import json
from pathlib import Path
import tempfile
import unittest

from selection.coverage import summarize_coverage, require_model_identity, fingerprint
from selection.estimate import priced_problem
from selection.optimizer import optimize, evaluate
from selection.select import solve_budgets


def fixture():
    enumeration = {'input': {'queries': [{'id': 'q', 'cypher': 'RETURN 1',
                                         'executions': [{'count': 1}]}]},
        'candidates': [{'id': 'base'}, {'id': 'view', 'requires': ['base']}],
        'query_search': [{'query': 'q', 'truncated': False, 'steps': 17}]}
    prepared = {'jobs': [{'id': 'j', 'cypher': 'RETURN 1'}],
        'pending_plans': [{'id': 'p', 'query_id': 'q', 'requires': ['view'],
            'explicit_views': ['view'], 'read_use_count': 1,
            'evidence': {'components': [{'owner': 'q', 'job_id': 'j'}]}}],
        'queries': {'q': {'generation_complete': True, 'complete': False,
                         'truncated': False, 'pending_count': 1}},
        'limits': {'max_plans': 10}, 'missing_baselines': {}}
    return enumeration, prepared, {'base': {'value': 2}, 'view': {'value': 3}}, {
        'baseline:q': {'work': 10}, 'j': {'work': 1}}


class CoverageProvenanceTests(unittest.TestCase):
    def test_upstream_candidate_truncation_survives_complete_local_plan_pass(self):
        enumeration, prepared, storage, costs = fixture()
        enumeration['query_search'][0].update(truncated=True, truncation_reasons=['max_steps'])
        problem = priced_problem(enumeration, prepared, storage, costs)
        self.assertTrue(problem['plan_generation']['complete'])
        self.assertTrue(problem['cost_coverage']['complete'])
        self.assertFalse(problem['candidate_generation']['complete'])
        self.assertEqual(problem['candidate_generation']['upstream']['query_search'], enumeration['query_search'])
        self.assertEqual(problem['candidate_generation']['reasons'][0]['reason'], 'max_steps')
        self.assertEqual(optimize(problem)['plan_universe']['completeness'], 'truncated')

    def test_unknown_candidate_metadata_is_not_promoted_to_complete(self):
        enumeration, prepared, storage, costs = fixture()
        del enumeration['query_search']
        problem = priced_problem(enumeration, prepared, storage, costs)
        self.assertIsNone(problem['candidate_generation']['complete'])
        self.assertIsNone(problem['coverage_summary']['complete'])
        result = optimize(problem)
        self.assertEqual(result['plan_universe']['completeness'], 'not_declared')
        self.assertFalse(result['plan_universe']['global_rewrite_coverage_proven'])

    def test_absent_plan_metadata_remains_unknown(self):
        enumeration, prepared, storage, costs = fixture()
        del prepared['queries']
        problem = priced_problem(enumeration, prepared, storage, costs)
        self.assertIsNone(problem['plan_generation']['complete'])
        self.assertIsNone(problem['coverage_summary']['complete'])

    def test_stale_complete_summary_cannot_erase_truncation_or_partial_generation(self):
        for generation, expected in (({'complete': False, 'truncated': True}, 'truncated'),
                                     ({'complete': False, 'truncated': False}, 'partial')):
            with self.subTest(expected=expected):
                problem = priced_problem(*fixture())
                problem['plan_generation'] = generation
                problem['coverage_summary'] = {'complete': True, 'truncated': False,
                    'completeness': 'declared_complete_within_supported_scopes'}
                result = optimize(problem)
                self.assertEqual(result['plan_universe']['completeness'], expected)
                self.assertFalse(result['plan_universe']['complete'])

    def test_stale_complete_summary_cannot_upgrade_unknown_candidate_generation(self):
        problem = priced_problem(*fixture())
        problem['candidate_generation'] = {'complete': None, 'truncated': None}
        result = optimize(problem)
        self.assertEqual(result['plan_universe']['completeness'], 'not_declared')
        self.assertIsNone(result['plan_universe']['complete'])

    def test_stale_complete_summary_cannot_upgrade_unknown_plan_generation(self):
        problem = priced_problem(*fixture())
        problem['plan_generation'] = {'complete': None, 'truncated': None}
        result = optimize(problem)
        self.assertEqual(result['plan_universe']['completeness'], 'not_declared')
        self.assertIsNone(result['plan_universe']['complete'])

    def test_prior_plan_universe_truncation_survives_more_local_complete_claims(self):
        problem = priced_problem(*fixture())
        problem['plan_universe'] = {'completeness': 'truncated', 'truncated': True}
        self.assertEqual(optimize(problem)['plan_universe']['completeness'], 'truncated')

    def test_contradictory_saved_candidate_flags_are_normalized_conservatively(self):
        enumeration, prepared, _, _ = fixture()
        prepared['candidate_generation'] = {'complete': True, 'truncated': True}
        layers = summarize_coverage(enumeration, prepared, cost_coverage={'complete': True})
        self.assertFalse(layers['candidate_generation']['complete'])
        self.assertTrue(layers['candidate_generation']['declared_complete'])
        self.assertFalse(layers['coverage_summary']['complete'])
        self.assertTrue(prepared['candidate_generation']['complete'])

    def test_raw_upstream_truncation_is_authoritative_even_with_stale_layer_flags(self):
        enumeration, prepared, storage, costs = fixture()
        prepared['candidate_generation'] = {'complete': True, 'truncated': False,
            'upstream': {'query_search': [{'query': 'q', 'truncated': True}]}}
        problem = priced_problem(enumeration, prepared, storage, costs)
        self.assertFalse(problem['candidate_generation']['complete'])
        self.assertEqual(optimize(problem)['plan_universe']['completeness'], 'truncated')

    def test_candidate_family_complete_option_is_not_a_coverage_declaration(self):
        enumeration, prepared, storage, costs = fixture()
        enumeration['input']['limits'] = {'complete': False}
        problem = priced_problem(enumeration, prepared, storage, costs)
        self.assertTrue(problem['coverage_summary']['complete'])
        self.assertEqual(optimize(problem)['plan_universe']['completeness'],
                         'declared_complete_within_supported_scopes')

    def test_untruncated_search_does_not_hide_unsupported_or_binding_failure(self):
        enumeration, prepared, storage, costs = fixture()
        enumeration['coverage'] = [{'query': 'q', 'source': 'q/0/0', 'status': 'bind_error',
                                     'reasons': ['unsupported expression']}]
        problem = priced_problem(enumeration, prepared, storage, costs)
        self.assertFalse(problem['candidate_generation']['complete'])
        self.assertEqual(problem['coverage_summary']['completeness'], 'partial')

    def test_current_costs_require_exact_model_and_statistics_identity(self):
        statistics = {'selection_statistics': {'version': 1}}
        profile = {'cost_model_version': 'typed-v2', 'statistics_fingerprint': fingerprint(statistics)}
        require_model_identity(profile, statistics, 'typed-v2')
        with self.assertRaisesRegex(ValueError, 'Cost-model version differs'):
            require_model_identity(profile, statistics, 'typed-v1')
        with self.assertRaisesRegex(ValueError, 'Statistics fingerprint differs'):
            require_model_identity(profile, {**statistics, 'rows': 1}, 'typed-v2')

    def test_dependency_storage_charged_once_and_deployment_is_closed(self):
        problem = priced_problem(*fixture())
        self.assertEqual(problem['candidates'][1]['requires'], ['base'])
        problem['budget_bytes'] = 4
        self.assertEqual(optimize(problem)['selected'], [])
        problem['budget_bytes'] = 5
        chosen = optimize(problem)
        self.assertEqual(chosen['selected'], ['base', 'view'])
        self.assertEqual(chosen['size_bytes'], '5')

    def test_missing_or_invalid_costs_never_become_zero(self):
        for bad in ('absent', None, True, 'NaN', '-1', '1/0'):
            with self.subTest(value=bad):
                enumeration, prepared, storage, costs = fixture()
                if bad == 'absent':
                    del costs['j']
                else:
                    costs['j']['work'] = bad
                with self.assertRaisesRegex(ValueError, 'cost'):
                    priced_problem(enumeration, prepared, storage, costs)

    def test_no_candidate_universe_is_a_valid_baseline_problem(self):
        enumeration, prepared, _, costs = fixture()
        enumeration['candidates'] = []
        prepared['jobs'] = prepared['pending_plans'] = []
        costs.pop('j')
        problem = priced_problem(enumeration, prepared, {}, costs)
        result = optimize(problem)
        self.assertEqual(result['selected'], [])
        self.assertEqual(result['objective'], '0')
        self.assertEqual(result['query_plans'][0]['cost'], '10')
        self.assertTrue(result['optimal_for_supplied_plans'])

    def test_direct_apis_reject_explicit_incomplete_pricing(self):
        problem = priced_problem(*fixture())
        for incomplete in (False, None):
            problem['cost_coverage']['complete'] = incomplete
            for solve in (optimize, lambda p: evaluate(p, [])):
                with self.assertRaisesRegex(ValueError, 'Incomplete cost coverage'):
                    solve(problem)

    def test_direct_apis_and_frozen_budget_output_preserve_identity(self):
        problem = priced_problem(*fixture())
        problem.update(cost_model_version='test-model-v2', statistics_schema_version=1,
                       statistics_fingerprint='stats-v1', model_context={'dataset': 'tiny'})
        for result in (optimize(problem), evaluate(problem, [])):
            for key in ('cost_model_version', 'statistics_schema_version', 'statistics_fingerprint',
                        'plan_fingerprint', 'model_context', 'cost_coverage'):
                self.assertEqual(result[key], problem[key])
            result['model_context']['dataset'] = 'mutated-result'
            self.assertEqual(problem['model_context']['dataset'], 'tiny')
        with tempfile.TemporaryDirectory() as directory:
            solve_budgets(problem, [5], directory, methods=('greedy',),
                          enumeration=fixture()[0], universe_mapping='exact')
            frozen = json.loads((Path(directory) / '5/plan-approx/deployment-selection.json').read_text())
            self.assertEqual(frozen['statistics_fingerprint'], 'stats-v1')
            self.assertEqual(frozen['plan_universe']['scope'], 'supplied_costed_complete_query_plans')

    def test_exact_api_keeps_the_same_finite_scope_and_identity(self):
        try:
            import ortools
        except ImportError:
            self.skipTest('Install OR-Tools for the exact API check')
        from selection.exact import solve_exact
        problem = priced_problem(*fixture())
        problem.update(cost_model_version='test-model-v2', statistics_fingerprint='stats-v1')
        result = solve_exact(problem, time_limit=10, storage_tiebreak_time_limit=1)
        self.assertEqual(result['statistics_fingerprint'], 'stats-v1')
        self.assertEqual(result['cost_model_version'], 'test-model-v2')
        self.assertEqual(result['plan_generation'], problem['plan_generation'])
        self.assertEqual(result['global_rewrite_optimality'], 'not_established')
        self.assertTrue(result['optimal_for_supplied_plans'])

    def test_supplied_scopes_do_not_assert_exhaustive_rewrites(self):
        problem = priced_problem(*fixture())
        result = optimize(problem)
        self.assertEqual(result['plan_universe']['completeness'], 'declared_complete_within_supported_scopes')
        self.assertFalse(result['plan_universe']['global_rewrite_coverage_proven'])
        self.assertEqual(result['global_rewrite_optimality'], 'not_established')


if __name__ == '__main__':
    unittest.main()
