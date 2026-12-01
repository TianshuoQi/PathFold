"""Four-selector archive replay keeps unproved OPT and absent history missing."""
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from selection.history import replay_total
from selection.replay import report
from selection.select import read, save


class RankedReplayCompatibilityTests(unittest.TestCase):
    def test_new_methods_need_no_prior_same_method_deployment_and_exact_timeout_is_not_replayed(self):
        with tempfile.TemporaryDirectory() as directory:
            source, output = Path(directory) / 'source', Path(directory) / 'output'
            problem = dict(mode='plans', budget_bytes=0, candidates=[], queries=[
                dict(id='shared', frequency=1, baseline_cost=10, plans=[])])
            save(output / 'design.json', dict(source_inputs={}))
            save(output / 'history.json', dict(history=[dict(query_id='q', count=100)]))
            save(output / 'estimated/problem.json', problem)
            save(output / 'manual/estimated/problem.json', problem)
            save(source / 'training-full/execution-enumeration.json', dict(candidates=[], input=dict(queries=[
                dict(id='instance', shared_query_id='shared', template_id='q', cypher='RETURN 1')])) )
            save(source / 'training-full/prepared.json', dict(jobs=[], pending_plans=[]))
            save(source / 'manual/manual-report.json', dict(explicit=dict(selected_count=0, storage_bytes=0,
                queries={'instance': dict(status='measured', baseline=dict(seconds='2', signature=[]),
                                          policy=dict(seconds='2'))})))
            save(source / 'deployment-manifest.json', [])
            save(source / 'summary.json', {})
            (source / 'per-query.csv').write_text('budget_bytes,method,query,policy_seconds\n0,plan-approx,q,2\n')
            decision = dict(feasible=True, selected=[], size_bytes='0', query_plans=[
                dict(query='shared', plan=None, frequency='1', baseline_cost='10', cost='10')])
            save(source / 'selection/0/plan-approx/deployment-selection.json', decision)
            completed = ['plan-approx', 'frequency-first', 'single-gain-density']
            selections = [dict(budget_bytes=0, method=method, selection_status='completed',
                selected_count=0, storage_bytes='0', complete_plan_cost='10', complete_plan_gain='0',
                gain_ratio_to_complete_plan_optimum='1') for method in completed]
            selections.append(dict(budget_bytes=0, method='plan-exact',
                selection_status='optimum_not_established', solver_status='FEASIBLE',
                optimum_proven=False, complete_plan_gain=None, complete_plan_cost=None,
                gain_ratio_to_complete_plan_optimum=None))
            save(output / 'selection/selection-summary.json', selections)
            for method in completed:
                save(output / 'selection/0' / method / 'deployment-selection.json', decision)
            manual_rows = [dict(budget_bytes=0, method=method, candidate_pool='manual',
                selected_count=0, storage_bytes='0',
                complete_plan_cost='10', gain_ratio_to_complete_plan_optimum='1',
                **replay_total([dict(query='q', seconds='2')], {'q': 100}))
                for method in ['manual-approx', 'manual-exact']]
            with patch('selection.manual_replay.replay_manual', return_value=(manual_rows, [], [], [])):
                report(source, output)
            rows = read(output / 'summary.json')['results']
            automatic = {row['method']: row for row in rows if row['candidate_pool'] == 'automatic'}
            for method in completed:
                self.assertEqual(automatic[method]['weighted_seconds'], '200')
                self.assertIsNone(automatic[method]['gain_ratio_to_complete_plan_optimum'])
            exact = automatic['plan-exact']
            self.assertEqual(exact['status'], 'selection_not_completed')
            self.assertIsNone(exact['weighted_seconds'])
            self.assertIsNone(exact['complete_plan_gain'])
            self.assertIsNone(exact['complete_plan_cost'])
            self.assertFalse((output / 'selection/0/plan-exact/frozen-replay-policy.json').exists())
            changes = {row['method']: row for row in read(output / 'selection-changes.json')}
            self.assertEqual(changes['frequency-first']['comparison_status'], 'prior_selection_missing')
            self.assertIsNone(changes['single-gain-density']['old_selected_count'])
            old = {row['method']: row for row in read(output / 'old-config-reweighted.json')}
            self.assertEqual(old['frequency-first']['status'], 'prior_timings_missing')
            self.assertIsNone(old['frequency-first']['weighted_seconds'])
            text = (output / 'README.md').read_text()
            self.assertIn('frequency-first', text)
            self.assertIn('single-gain density', text)
            self.assertIn('OPT not proven', text)


if __name__ == '__main__':
    unittest.main()
