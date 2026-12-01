"""Pure CLI models prevent a measured shortlist masquerading as the full pool."""
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest


ROOT = Path(__file__).resolve().parents[2]
CLI = ROOT / 'myscripts/select_index_candidates.py'


class CandidateUniverseCliTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.output = self.root / 'output'
        self.problem = {'mode': 'plans', 'budget_bytes': 1,
            'candidates': [{'id': 'measured', 'size_bytes': 1}],
            'queries': [{'id': 'q', 'frequency': 1, 'baseline_cost': 100,
                         'plans': [{'id': 'measured-plan', 'requires': ['measured'], 'cost': 99}]}]}

    def run_cli(self, universe=None, *extra, raw=None):
        problem_path = self.root / 'problem.json'
        problem_path.write_text(json.dumps(self.problem))
        args = ['--problem', str(problem_path)] if raw is None else raw
        if universe is not None:
            universe_path = self.root / 'universe.json'
            universe_path.write_text(json.dumps(universe))
            args += ['--candidate-universe', str(universe_path)]
        return subprocess.run([sys.executable, str(CLI), *args, '--output', str(self.output), *extra],
                              cwd=ROOT, capture_output=True, text=True, timeout=20)

    def read(self, name):
        return json.loads((self.output / name).read_text())

    def test_winner_outside_measured_shortlist_blocks_then_wins_when_full_model_is_supplied(self):
        self.assertEqual(self.run_cli().returncode, 0)
        self.assertEqual(self.read('selection.json')['objective'], '1')
        result = self.run_cli(['measured', 'outside-winner'])
        self.assertEqual(result.returncode, 2, result.stderr)
        coverage = self.read('candidate-coverage.json')
        self.assertEqual(coverage['missing_model_candidate_ids'], ['outside-winner'])
        selection = self.read('selection.json')
        self.assertIsNone(selection['selected'])
        for field in ('objective', 'optimal', 'upper_bound'):
            self.assertNotIn(field, selection)
        self.problem['candidates'].append({'id': 'outside-winner', 'size_bytes': 1})
        self.problem['queries'][0]['plans'].append({'id': 'outside-plan', 'requires': ['outside-winner'], 'cost': 1})
        result = self.run_cli(['measured', 'outside-winner'])
        self.assertEqual(result.returncode, 0, result.stderr)
        selection = self.read('selection.json')
        self.assertEqual(selection['selected'], ['outside-winner'])
        self.assertEqual(selection['objective'], '99')
        self.assertTrue(selection['candidate_coverage']['all_declared_candidates_have_costed_roles'])
        self.assertFalse(selection['full_candidate_plan_optimization_established'])
        self.assertIsNone(selection['full_candidate_plan_upper_bound'])

    def test_id_and_storage_without_a_complete_plan_do_not_count_as_assessed(self):
        self.problem['candidates'].append({'id': 'unassessed', 'size_bytes': 1})
        result = self.run_cli(['measured', 'unassessed'])
        self.assertEqual(result.returncode, 2, result.stderr)
        coverage = self.read('candidate-coverage.json')
        self.assertTrue(coverage['declared_candidate_ids_covered'])
        self.assertFalse(coverage['all_declared_candidates_have_costed_roles'])
        self.assertEqual(coverage['unresolved_no_costed_plan_candidate_ids'], ['unassessed'])
        self.assertIsNone(self.read('selection.json')['selected'])

    def test_transitive_build_prerequisites_are_legitimate_without_direct_read_plans(self):
        self.problem['budget_bytes'] = 3
        self.problem['candidates'][0]['requires'] = ['middle']
        self.problem['candidates'] += [{'id': 'middle', 'size_bytes': 1, 'requires': ['base']},
                                      {'id': 'base', 'size_bytes': 1}]
        self.problem['queries'][0]['plans'][0].update(
            explicit_views=['measured'], requires=['measured', 'middle', 'base'])
        result = self.run_cli({'candidates': [{'id': cid} for cid in ('measured', 'middle', 'base')]})
        self.assertEqual(result.returncode, 0, result.stderr)
        coverage = self.read('candidate-coverage.json')
        self.assertEqual(coverage['legitimate_build_prerequisite_ids'], ['base', 'middle'])
        self.assertEqual(coverage['unresolved_no_costed_plan_candidate_ids'], [])
        self.assertEqual(set(self.read('selection.json')['selected']), {'measured', 'middle', 'base'})

    def test_unused_dependency_chain_is_unresolved_until_a_costed_plan_reaches_it(self):
        self.problem['candidates'] += [{'id': 'idle', 'size_bytes': 1, 'requires': ['base']},
                                      {'id': 'base', 'size_bytes': 1}]
        result = self.run_cli(['measured', 'idle', 'base'])
        self.assertEqual(result.returncode, 2, result.stderr)
        coverage = self.read('candidate-coverage.json')
        self.assertEqual(coverage['legitimate_build_prerequisite_ids'], [])
        self.assertEqual(coverage['unresolved_no_costed_plan_candidate_ids'], ['base', 'idle'])

    def test_native_suffix_requires_explicit_mapping_and_never_matches_rows_backend(self):
        self.problem['candidates'][0]['id'] = 'logical-native'
        self.problem['queries'][0]['plans'][0]['requires'] = ['logical-native']
        self.assertEqual(self.run_cli(['logical']).returncode, 2)
        self.assertEqual(self.read('candidate-coverage.json')['missing_model_candidate_ids'], ['logical'])
        result = self.run_cli(['logical'], '--candidate-universe-mapping', 'native-suffix')
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.read('candidate-coverage.json')['declared_to_model_ids'], {'logical': 'logical-native'})
        self.problem['candidates'][0]['id'] = 'logical-rows'
        self.problem['queries'][0]['plans'][0]['requires'] = ['logical-rows']
        result = self.run_cli(['logical'], '--candidate-universe-mapping', 'native-suffix')
        self.assertEqual(result.returncode, 2, result.stderr)
        coverage = self.read('candidate-coverage.json')
        self.assertEqual(coverage['missing_model_candidate_ids'], ['logical-native'])
        self.assertEqual(coverage['extra_model_candidate_ids'], ['logical-rows'])

    def test_unknown_cost_plan_is_not_silently_dropped_even_when_candidate_has_another_plan(self):
        self.problem['queries'][0]['plans'].append({'id': 'unknown', 'requires': ['measured'], 'cost': None})
        result = self.run_cli(['measured'])
        self.assertEqual(result.returncode, 2, result.stderr)
        coverage = self.read('candidate-coverage.json')
        self.assertEqual(coverage['status'], 'candidate_universe_unpriced_plans')
        self.assertEqual(coverage['unpriced_or_incomplete_plans'][0]['reasons'], ['unknown_complete_plan_cost'])
        self.assertIsNone(self.read('selection.json')['selected'])

    def test_unknown_storage_blocks_with_reviewable_coverage(self):
        self.problem['candidates'][0]['size_bytes'] = None
        self.assertEqual(self.run_cli(['measured']).returncode, 2)
        self.assertEqual(self.read('candidate-coverage.json')['unknown_storage_candidate_ids'], ['measured'])

    def test_unknown_required_candidate_still_produces_missing_candidate_artifact(self):
        self.problem['queries'][0]['plans'][0]['requires'].append('missing')
        result = self.run_cli(['measured', 'missing'])
        self.assertEqual(result.returncode, 2, result.stderr)
        coverage = self.read('candidate-coverage.json')
        self.assertEqual(coverage['missing_model_candidate_ids'], ['missing'])
        self.assertTrue(coverage['unpriced_or_incomplete_plans'])

    def test_full_candidate_membership_does_not_promote_truncated_plan_search_to_fullpool_opt(self):
        self.problem['plan_generation'] = {'complete': False, 'truncated': True}
        result = self.run_cli(['measured'])
        self.assertEqual(result.returncode, 0, result.stderr)
        selection = self.read('selection.json')
        self.assertTrue(selection['optimal_for_supplied_plans'])
        self.assertFalse(selection['full_candidate_plan_optimization_established'])
        self.assertEqual(selection['global_rewrite_optimality'], 'not_established')
        self.assertTrue(selection['candidate_coverage']['upstream_plan_generation']['truncated'])
        self.assertIn('no OPT or upper bound over all plans of the whole pool is claimed', (self.output / 'report.md').read_text())

    def test_needs_cost_data_still_emits_universe_coverage_before_any_optimization(self):
        enumeration = {'input': {'queries': [{'id': 'q', 'executions': [{'count': 1}]}]},
            'candidates': [{'id': 'measured', 'definition_key': 'M'}],
            'uses': [{'source': 'q/0/0', 'definitions': ['M']}]}
        quantity = lambda value, unit: {'value': value, 'unit': unit, 'evidence': 'estimated',
                                        'context_id': 'fixture', 'provenance': 'Explicit synthetic input'}
        profile = {'mode': 'plans', 'objective_policy': 'query_only', 'cost_unit': 'operations',
            'context': {'id': 'fixture', 'dataset': 'fixture', 'parameter_distribution': 'fixed',
                        'resources': 'offline', 'cost_model': 'explicit synthetic estimates'},
            'history_window_seconds': 1, 'budget_bytes': 1, 'assumptions': {'storage_additive': True},
            'conflicts': [], 'conflict_policy': 'none',
            'query_costs': {'q': {'baseline': quantity(None, 'operations'), 'alternatives': []}},
            'candidate_costs': {'measured': {'storage': quantity(1, 'bytes')}}}
        enum_path, profile_path = self.root / 'enum.json', self.root / 'profile.json'
        enum_path.write_text(json.dumps(enumeration)); profile_path.write_text(json.dumps(profile))
        result = self.run_cli(['measured', 'unpriced'], raw=['--enumeration', str(enum_path), '--cost-profile', str(profile_path)])
        self.assertEqual(result.returncode, 2, result.stderr)
        self.assertEqual(self.read('selection.json')['status'], 'needs_cost_data')
        coverage = self.read('candidate-coverage.json')
        self.assertEqual(coverage['upstream_evaluation_status'], 'needs_cost_data')
        self.assertEqual(coverage['status'], 'mathematical_problem_unavailable')
        self.assertEqual(coverage['missing_model_candidate_ids'], ['measured', 'unpriced'])

    def test_explicit_independent_gains_are_a_different_declared_model_not_missing_plan_costs(self):
        self.problem = {'mode': 'independent', 'budget_bytes': 1,
                        'candidates': [{'id': 'measured', 'size_bytes': 1, 'gain': 2}]}
        result = self.run_cli(['measured'])
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.read('candidate-coverage.json')['candidate_roles'][0]['roles'], ['explicit_independent_gain'])


if __name__ == '__main__':
    unittest.main()
