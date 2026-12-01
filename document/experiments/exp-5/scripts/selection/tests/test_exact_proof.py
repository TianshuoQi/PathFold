"""Independent integer proof failures must retain evidence and block deployment."""
import json
import itertools
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from ortools.sat.python import cp_model

from selection.exact import require_integer_improvement, solve_exact
from selection.select import solve_budgets


def fixture():
    return dict(mode='plans', budget_bytes=3,
        candidates=[dict(id='a', size_bytes=2), dict(id='b', size_bytes=3)],
        queries=[dict(id='q', frequency='1/7', baseline_cost=20,
            plans=[dict(id='a', requires=['a'], cost='1/3'),
                   dict(id='b', requires=['b'], cost='1/2')])])


class ExactProofEvidence(unittest.TestCase):
    def test_strict_integer_domain_preserves_every_boolean_assignment(self):
        for coefficients in ((), (0,), (3, -2), (7, 11, -9)):
            for threshold in (-2, -1, 0, 2, 5, 9, sum(abs(c) for c in coefficients)):
                for bits in itertools.product((0, 1), repeat=len(coefficients)):
                    with self.subTest(coefficients=coefficients, threshold=threshold, bits=bits):
                        model = cp_model.CpModel()
                        variables = [model.new_bool_var(str(i)) for i in range(len(bits))]
                        objective = sum(c * v for c, v in zip(coefficients, variables))
                        model.maximize(objective)
                        require_integer_improvement(model, coefficients, objective, threshold)
                        for variable, value in zip(variables, bits):
                            model.add(variable == value)
                        checker = cp_model.CpSolver()
                        checker.parameters.num_search_workers = 1
                        checker.parameters.max_time_in_seconds = 5
                        status = checker.solve(model)
                        expected = sum(c * b for c, b in zip(coefficients, bits)) > threshold
                        self.assertEqual(status, cp_model.OPTIMAL if expected else cp_model.INFEASIBLE)

    def test_existing_domain_and_constant_offset_are_intersected(self):
        for kind in ('existing_domain', 'constant_offset'):
            for a, b in itertools.product((0, 1), repeat=2):
                with self.subTest(kind=kind, a=a, b=b):
                    model = cp_model.CpModel()
                    x, y = model.new_bool_var('x'), model.new_bool_var('y')
                    offset = 2 if kind == 'constant_offset' else 0
                    objective = 5 * x + 3 * y + offset
                    model.maximize(objective)
                    if kind == 'existing_domain':
                        model.proto.objective.domain.extend([-5, -3])
                    require_integer_improvement(model, [5, 3], objective, 4)
                    model.add(x == a)
                    model.add(y == b)
                    checker = cp_model.CpSolver()
                    checker.parameters.num_search_workers = 1
                    checker.parameters.max_time_in_seconds = 5
                    status = checker.solve(model)
                    value = 5 * a + 3 * b + offset
                    expected = value > 4 and (kind != 'existing_domain' or 3 <= value <= 5)
                    self.assertEqual(status, cp_model.OPTIMAL if expected else cp_model.INFEASIBLE)

    def interrupted_proof(self):
        calls = []

        class InterruptSecondSolve(cp_model.CpSolver):
            def solve(self, model, *args, **kwargs):
                calls.append(model)
                if len(calls) == 2:
                    self.parameters.max_time_in_seconds = 0
                return super().solve(model, *args, **kwargs)

        return patch.object(cp_model, 'CpSolver', InterruptSecondSolve)

    def test_failed_independent_proof_preserves_model_and_both_solver_responses(self):
        with tempfile.TemporaryDirectory() as directory, self.interrupted_proof():
            target = Path(directory)
            with self.assertRaisesRegex(RuntimeError, 'Strictly-better infeasibility'):
                solve_exact(fixture(), output=target, time_limit=10)
            evidence = json.loads((target / 'incomplete.json').read_text())
            self.assertEqual(evidence['status'], 'OPTIMAL')
            self.assertEqual(evidence['strict_improvement_status'], 'UNKNOWN')
            self.assertIn('status: OPTIMAL', evidence['response'])
            self.assertIn('status: UNKNOWN', evidence['strict_improvement_response'])
            self.assertFalse((target / 'selection.json').exists())
            proof = cp_model.CpModel()
            proof.proto.parse_text_format((target / 'strict-improvement.pbtxt').read_text())
        # A separate fresh solver can still reproduce the exact infeasibility
        # result from the saved proof after the interrupted caller is gone.
        checker = cp_model.CpSolver()
        checker.parameters.num_search_workers = 1
        checker.parameters.max_time_in_seconds = 10
        self.assertEqual(checker.solve(proof), cp_model.INFEASIBLE)

    def test_failed_proof_never_produces_a_deployable_selection(self):
        with tempfile.TemporaryDirectory() as directory, self.interrupted_proof():
            target = Path(directory)
            rows = solve_budgets(fixture(), [3], target, methods=('exact',), time_limit=10)
            self.assertEqual(rows[0]['selection_status'], 'optimum_not_established')
            self.assertFalse(rows[0]['optimum_proven'])
            self.assertIsNone(rows[0]['gain_ratio_to_complete_plan_optimum'])
            output = target / '3/plan-exact'
            self.assertFalse((output / 'deployment-selection.json').exists())
            result = json.loads((output / 'selection.json').read_text())
            self.assertEqual(result['statistics']['strict_improvement_status'], 'UNKNOWN')
            self.assertFalse(result['optimal'])


if __name__ == '__main__':
    unittest.main()
