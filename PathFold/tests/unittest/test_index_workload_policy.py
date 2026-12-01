"""Frozen policies must not inherit an unimplementable per-parameter oracle."""
from fractions import Fraction
import unittest

from myscripts.index_selection import evaluate, optimize
from myscripts.index_workload_policy import shared_policy_problem


class FrozenWorkloadPolicyTests(unittest.TestCase):
    def fixture(self):
        problem = {"budget_bytes": 2,
            "candidates": [{"id": name, "size_bytes": 1} for name in ("a", "b")],
            "queries": [
                {"id": "x", "frequency": 3, "baseline_cost": 10, "plans": [
                    {"id": "pa", "requires": ["a"], "cost": 0},
                    {"id": "pb", "requires": ["b"], "cost": 9}]},
                {"id": "y", "frequency": 1, "baseline_cost": 10, "plans": [
                    {"id": "pa", "requires": ["a"], "cost": 9},
                    {"id": "pb", "requires": ["b"], "cost": 0}]}]}
        enum = {"input": {"queries": [
            {"id": name, "shared_query_id": "q", "parameter_sha256": name} for name in ("x", "y")]}}
        return problem, enum

    def test_weighted_fixed_policy_is_lower_than_unavailable_parameter_oracle(self):
        problem, enum = self.fixture()
        collapsed = shared_policy_problem(problem, enum)
        self.assertEqual(evaluate(problem, ["a", "b"])["objective"], "40")
        self.assertEqual(evaluate(collapsed, ["a", "b"])["objective"], "31")
        result = optimize(collapsed)
        self.assertEqual(result["query_plans"][0]["plan"], "pa")
        self.assertEqual(result["objective"], "31")
        self.assertEqual(Fraction(collapsed["queries"][0]["plans"][0]["cost"]), Fraction(9, 4))

    def test_failure_on_one_training_parameter_removes_plan_from_whole_policy(self):
        problem, enum = self.fixture()
        problem["queries"][1]["plans"] = [problem["queries"][1]["plans"][1]]
        collapsed = shared_policy_problem(problem, enum)
        self.assertEqual([p["id"] for p in collapsed["queries"][0]["plans"]], ["pb"])
        self.assertEqual(evaluate(collapsed, ["a", "b"])["objective"], "13")
        self.assertEqual(collapsed["execution_policy"]["groups"]["q"]["union_plans"], 2)

    def test_common_plan_identity_cannot_change_required_physical_views(self):
        problem, enum = self.fixture()
        problem["queries"][1]["plans"][0]["requires"] = ["b"]
        with self.assertRaisesRegex(ValueError, "physical requirements"):
            shared_policy_problem(problem, enum)

    def test_no_instance_measurement_is_silently_added(self):
        problem, enum = self.fixture()
        enum["input"]["queries"].append({"id": "unmeasured", "shared_query_id": "q", "parameter_sha256": "z"})
        collapsed = shared_policy_problem(problem, enum)
        self.assertEqual(collapsed["queries"][0]["frequency"], "4")
        self.assertEqual(collapsed["execution_policy"]["groups"]["q"]["training_instances"], ["x", "y"])


if __name__ == "__main__":
    unittest.main()
