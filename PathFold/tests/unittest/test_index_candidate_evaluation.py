"""Explicit cost accounting, temporal demand, and non-additive alternatives."""

import copy
import importlib.util
from pathlib import Path
import unittest


ROOT = Path(__file__).resolve().parents[2]
SPEC = importlib.util.spec_from_file_location("evaluation", ROOT / "myscripts/evaluate_index_candidates.py")
evaluation = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(evaluation)


class CandidateEvaluationTests(unittest.TestCase):
    def setUp(self):
        self.result = {
            "input": {"queries": [{"id": "q", "role": "workload", "templates": ["q"],
                                     "executions": [{"count": 3}, {"count": 7}]}]},
            "candidates": [{"id": "a", "definition_key": "A"}, {"id": "b", "definition_key": "B"}],
            "uses": [{"source": "q/0/0", "definitions": ["A", "A"]},
                     {"source": "q/0/0", "definitions": ["B"]},
                     {"source": "q/0/1", "definitions": ["A"]}],
        }
        self.profile = evaluation.cost_profile_template(self.result)
        self.profile.update({
            "context": {"id": "tiny-fixture", "dataset": "synthetic two-candidate graph",
                        "parameter_distribution": "one query", "resources": "no database execution",
                        "cost_model": "hand-authored synthetic rational costs"},
            "history_window_seconds": 10, "horizon_seconds": 10, "budget_bytes": 20,
            "conflict_policy": "explicit fixture pairs",
            "assumptions": {"storage_additive": True, "update_workload_complete": True,
                            "independent_additive": False},
        })
        self.profile["query_costs"]["q"] = {
            "baseline": self.quantity(10),
            "alternatives": [{"id": "a-plan", "requires": ["a"], "cost": self.quantity(6)},
                             {"id": "b-plan", "requires": ["b"], "cost": self.quantity(7)}],
        }
        for key in ("a", "b"):
            self.profile["candidate_costs"][key].update({
                "storage": self.quantity(5, "bytes"), "build": self.quantity(9),
            })

    def quantity(self, value, unit="seconds", evidence="synthetic"):
        return {"value": value, "unit": unit, "evidence": evidence,
                "context_id": "tiny-fixture", "provenance": "deliberate synthetic unit-test data"}

    def test_complete_alternatives_take_minimum_not_sum_of_candidate_gains(self):
        result = evaluation.evaluate_cost_profile(self.result, self.profile, ["a", "b"])
        self.assertEqual(result["status"], "ready")
        self.assertEqual(result["selection_evaluation"]["read_savings"], "40")
        self.assertEqual(result["selection_evaluation"]["net_gain"], "40")
        self.assertEqual(result["selection_evaluation"]["queries"][0]["plan"], "a-plan")
        self.assertEqual(result["additivity_audit"]["status"], "refuted")
        self.assertEqual(result["additivity_audit"]["counterexample"]["sum_singleton_read_savings"], "70")
        self.assertEqual(result["observed_executions"], "10")

    def test_candidate_truncation_and_model_identity_reach_the_mathematical_problem(self):
        self.result['query_search'] = [{'query': 'q', 'truncated': True, 'combinations': 10}]
        self.profile.update(cost_model_version='new-model', statistics_fingerprint='stats-1',
                            plan_fingerprint='plans-1', cost_coverage={'complete': True})
        self.profile['plan_generation'] = {'complete': True, 'truncated': False}
        report = evaluation.evaluate_cost_profile(self.result, self.profile)
        problem = report['problem']
        self.assertEqual(problem['cost_model_version'], 'new-model')
        self.assertEqual(problem['statistics_fingerprint'], 'stats-1')
        self.assertEqual(problem['model_context'], self.profile['context'])
        self.assertEqual(problem['plan_universe']['completeness'], 'truncated')
        self.assertEqual(problem['candidate_generation']['upstream']['query_search'], self.result['query_search'])

    def test_omitted_cost_pass_failures_are_not_hidden_by_known_retained_plans(self):
        self.profile['cost_coverage'] = {'complete': False, 'failed_plans': ['unpriced-extra-plan']}
        result = evaluation.evaluate_cost_profile(self.result, self.profile)
        self.assertEqual(result['status'], 'needs_cost_data')
        self.assertNotIn('problem', result)
        self.assertIn('cost_coverage', {gap['field'] for gap in result['missing_cost_data']})

    def test_slow_index_plan_keeps_baseline_option(self):
        self.profile["query_costs"]["q"]["alternatives"][0]["cost"] = self.quantity(99)
        result = evaluation.evaluate_cost_profile(self.result, self.profile, ["a"])
        self.assertEqual(result["selection_evaluation"]["read_savings"], "0")
        self.assertEqual(result["selection_evaluation"]["queries"][0]["plan"], "baseline")

    def test_maintenance_and_build_are_charged_once_with_explicit_horizon(self):
        self.profile["updates"] = [{"id": "insert", "rate": self.quantity("1/2", "events/second")}]
        self.profile["candidate_costs"]["a"]["maintenance_per_update"] = {"insert": self.quantity("1/3")}
        self.profile["candidate_costs"]["b"]["maintenance_per_update"] = {"insert": self.quantity(0)}
        steady = evaluation.evaluate_cost_profile(self.result, self.profile, ["a"])
        self.assertEqual(steady["selection_evaluation"]["maintenance_cost"], "5/3")
        self.assertEqual(steady["selection_evaluation"]["charged_build_cost"], "0")
        self.assertEqual(steady["selection_evaluation"]["net_gain"], "115/3")
        self.profile["objective_policy"] = "life_cycle"
        lifecycle = evaluation.evaluate_cost_profile(self.result, self.profile, ["a"])
        self.assertEqual(lifecycle["selection_evaluation"]["charged_build_cost"], "9")
        self.assertEqual(lifecycle["selection_evaluation"]["net_gain"], "88/3")

    def test_projected_rate_changes_counts_without_fabricating_speedup(self):
        self.profile.update({"weight_policy": "observed_rate", "horizon_seconds": 100})
        result = evaluation.evaluate_cost_profile(self.result, self.profile, ["a"])
        self.assertEqual(result["projected_executions"], "100")
        self.assertEqual(result["selection_evaluation"]["read_savings"], "400")
        self.assertEqual(result["problem"]["queries"][0]["baseline_cost"], "10")

    def test_missing_cost_data_never_turns_into_zero_scores(self):
        template = evaluation.cost_profile_template(self.result)
        result = evaluation.evaluate_cost_profile(self.result, template)
        self.assertEqual(result["status"], "needs_cost_data")
        self.assertNotIn("problem", result)
        self.assertNotIn("singleton_scores", result)
        fields = {gap["field"] for gap in result["missing_cost_data"]}
        self.assertIn("history_window_seconds", fields)
        self.assertIn("query_costs.q.baseline.value", fields)
        self.assertIn("candidate_costs.a.build.value", fields)
        self.assertIn("candidate_costs.a.read_cost_alternative", fields)

    def test_source_computations_preserve_frequency_and_require_materialization_provenance(self):
        self.result["input"]["queries"].append({"id": "weight-source", "role": "computation_source",
                                                "workload_query_ids": ["q"], "executions": [], "depends_on": []})
        self.result["input"]["queries"][0]["computation_source_query_ids"] = ["weight-source"]
        self.result["uses"].append({"source": "weight-source/0/0", "definitions": ["A", "A"]})
        missing = evaluation.evaluate_cost_profile(self.result, self.profile)
        self.assertEqual(missing["status"], "needs_cost_data")
        self.assertEqual(missing["observed_executions"], "10")
        self.profile["computation_sources"] = {"weight-source": {
            "state": "preexisting", "evidence": "synthetic", "context_id": "tiny-fixture",
            "provenance": "Synthetic fixture assumes this producer was installed before the baseline"}}
        result = evaluation.evaluate_cost_profile(self.result, self.profile, ["a"])
        self.assertEqual(result["status"], "ready")
        self.assertEqual(result["selection_evaluation"]["read_savings"], "40")
        self.assertEqual(result["candidate_cost_breakdown"][0]["observed_associated_executions"], "10")

    def test_complementary_bundle_is_not_discarded_for_zero_singleton_gain(self):
        self.profile["query_costs"]["q"]["alternatives"] = [
            {"id": "together", "requires": ["a", "b"], "cost": self.quantity(2)}]
        result = evaluation.evaluate_cost_profile(self.result, self.profile, ["a", "b"])
        self.assertTrue(all(score["singleton_read_savings"] == "0" for score in result["singleton_scores"]))
        self.assertEqual(result["selection_evaluation"]["read_savings"], "80")
        self.assertEqual(result["additivity_audit"]["status"], "refuted")

    def test_independent_mode_requires_assumption_and_rejects_a_counterexample(self):
        self.profile["mode"] = "independent"
        result = evaluation.evaluate_cost_profile(self.result, self.profile)
        self.assertEqual(result["status"], "model_assumption_required")
        self.profile["assumptions"]["independent_additive"] = True
        result = evaluation.evaluate_cost_profile(self.result, self.profile)
        self.assertEqual(result["status"], "model_assumption_refuted")
        self.assertNotIn("problem", result)
        self.profile["conflicts"] = [["a", "b"]]
        result = evaluation.evaluate_cost_profile(self.result, self.profile)
        self.assertEqual(result["status"], "ready")
        self.assertEqual(result["problem"]["mode"], "independent")
        self.assertEqual([c["gain"] for c in result["problem"]["candidates"]], ["40", "30"])

    def test_units_contexts_and_nonfinite_values_are_rejected(self):
        for field, value in [("unit", "optimizer_units"), ("context_id", "another-dataset"),
                             ("value", "NaN"), ("value", -1), ("evidence", "guessed")]:
            profile = copy.deepcopy(self.profile)
            profile["query_costs"]["q"]["baseline"][field] = value
            with self.subTest(field=field), self.assertRaises(ValueError):
                evaluation.evaluate_cost_profile(self.result, profile)

    def test_missing_maintenance_class_is_unknown_not_free(self):
        self.profile["updates"] = [{"id": "batch", "rate": self.quantity(1, "events/second")}]
        result = evaluation.evaluate_cost_profile(self.result, self.profile)
        self.assertEqual(result["status"], "needs_cost_data")
        self.assertTrue(any("maintenance_per_update.batch" in gap["field"] for gap in result["missing_cost_data"]))

    def test_dependency_cost_and_space_are_counted_once_and_cycles_rejected(self):
        self.profile["candidate_costs"]["a"]["requires"] = ["b"]
        self.profile["objective_policy"] = "life_cycle"
        result = evaluation.evaluate_cost_profile(self.result, self.profile, ["a", "b"])
        self.assertEqual(result["selection_evaluation"]["storage_bytes"], 10)
        self.assertEqual(result["selection_evaluation"]["charged_build_cost"], "18")
        with self.assertRaisesRegex(ValueError, "Missing selected prerequisite"):
            evaluation.joint_score(result["problem"], ["a"])
        self.profile["candidate_costs"]["b"]["requires"] = ["a"]
        with self.assertRaisesRegex(ValueError, "dependency cycle"):
            evaluation.evaluate_cost_profile(self.result, self.profile)

    def test_untimed_history_has_no_implicit_duration_and_timed_history_matches_fixed_windows(self):
        self.assertIsNone(evaluation.cost_profile_template(self.result)["history_window_seconds"])
        self.result["input"]["history_metadata"] = {"arrival_summary": {"window_count": 5, "window_seconds": 2}}
        self.assertEqual(evaluation.cost_profile_template(self.result)["history_window_seconds"], 10)
        self.profile["history_window_seconds"] = self.profile["horizon_seconds"] = 11
        with self.assertRaisesRegex(ValueError, "complete arrival windows"):
            evaluation.evaluate_cost_profile(self.result, self.profile)

    def test_explicit_zero_read_benefit_keeps_prerequisite_candidate(self):
        self.profile["query_costs"]["q"]["alternatives"] = [self.profile["query_costs"]["q"]["alternatives"][0]]
        self.profile["candidate_costs"]["a"]["requires"] = ["b"]
        self.profile["candidate_costs"]["b"]["no_read_benefit"] = True
        result = evaluation.evaluate_cost_profile(self.result, self.profile, ["a", "b"])
        self.assertEqual(result["status"], "ready")
        self.assertEqual(len(result["problem"]["candidates"]), 2)
        self.assertEqual(result["selection_evaluation"]["net_gain"], "40")

    def test_independent_mode_never_assumes_a_dependent_candidate_is_standalone(self):
        self.profile["candidate_costs"]["a"]["requires"] = ["b"]
        self.profile["mode"] = "independent"
        self.profile["assumptions"]["independent_additive"] = True
        result = evaluation.evaluate_cost_profile(self.result, self.profile)
        self.assertEqual(result["status"], "model_assumption_required")
        self.assertNotIn("problem", result)
        self.assertEqual(result["plans_problem"]["mode"], "plans")

    def test_business_query_cannot_masquerade_as_source_prerequisite(self):
        self.result["uses"][0]["requires_computation_sources"] = ["q"]
        with self.assertRaisesRegex(ValueError, "not a declared computation source"):
            evaluation.evaluate_cost_profile(self.result, self.profile)

    def test_query_only_uses_estimates_per_second_without_build_or_maintenance_data(self):
        self.profile.update({"objective_policy": "query_only", "weight_policy": "observed_rate",
                             "history_window_seconds": 4})
        self.profile.pop("horizon_seconds")
        self.profile.pop("updates")
        self.profile["assumptions"].pop("update_workload_complete")
        for entry in self.profile["candidate_costs"].values():
            entry.pop("build")
            entry.pop("maintenance_per_update")
            entry["storage"]["evidence"] = "estimated"
        query = self.profile["query_costs"]["q"]
        for quantity in [query["baseline"]] + [plan["cost"] for plan in query["alternatives"]]:
            quantity["unit"] = "optimizer_cardinality_operations"
            quantity["evidence"] = "estimated"
        self.profile["cost_unit"] = "optimizer_cardinality_operations"
        result = evaluation.evaluate_cost_profile(self.result, self.profile, ["a", "b"])
        self.assertEqual(result["status"], "ready")
        self.assertEqual(result["problem"]["queries"][0]["frequency"], "5/2")
        self.assertEqual(result["selection_evaluation"]["net_gain"], "10")
        self.assertEqual(result["selection_evaluation"]["maintenance_cost"], "0")
        self.assertEqual(result["selection_evaluation"]["charged_build_cost"], "0")
        self.assertEqual(result["horizon_seconds"], "1")
        self.assertEqual(result["horizon_role"], "unit_normalization_only")
        self.assertEqual(result["objective_unit"], "optimizer_cardinality_operations/second")
        self.assertEqual(result["evidence_counts"], {"estimated": 5})
        self.assertIsNone(result["candidate_cost_breakdown"][0]["one_time_build_cost"])
        self.assertEqual(result["candidate_cost_breakdown"][0]["build_cost_status"], "excluded_by_policy")

    def test_query_only_exclusion_does_not_validate_unused_cost_measurements(self):
        self.profile.update({"objective_policy": "query_only", "weight_policy": "observed_rate",
                             "horizon_seconds": 1, "updates": [{"id": "irrelevant"}]})
        for entry in self.profile["candidate_costs"].values():
            entry["build"] = {"value": None}
            entry["maintenance_per_update"] = {"unrelated": None}
        result = evaluation.evaluate_cost_profile(self.result, self.profile, ["a"])
        self.assertEqual(result["status"], "ready")
        self.assertEqual(result["selection_evaluation"]["net_gain"], "4")
        self.assertEqual(result["ignored_update_classes"], 1)

    def test_query_only_template_does_not_request_excluded_costs_or_invent_untimed_duration(self):
        template = evaluation.cost_profile_template(self.result, objective_policy="query_only")
        self.assertEqual(template["horizon_seconds"], 1)
        self.assertEqual(template["weight_policy"], "observed_rate")
        self.assertEqual(template["updates"], [])
        self.assertNotIn("build", template["candidate_costs"]["a"])
        self.assertNotIn("maintenance_per_update", template["candidate_costs"]["a"])
        result = evaluation.evaluate_cost_profile(self.result, template)
        fields = {gap["field"] for gap in result["missing_cost_data"]}
        self.assertIn("history_window_seconds", fields)
        self.assertNotIn("horizon_seconds", fields)
        self.assertFalse(any("build" in field or "maintenance" in field or "update" in field for field in fields))

    def test_query_only_rejects_service_horizon_or_replay_count_semantics(self):
        self.profile["objective_policy"] = "query_only"
        with self.assertRaisesRegex(ValueError, "unit normalization"):
            evaluation.evaluate_cost_profile(self.result, self.profile)
        self.profile["horizon_seconds"] = 1
        with self.assertRaisesRegex(ValueError, "requires observed_rate"):
            evaluation.evaluate_cost_profile(self.result, self.profile)

    def test_plan_generation_coverage_survives_normalization_without_global_claim(self):
        coverage = {"complete": False, "truncated": True,
                    "supported_scopes": ["verified-disjoint-queryparts"],
                    "unsupported_scopes": ["arbitrary-overlapping-local-uses"],
                    "queries": {"q": {"truncated": True, "limits": {"max_plans": 2}}}}
        self.profile["plan_generation"] = coverage
        result = evaluation.evaluate_cost_profile(self.result, self.profile)
        universe = result["plan_universe"]
        self.assertEqual(universe["completeness"], "truncated")
        self.assertEqual(universe["generation_coverage"], coverage)
        self.assertFalse(universe["global_rewrite_coverage_proven"])
        self.assertEqual(result["problem"]["plan_universe"], universe)
        self.assertEqual(result["problem"]["plan_generation"], coverage)
        self.assertEqual(universe["listed_plan_count"], 2)

    def test_deployment_prerequisites_are_not_counted_as_multiple_read_views(self):
        plan = {"id": "one-read-with-prerequisite", "requires": ["a", "b"],
                "explicit_views": ["a"], "read_use_count": 1, "cost": self.quantity(2)}
        self.profile["query_costs"]["q"]["alternatives"] = [plan]
        result = evaluation.evaluate_cost_profile(self.result, self.profile)
        self.assertEqual(result["plan_universe"]["multi_required_candidate_plan_count"], 1)
        self.assertEqual(result["plan_universe"]["multi_view_plan_count"], 0)
        normalized = result["problem"]["queries"][0]["plans"][0]
        self.assertEqual(normalized["explicit_views"], ["a"])
        self.assertEqual(normalized["read_use_count"], 1)
        plan.update(explicit_views=["a", "b"], read_use_count=2)
        result = evaluation.evaluate_cost_profile(self.result, self.profile)
        self.assertEqual(result["plan_universe"]["multi_view_plan_count"], 1)
        self.assertEqual(result["plan_universe"]["multiple_read_plan_count"], 1)

    def test_per_query_truncation_and_unreported_coverage_stay_distinct(self):
        self.profile.pop("plan_generation", None)
        result = evaluation.evaluate_cost_profile(self.result, self.profile)
        self.assertEqual(result["plan_universe"]["completeness"], "not_declared")
        self.assertIsNone(result["plan_universe"]["truncated"])
        self.profile["plan_generation"] = {"complete": True, "truncated": False}
        self.profile["query_costs"]["q"]["plan_generation"] = {"complete": False, "truncated": True}
        result = evaluation.evaluate_cost_profile(self.result, self.profile)
        self.assertEqual(result["plan_universe"]["completeness"], "truncated")
        self.assertTrue(result["plan_universe"]["query_generation_coverage"]["q"]["truncated"])

    def test_reported_read_views_must_be_required_and_match_read_count(self):
        plan = self.profile["query_costs"]["q"]["alternatives"][0]
        plan["explicit_views"] = ["b"]
        with self.assertRaisesRegex(ValueError, "explicit_views"):
            evaluation.evaluate_cost_profile(self.result, self.profile)
        plan.update(explicit_views=["a"], read_use_count=0)
        with self.assertRaisesRegex(ValueError, "read_use_count"):
            evaluation.evaluate_cost_profile(self.result, self.profile)

    def test_query_only_source_computations_never_increase_arrival_rate(self):
        self.profile.update({"objective_policy": "query_only", "weight_policy": "observed_rate",
                             "horizon_seconds": 1, "history_window_seconds": 4})
        self.result["input"]["queries"].append({"id": "source", "role": "computation_source",
                                                "workload_query_ids": ["q"], "executions": [{"count": 1000}]})
        self.result["uses"].append({"source": "source/0/0", "definitions": ["A", "A"]})
        result = evaluation.evaluate_cost_profile(self.result, self.profile, ["a"])
        self.assertEqual(result["observed_executions"], "10")
        self.assertEqual(result["projected_executions"], "5/2")
        self.assertEqual(result["selection_evaluation"]["net_gain"], "10")


if __name__ == "__main__":
    unittest.main()
