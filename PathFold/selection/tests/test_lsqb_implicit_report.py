import copy
from fractions import Fraction
import unittest

from selection.lsqb_implicit_report import model_cost, verify_optimum, verify_samples


class LsqbImplicitReportTest(unittest.TestCase):
    def test_recompute_median_excluding_warmup_and_check_every_result(self):
        oracle = {'signature': [1, 'typed-result', 'schema'], 'columns': ['count'], 'types': ['INT64']}
        samples = [{'phase': phase, 'ok': True, 'elapsed_ms': elapsed, 'row_count': 1,
                    'result_sha256': 'typed-result', 'schema_sha256': 'schema'}
                   for phase, elapsed in [('warmup', 900), ('timed', 1), ('timed', 3),
                                           ('timed', 2), ('timed', 8), ('timed', 4)]]
        observed = {**oracle, 'median_ms': 3, 'samples': samples}
        raw = {**oracle, 'samples': samples}
        self.assertEqual(verify_samples(observed, raw, oracle), 3)
        wrong = copy.deepcopy(raw)
        wrong['samples'][0]['result_sha256'] = 'different'
        with self.assertRaises(ValueError):
            verify_samples({**observed, 'samples': wrong['samples']}, wrong, oracle)
        with self.assertRaises(ValueError):
            verify_samples({**observed, 'median_ms': 2}, raw, oracle)

    def test_superset_cost_is_the_cheapest_available_complete_plan(self):
        query = {'baseline_cost': 100, 'plans': [
            {'requires': ['a'], 'cost': 20}, {'requires': ['b'], 'cost': 10},
            {'requires': ['a', 'c'], 'cost': 1}]}
        self.assertEqual(model_cost(query, ['a', 'b']), 10)
        self.assertEqual(model_cost(query, []), 100)

    def test_opt_requires_strict_certificate_and_exact_scaling(self):
        certificate = {'optimal': True, 'optimal_for_supplied_plans': True,
            'upper_bound': '1/3', 'absolute_gap': 0, 'relative_gap_to_upper_bound': 0,
            'certificate': {'strict_improvement_status': 'INFEASIBLE', 'integer_objective': 1, 'objective_scale': 3},
            'statistics': {'status': 'OPTIMAL', 'strict_improvement_status': 'INFEASIBLE',
                'coefficient_rounding': False, 'relative_gap_limit': 0, 'absolute_gap_limit': 0,
                'response': 'status: OPTIMAL', 'strict_improvement_response': 'status: INFEASIBLE'}}
        verify_optimum(certificate, Fraction(1, 3))
        for key, value in [('integer_objective', 2), ('strict_improvement_status', 'UNKNOWN')]:
            changed = copy.deepcopy(certificate)
            changed['certificate'][key] = value
            with self.assertRaises(ValueError):
                verify_optimum(changed, Fraction(1, 3))


if __name__ == '__main__':
    unittest.main()
