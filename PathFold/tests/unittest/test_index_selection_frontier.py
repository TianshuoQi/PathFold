"""Declared-universe bounds use no database, candidate allowlist or manual seed."""
import copy
from fractions import Fraction
import unittest

from myscripts.index_selection import optimize
from myscripts.index_selection_frontier import analyze_frontier


CONTRACT = {flag: True for flag in (
    "units_consistent", "costs_nonnegative", "workload_universe_complete",
    "candidate_universe_complete", "dependencies_complete", "conflicts_complete", "storage_additive",
)}


class SelectionFrontierTests(unittest.TestCase):
    def setUp(self):
        self.problem = {"mode": "plans", "budget_bytes": 1,
            "candidates": [{"id": "a", "size_bytes": 1}, {"id": "b", "size_bytes": 1}],
            "queries": [{"id": "q", "frequency": 2, "baseline_cost": 10,
                         "plans": [{"id": "pa", "cost": 8, "requires": ["a"]}]}]}

    def analyze(self, problem=None, **kwargs):
        return analyze_frontier(self.problem if problem is None else problem,
            **{"candidate_universe": ["a", "b"], "workload_universe": ["q"],
               "cost_unit": "estimated_seconds", "contract": CONTRACT, **kwargs})

    def test_unmeasured_estimated_winner_remains_selectable(self):
        self.problem["queries"][0]["plans"].append(
            {"id": "estimated_not_measured", "cost": "1/10", "requires": ["b"], "evidence": "estimated"})
        result = self.analyze()
        self.assertEqual(result["incumbent"]["selected"], ["b"])
        self.assertEqual(result["coverage"]["normalized_candidates"], 2)
        self.assertEqual(result["global_ratio_lower_bound"], "99/100")
        self.assertTrue(result["target_reached_for_declared_completion_model"])
        self.assertIsNone(result["runtime_guarantee"])
        self.assertFalse(result["measurement_membership_used_for_selection"])

    def test_explicit_universes_are_required_and_must_match(self):
        with self.assertRaises(TypeError):
            analyze_frontier(self.problem, cost_unit="seconds")
        reduced = copy.deepcopy(self.problem)
        reduced["candidates"] = reduced["candidates"][:1]
        with self.assertRaisesRegex(ValueError, "exactly match candidate_universe"):
            self.analyze(reduced)
        with self.assertRaisesRegex(ValueError, "workload_universe"):
            self.analyze(workload_universe=["q", "missing"])
        with self.assertRaisesRegex(ValueError, "duplicate"):
            self.analyze(candidate_universe=["a", "b", "b"])

    def test_unknown_baseline_prevents_full_bound_and_ratio(self):
        unresolved = [{"id": "pipeline", "reason": "complete online producer cost unknown"}]
        result = self.analyze(workload_universe=["q", "pipeline"], unresolved_baseline_queries=unresolved)
        self.assertIsNone(result["global_upper_bound"])
        self.assertIsNone(result["global_ratio_lower_bound"])
        self.assertEqual(result["gap_status"], "certificate_unavailable")
        self.assertEqual(result["unresolved"]["baseline_queries"], unresolved)
        self.assertEqual(result["known_model_bound"]["lower_bound"], "4")
        self.assertFalse(result["unknown_costs_filled_with_zero"])
        self.assertFalse(result["target_reached_for_declared_completion_model"])

    def test_multiview_complementarity_preserves_both_candidates(self):
        self.problem["budget_bytes"] = 2
        self.problem["queries"][0]["plans"] = [
            {"id": "pa", "cost": 10, "requires": ["a"]},
            {"id": "pb", "cost": 10, "requires": ["b"]},
            {"id": "joint", "cost": 1, "requires": ["a", "b"]}]
        result = self.analyze()
        self.assertEqual(result["incumbent"]["selected"], ["a", "b"])
        self.assertEqual(result["incumbent"]["objective"], "18")
        self.assertEqual(result["global_upper_bound"], "20")
        self.assertEqual(result["gap_status"], "gap_not_closed")

    def test_loose_bound_holds_for_every_tested_nonnegative_completion(self):
        metadata = [{"id": "pb", "query_id": "q", "requires": ["b"], "reason": "unpriced complete plan"}]
        result = self.analyze(unresolved_candidates=["b"], unresolved_plans=metadata)
        self.assertEqual(result["candidate_universe"], ["a", "b"])
        self.assertEqual(result["unresolved"]["plans"], metadata)
        self.assertEqual(result["known_model_bound"]["upper_bound"], "4")
        self.assertEqual(result["global_upper_bound"], "20")
        self.assertEqual(result["global_ratio_lower_bound"], "1/5")
        self.assertEqual(result["incumbent"]["selected"], ["a"])
        for cost in (0, "1/3", 1, 7, 9, 10, 20):
            completed = copy.deepcopy(self.problem)
            completed["queries"][0]["plans"].append({"id": "pb", "cost": cost, "requires": ["b"]})
            optimum = Fraction(optimize(completed)["objective"])
            self.assertLessEqual(optimum, Fraction(result["global_upper_bound"]))
            self.assertGreaterEqual(Fraction(result["known_model_bound"]["lower_bound"]),
                                    optimum * Fraction(result["global_ratio_lower_bound"]))

    def test_unknown_units_dependencies_and_coverage_never_certify_full_ratio(self):
        for flag in CONTRACT:
            result = self.analyze(contract={**CONTRACT, flag: None})
            self.assertIsNone(result["global_ratio_lower_bound"], flag)
            self.assertFalse(result["target_reached_for_declared_completion_model"])
        self.assertIsNone(self.analyze(cost_unit=None)["global_upper_bound"])
        result = self.analyze(contract={**CONTRACT, "dependencies_complete": False})
        self.assertEqual(result["global_upper_bound"], "20")
        self.assertIsNone(result["global_ratio_lower_bound"])
        with self.assertRaisesRegex(ValueError, "booleans"):
            self.analyze(contract={**CONTRACT, "units_consistent": "yes"})

    def test_unknown_storage_and_mixed_units_are_not_filled_or_converted(self):
        self.problem["candidates"][1]["size_bytes"] = None
        with self.assertRaisesRegex(ValueError, "unknown storage is not zero"):
            self.analyze()
        self.problem["candidates"][1]["size_bytes"] = 1
        self.problem["cost_unit"] = "estimated_row_work"
        with self.assertRaisesRegex(ValueError, "cost unit differs"):
            self.analyze(cost_unit="seconds")

    def test_missing_query_frequency_is_not_silently_assumed_uniform(self):
        self.problem["queries"][0].pop("frequency")
        with self.assertRaisesRegex(ValueError, "explicit baseline_cost and frequency"):
            self.analyze()

    def test_metadata_cannot_hide_known_baseline_or_duplicate_plan_cost(self):
        with self.assertRaisesRegex(ValueError, "must not also have known"):
            self.analyze(unresolved_baseline_queries=["q"])
        with self.assertRaisesRegex(ValueError, "already has a known cost"):
            self.analyze(unresolved_plans=[{"id": "pa", "query_id": "q"}])
        with self.assertRaisesRegex(ValueError, "outside candidate_universe"):
            self.analyze(unresolved_plans=[{"id": "unknown", "query_id": "q", "requires": ["missing"]}])

    def test_invalid_known_costs_are_rejected_and_inputs_not_mutated(self):
        original = copy.deepcopy(self.problem)
        self.analyze(unresolved_candidates=[{"id": "b", "reason": "unknown benefit"}])
        self.assertEqual(self.problem, original)
        self.problem["queries"][0]["plans"][0]["cost"] = -1
        with self.assertRaisesRegex(ValueError, "nonnegative"):
            self.analyze()

    def test_target_ratio_is_explicit_and_zero_gain_convention_is_scoped(self):
        self.assertTrue(self.analyze(target_ratio="1/5")["target_reached_for_declared_completion_model"])
        for value in (0, 2, True, "NaN"):
            with self.subTest(value=value), self.assertRaises(ValueError):
                self.analyze(target_ratio=value)
        self.problem["queries"][0]["baseline_cost"] = 0
        result = self.analyze(unresolved_candidates=["b"])
        self.assertEqual(result["global_upper_bound"], "0")
        self.assertEqual(result["global_ratio_lower_bound"], "1")
        self.assertEqual(result["global_rewrite_optimality"], "not_established")


if __name__ == "__main__":
    unittest.main()
