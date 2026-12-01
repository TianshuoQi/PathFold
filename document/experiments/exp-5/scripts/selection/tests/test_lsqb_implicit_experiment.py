import copy
import unittest
from unittest.mock import patch

from selection.lsqb_implicit_experiment import (
    reconcile, reweight, semantic_evidence, weighted_seconds)
from selection.verify_bound_count_semantics import Unproved


class LsqbImplicitExperimentTest(unittest.TestCase):
    def problem(self):
        return {'queries': [{'id': 'q1', 'frequency': '1/2', 'baseline_cost': 100,
                            'plans': [{'id': 'p', 'requires': ['i'], 'cost': 10}]},
                           {'id': 'q2', 'frequency': '1/2', 'baseline_cost': 20, 'plans': []}],
                'cost_coverage': {}, 'model_provenance': {}}

    def test_histories_change_weights_without_changing_alternatives(self):
        original = self.problem()
        result = reweight(original, {'q1': 80000, 'q2': 20000})
        self.assertEqual(result['queries'][0]['frequency'], '4/5')
        self.assertEqual(result['queries'][0]['plans'], original['queries'][0]['plans'])
        self.assertEqual(original['queries'][0]['frequency'], '1/2')
        for counts in ({'q1': 100000}, {'q1': -1, 'q2': 100001}):
            with self.assertRaises(ValueError):
                reweight(original, counts)

    def test_shared_measurement_is_reweighted_per_history(self):
        observed = {'queries': {'q1': {'median_ms': 10}, 'q2': {'median_ms': 100}}}
        self.assertEqual(weighted_seconds(observed, {'q1': 80000, 'q2': 20000}), 2800)
        self.assertEqual(weighted_seconds(observed, {'q1': 20000, 'q2': 80000}), 8200)
        with self.assertRaises(ValueError):
            weighted_seconds(observed, {'q1': 100000})

    def test_superset_regression_blocks_and_new_witness_keeps_actual_proof_scope(self):
        observation = {'cost': 11, 'baseline_cost': 100, 'evidence': 'example',
            'used_candidates': ['i'], 'rewrite_steps': 1,
            'semantic_status': 'not_proved_by_finite_count_checker'}
        _, audit = reconcile(self.problem(), {(('i', 'j'), 'q1'): observation})
        self.assertEqual(audit['status'], 'failed')
        observation.update(cost=5, proved_requires=['i'])
        revised, audit = reconcile(self.problem(), {(('i', 'j'), 'q1'): observation})
        self.assertEqual(audit['status'], 'extended')
        added = revised['queries'][0]['plans'][-1]
        self.assertEqual(added['requires'], ['i'])
        self.assertEqual(added['semantic_check'], 'not_proved_by_finite_count_checker')

    def test_unproved_query_is_never_reported_as_proved(self):
        row = {'planned': True, 'output_contract_preserved': True, 'candidate_ids': ['i'],
            'bound_rewrite_trace': {'version': 1, 'before': {'original': True},
                'after': {'rewritten': True}, 'steps': []},
            'baseline_bound_rewrite_trace': {'version': 1, 'before': {'original': True}}}
        with patch('selection.lsqb_implicit_experiment.verify_query', side_effect=Unproved('OPTIONAL outside scope')):
            proof = semantic_evidence(row, object())
        self.assertEqual(proof['status'], 'not_proved_by_finite_count_checker')
        changed = copy.deepcopy(row)
        changed['bound_rewrite_trace']['before'] = {'different_query': True}
        with self.assertRaises(ValueError):
            semantic_evidence(changed, object())
        row['candidate_ids'] = []
        row['bound_rewrite_trace']['after'] = row['bound_rewrite_trace']['before']
        self.assertEqual(semantic_evidence(row, object())['status'], 'unchanged_bound_original')


if __name__ == '__main__':
    unittest.main()
