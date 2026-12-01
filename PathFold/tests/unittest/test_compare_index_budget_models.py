import unittest

from myscripts.compare_index_budget_models import comparable_problems
from myscripts.index_runtime_batches import INDEX_REWRITE_POLICY


def pool(names=("x", "y")):
    return {"evaluation": {"status": "ready", "cost_unit": "seconds", "objective_policy": "query_only",
        "frequency_unit": "queries/second", "objective_unit": "seconds/second", "context": {
        "cost_model": "measured_complete_query_median_v1",
        "index_rewrite_policy": INDEX_REWRITE_POLICY,
        "fingerprints": {key: key for key in ("dataset", "engine", "parameters", "resources")},
        "physical_access_context": "same-native-backend"}, "problem": {
            "budget_bytes": 2, "candidates": [{"id": "v", "size_bytes": 1}],
            "queries": [{"id": name, "frequency": 1, "baseline_cost": 10,
                         "plans": [{"id": "p", "requires": ["v"], "cost": 2}]} for name in names]}},
        "execution_enumeration": {"input": {"queries": [
            {"id": name, "shared_query_id": "q", "parameter_sha256": name} for name in ("x", "y")]}}}


class CompareBudgetModelTests(unittest.TestCase):
    def test_failed_parameter_is_excluded_from_both_pools_without_extrapolation(self):
        problems, coverage = comparable_problems({"generated": pool(), "manual": pool(("y",))})
        self.assertEqual(coverage["common_instances"], 1)
        self.assertEqual(coverage["common_arrivals_per_second"], "1")
        self.assertEqual(coverage["pools"]["generated"]["excluded_measured_instances"], ["x"])
        self.assertEqual(problems["generated"]["queries"][0]["frequency"], "1")
        self.assertEqual(problems["manual"]["queries"][0]["frequency"], "1")

    def test_changed_execution_contexts_cannot_share_a_performance_curve(self):
        for field in ("dataset", "engine", "parameters", "resources"):
            manual = pool()
            manual["evaluation"]["context"]["fingerprints"][field] = "different"
            with self.subTest(field=field), self.assertRaisesRegex(ValueError, field):
                comparable_problems({"generated": pool(), "manual": manual})
        manual = pool()
        manual["evaluation"]["context"]["physical_access_context"] = "rows"
        with self.assertRaisesRegex(ValueError, "backends"):
            comparable_problems({"generated": pool(), "manual": manual})

    def test_arrival_mismatch_and_empty_intersection_are_explicit_errors(self):
        manual = pool()
        manual["evaluation"]["problem"]["queries"][0]["frequency"] = 100
        with self.assertRaisesRegex(ValueError, "frequencies"):
            comparable_problems({"generated": pool(), "manual": manual})
        with self.assertRaisesRegex(ValueError, "No common"):
            comparable_problems({"generated": pool(("x",)), "manual": pool(("y",))})

    def test_catalog_contaminated_timings_are_not_reused_even_when_both_pools_match(self):
        left, right = pool(), pool()
        for source in (left, right):
            del source['evaluation']['context']['index_rewrite_policy']
        with self.assertRaisesRegex(ValueError, 'implicit FILL'):
            comparable_problems({'generated': left, 'manual': right})

    def test_row_work_or_horizon_models_cannot_be_reported_as_runtime_savings(self):
        for field, value in (("cost_unit", "optimizer_operations"),
                             ("objective_policy", "amortized"),
                             ("frequency_unit", "queries/horizon"),
                             ("objective_unit", "optimizer_operations/second")):
            source = pool()
            source["evaluation"][field] = value
            with self.subTest(field=field), self.assertRaisesRegex(ValueError, field):
                comparable_problems({"only": source})
        source = pool()
        source["evaluation"]["context"]["cost_model"] = "uncalibrated_row_work"
        with self.assertRaisesRegex(ValueError, "measured costs"):
            comparable_problems({"only": source})


if __name__ == "__main__":
    unittest.main()
