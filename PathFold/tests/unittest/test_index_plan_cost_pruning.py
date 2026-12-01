"""Pure arithmetic and fake measurement tests; no engine/database is invoked."""
from contextlib import redirect_stderr
from fractions import Fraction
from io import StringIO
import json
from pathlib import Path
import random
import tempfile
import unittest
from unittest.mock import Mock, patch

from myscripts.index_plan_cost_pruning import (
    SharedPlanCostPruner, measure_fixed_shared_plans, register_plan_pruning_policy,
)
from myscripts import measure_index_runtime as collector


def queries(count=3, weights=None, **extra):
    weights = weights or [1] * count
    return [{'id': 'q' + str(i), 'shared_query_id': 'shared',
             'executions': [{'count': weights[i]}], **extra} for i in range(count)]


def plan(pid='p'):
    return {'id': pid, 'query_id': 'shared'}


class PlanCostPruningTests(unittest.TestCase):
    def test_exact_weighted_lower_bound_reaches_threshold_without_imputing_omitted_cost(self):
        state = SharedPlanCostPruner(queries(weights=[2, 3, 5]), [plan()], {'q0': 1, 'q1': 1, 'q2': 1})
        state.observe('p', 'q0', '1/3')
        self.assertFalse(state.dominated('p'))
        state.observe('p', 'q1', '28/9')
        self.assertTrue(state.dominated('p'))
        state.skip('p', ['q2'])
        report = state.report()
        certificate = report['certificates'][0]
        self.assertEqual(certificate['baseline_weighted_seconds'], '10')
        self.assertEqual(certificate['measured_weighted_seconds_lower_bound'], '10')
        self.assertEqual(certificate['excluded_unmeasured_ids'], ['q2'])
        self.assertFalse(report['unknown_costs_imputed'])

    def test_unknown_and_semantic_failure_costs_do_not_increase_lower_bound(self):
        state = SharedPlanCostPruner(queries(), [plan()], {'q0': 2, 'q1': 2, 'q2': 2})
        state.observe('p', 'q0', reason='timeout')
        state.observe('p', 'q1', reason='wrong full result signature')
        self.assertFalse(state.dominated('p'))
        state.observe('p', 'q2', 6)
        certificate = state.report()['certificates'][0]
        self.assertEqual(certificate['measured_weighted_seconds_lower_bound'], '6')
        self.assertEqual(len(certificate['unknown_observations']), 2)
        self.assertEqual(len(certificate['measured']), 1)

    def test_missing_baseline_or_pipeline_never_enables_pruning(self):
        for support, costs in ((queries(), {'q0': 1, 'q1': 1}),
                               (queries(computation_source_query_ids=['producer']), {'q0': 1, 'q1': 1, 'q2': 1})):
            state = SharedPlanCostPruner(support, [plan()], costs)
            state.observe('p', 'q0', 1000000)
            self.assertFalse(state.dominated('p'))
            with self.assertRaisesRegex(ValueError, 'without.*proof'):
                state.skip('p', ['q1'])
            self.assertFalse(state.report()['other_plans'][0]['pruning_enabled'])

    def test_plan_identity_support_and_nonnegative_costs_are_enforced(self):
        state = SharedPlanCostPruner(queries(), [plan()], {'q0': 1, 'q1': 1, 'q2': 1})
        with self.assertRaisesRegex(ValueError, 'outside'):
            state.observe('p', 'unrelated', 10)
        with self.assertRaisesRegex(ValueError, 'nonnegative'):
            state.observe('p', 'q0', -1)
        state.observe('p', 'q0', 2)
        with self.assertRaisesRegex(ValueError, 'changed'):
            state.observe('p', 'q0', 3)

    def test_scheduling_preserves_parameter_order_skips_only_proven_plan_and_reuses_cache(self):
        support = queries(5)
        plans = [plan('bad'), plan('good')]
        entries = {p['id']: [{'query_id': q['id'], 'stem': p['id'] + '-' + q['id'],
                             'query': {'id': p['id'], 'cypher': q['id']}} for q in support] for p in plans}
        cache, newly_measured, called = {'bad-q0': {'seconds': '8'}}, [], []
        def measure(chunk):
            called.append([entry['stem'] for entry in chunk])
            result = {}
            for entry in chunk:
                stem = entry['stem']
                if stem not in cache:
                    newly_measured.append(stem)
                    cache[stem] = {'seconds': '8' if stem.startswith('bad') else '1/2'}
                result[stem] = cache[stem]
            return result
        def run():
            state = SharedPlanCostPruner(support, plans, {q['id']: 1 for q in support})
            result = measure_fixed_shared_plans(state, entries, measure,
                lambda entry, raw: raw['seconds'], batch_size=2)
            return state, result
        state, result = run()
        self.assertEqual(called, [['bad-q0', 'bad-q1'], ['good-q0', 'good-q1'], ['good-q2', 'good-q3'], ['good-q4']])
        self.assertNotIn('bad-q0', newly_measured)
        self.assertEqual(state.report()['certificates'][0]['excluded_unmeasured_ids'], ['q2', 'q3', 'q4'])
        self.assertEqual(len(result), 7)
        previous_count = len(newly_measured)
        resumed, again = run()
        self.assertEqual(len(newly_measured), previous_count)
        self.assertEqual(resumed.report(), state.report())
        self.assertEqual(again, result)

    def test_measurement_validation_errors_remain_unknown_and_do_not_stop_other_instances(self):
        support = queries()
        state = SharedPlanCostPruner(support, [plan()], {q['id']: 10 for q in support})
        entries = {'p': [{'query_id': q['id'], 'stem': q['id'], 'query': {'id': 'p'}} for q in support]}
        def validate(entry, raw):
            if entry['query_id'] != 'q2':
                raise ValueError('timeout or semantic mismatch')
            return '1/3'
        results = measure_fixed_shared_plans(state, entries,
            lambda chunk: {entry['stem']: {} for entry in chunk}, validate, batch_size=1)
        self.assertEqual(len(results), 3)
        self.assertFalse(state.dominated('p'))
        self.assertEqual(len(state.report()['other_plans'][0]['unknown_observations']), 2)

    def test_certified_pruning_cannot_remove_a_better_fixed_plan_under_full_nonnegative_costs(self):
        rng = random.Random(153)
        for _ in range(150):
            weights = [rng.randint(1, 5) for _ in range(7)]
            base = {f'q{i}': Fraction(rng.randint(1, 9), 3) for i in range(7)}
            costs = {f'q{i}': Fraction(rng.randint(0, 20), 7) for i in range(7)}
            state = SharedPlanCostPruner(queries(7, weights), [plan()], base)
            for i in range(7):
                state.observe('p', f'q{i}', costs[f'q{i}'])
                if state.dominated('p'):
                    self.assertGreaterEqual(sum(weights[j] * costs[f'q{j}'] for j in range(7)),
                                            sum(weights[j] * base[f'q{j}'] for j in range(7)))
                    break

    def test_policy_extension_is_immutable_and_not_silently_removed(self):
        with tempfile.TemporaryDirectory() as temporary:
            path = Path(temporary)
            self.assertIsNone(register_plan_pruning_policy(path, False))
            original = register_plan_pruning_policy(path, True)
            self.assertEqual(original, register_plan_pruning_policy(path, True))
            with self.assertRaisesRegex(ValueError, 'requires'):
                register_plan_pruning_policy(path, False)
            policy = path / 'plan-pruning-policy.json'
            policy.write_text(json.dumps({'policy': 'different'}))
            with self.assertRaisesRegex(ValueError, 'differs'):
                register_plan_pruning_policy(path, True)

    def test_single_shot_cli_is_accepted_without_opening_an_engine_and_invalid_limits_reject(self):
        with tempfile.TemporaryDirectory() as temporary:
            folder = Path(temporary)
            (folder / 'schema').touch()
            runner = folder / 'fake-runner'; runner.touch()
            args = ['--enumeration', '/unused', '--database', str(folder), '--runner', str(runner),
                    '--output', str(folder.parent / (folder.name + '-unused')), '--runs', '1', '--warmup', '0']
            class ReachedEngineGuard(Exception):
                pass
            with patch.object(collector, 'EngineGuard', side_effect=ReachedEngineGuard), self.assertRaises(ReachedEngineGuard):
                collector.main(args)
            # main creates only its output directory before reaching the mocked guard.
            Path(args[args.index('--output') + 1]).rmdir()
        common = ['--enumeration', '/unused', '--database', '/unused', '--output', '/unused-output']
        for flags in (['--runs', '0'], ['--warmup', '-1'], ['--prune-baseline-dominated-plans']):
            with redirect_stderr(StringIO()), self.assertRaises(SystemExit) as stopped:
                collector.main(common + flags)
            self.assertEqual(stopped.exception.code, 2)

    def test_single_shot_cli_forwards_runs_and_zero_warmup_to_actual_read_scheduler(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            database = root / 'db'; database.mkdir()
            (database / 'schema').touch()
            (database / 'graph.yaml').write_text(json.dumps({'schema': {'vertex_types': []}}))
            runner = root / 'runner'; runner.touch()
            enumeration, manifest = root / 'enum.json', root / 'manifest.json'
            enumeration.write_text('{}'); manifest.write_text('{}')
            query = {'id': 'q', 'shared_query_id': 'shared', 'cypher': 'RETURN 1',
                     'executions': [{'count': 1}], 'template_id': 'generic', 'parameter_sha256': 'b' * 64}
            enum = {'candidates': [], 'input': {'queries': [query]}, 'execution_expansion': {'arrivals': 1}}
            semantic_probe = {'complete': True, 'queries': [{'ok': True,
                'rows': [[1325376000123, 1325376000000, 1334016000000]], 'types': [10, 11, 10]}]}
            class ReachedReadScheduler(Exception):
                pass
            with patch.object(collector, 'EngineGuard', return_value=Mock(digest='a' * 64)), \
                 patch.object(collector, 'snapshot', return_value=[]), \
                 patch.object(collector, 'validate_candidate_parameter_independence'), \
                 patch.object(collector, 'native_realizations', return_value=(enum, {}, {}, {})), \
                 patch.object(collector, 'expand_execution_workload', return_value=(enum, {})), \
                 patch.object(collector, 'run_batch', return_value=semantic_probe) as probe, \
                 patch.object(collector, 'collect_read_jobs', side_effect=ReachedReadScheduler) as reads:
                with self.assertRaises(ReachedReadScheduler):
                    collector.main(['--enumeration', str(enumeration), '--manifest', str(manifest),
                        '--database', str(database), '--runner', str(runner), '--backend', 'native',
                        '--output', str(root / 'output'), '--runs', '1', '--warmup', '0',
                        '--query-batch-size', '8', '--prune-baseline-dominated-plans'])
            self.assertEqual(reads.call_args.kwargs['runs'], 1)
            self.assertEqual(reads.call_args.kwargs['warmup'], 0)
            self.assertEqual(probe.call_args.kwargs['runs'], 1)
            self.assertEqual(probe.call_args.kwargs['warmup'], 0)
            session = json.loads((root / 'output/collection-session.json').read_text())
            self.assertEqual(session['warmup'], 0)
            self.assertNotIn('prune_baseline_dominated_plans', session)
            self.assertTrue((root / 'output/plan-pruning-policy.json').is_file())


if __name__ == '__main__':
    unittest.main()
