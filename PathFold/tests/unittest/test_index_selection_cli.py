"""Process-level evaluation/selection integration with explicit estimated costs."""

from fractions import Fraction
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest


ROOT = Path(__file__).resolve().parents[2]
CLI = ROOT / "myscripts/select_index_candidates.py"


class IndexSelectionCliTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.enumeration_path = self.root / "enumeration.json"
        self.profile_path = self.root / "cost-profile.json"
        self.output = self.root / "output"
        self.enumeration = {
            "input": {"queries": [
                {"id": "q1", "executions": [{"count": 3}, {"count": 7}]},
                {"id": "q2", "executions": [{"count": 4}],
                 "computation_source_query_ids": ["source"]},
                {"id": "source", "role": "computation_source", "executions": [],
                 "workload_query_ids": ["q2"], "depends_on": []},
            ]},
            "candidates": [{"id": key, "definition_key": key.upper()} for key in ("a", "b", "c")],
            "uses": [
                {"source": "q1/0/0", "definitions": ["A", "B"]},
                {"source": "q1/0/1", "definitions": ["A", "A"]},
                {"source": "q2/0/0", "definitions": ["C"]},
                {"source": "source/0/0", "definitions": ["C"]},
            ],
        }
        self.profile = {
            "mode": "plans", "objective_policy": "query_only", "cost_unit": "optimizer_operations",
            "context": {"id": "fixture", "dataset": "explicit small fixture",
                        "parameter_distribution": "two fixed business query variants",
                        "resources": "offline model only", "cost_model": "fixture estimates, no execution"},
            "history_window_seconds": 4, "budget_bytes": 10,
            "assumptions": {"storage_additive": True},
            "conflict_policy": "fixture has no physical conflicts", "conflicts": [],
            "query_costs": {
                "q1": {"baseline": self.quantity(10), "alternatives": [
                    {"id": "a-plan", "requires": ["a"], "cost": self.quantity(6)},
                    {"id": "b-plan", "requires": ["b"], "cost": self.quantity(7)}]},
                "q2": {"baseline": self.quantity(8), "alternatives": [
                    {"id": "c-plan", "requires": ["c"], "cost": self.quantity(3)}]},
            },
            "candidate_costs": {key: {"storage": self.quantity(size, "bytes"), "requires": []}
                                for key, size in (("a", 5), ("b", 5), ("c", 4))},
            "computation_sources": {"source": {
                "state": "preexisting", "evidence": "estimated", "context_id": "fixture",
                "provenance": "Fixture explicitly assumes source already present in this baseline"}},
        }

    @staticmethod
    def quantity(value, unit="optimizer_operations"):
        return {"value": value, "unit": unit, "evidence": "estimated", "context_id": "fixture",
                "provenance": "Explicit fixture estimate for CLI integration; no measured runtime claim"}

    def run_cli(self, *extra, raw=None):
        self.enumeration_path.write_text(json.dumps(self.enumeration), encoding="utf-8")
        self.profile_path.write_text(json.dumps(self.profile), encoding="utf-8")
        args = (["--enumeration", str(self.enumeration_path), "--cost-profile", str(self.profile_path)]
                if raw is None else raw)
        return subprocess.run([sys.executable, str(CLI), *args, "--output", str(self.output), *extra],
                              cwd=ROOT, capture_output=True, text=True, timeout=20)

    def read(self, name):
        return json.loads((self.output / name).read_text(encoding="utf-8"))

    def test_query_only_estimated_evaluator_to_selector_uses_per_second_full_query_savings(self):
        completed = self.run_cli()
        self.assertEqual(completed.returncode, 0, completed.stderr)
        evaluation = self.read("evaluation.json")
        problem = self.read("problem.json")
        selection = self.read("selection.json")
        self.assertEqual(evaluation["status"], "ready")
        self.assertEqual(evaluation["observed_executions"], "14")
        self.assertEqual(evaluation["projected_executions"], "7/2")
        self.assertEqual({q["id"]: q["frequency"] for q in problem["queries"]}, {"q1": "5/2", "q2": "1"})
        self.assertEqual(selection["selected"], ["a", "c"])
        self.assertEqual(selection["objective"], "15")
        self.assertEqual(selection["upper_bound"], "15")
        self.assertTrue(selection["optimal"])
        self.assertTrue(selection["feasible"])
        self.assertEqual(selection["size_bytes"], "9")
        self.assertEqual(selection["cost_breakdown"]["maintenance_cost"], "0")
        self.assertEqual(selection["cost_breakdown"]["build_cost"], "0")
        self.assertEqual(evaluation["additivity_audit"]["status"], "refuted")
        self.assertEqual(selection["evaluation_context"]["objective_unit"], "optimizer_operations/second")
        self.assertEqual(selection["evaluation_context"]["horizon_role"], "unit_normalization_only")
        self.assertEqual(selection["evaluation_context"]["excluded_cost_components"],
                         ["build", "maintenance", "service_lifetime"])

    def test_report_labels_objective_units_frequency_and_excluded_costs(self):
        completed = self.run_cli()
        self.assertEqual(completed.returncode, 0, completed.stderr)
        report = (self.output / "report.md").read_text(encoding="utf-8")
        for expected in ("optimizer_operations/second", "queries/second", "Observation window: 4 s",
                         "not a service period", "construction cost, maintenance cost and the service period", "does not mean these actual costs are zero",
                         '"estimated"', "the mathematical bounds do not prove actual speedups", "Benefiting query items Q: 2",
                         "parameter variants counted separately", "Structural guarantee: `1/2`"):
            self.assertIn(expected, report)

    def test_missing_cost_data_exits_two_and_replaces_prior_selection_without_false_empty_optimum(self):
        self.assertEqual(self.run_cli().returncode, 0)
        self.profile["query_costs"]["q1"]["baseline"]["value"] = None
        completed = self.run_cli()
        self.assertEqual(completed.returncode, 2, completed.stderr)
        selection = self.read("selection.json")
        self.assertEqual(selection["status"], "needs_cost_data")
        self.assertIsNone(selection["selected"])
        for field in ("objective", "optimal", "upper_bound"):
            self.assertNotIn(field, selection)
        self.assertEqual(self.read("evaluation.json")["status"], "needs_cost_data")
        self.assertIn("Selection not run", (self.output / "report.md").read_text(encoding="utf-8"))

    def test_budget_override_applies_to_evaluation_and_selection_without_rewriting_input(self):
        completed = self.run_cli("--budget-bytes", "4")
        self.assertEqual(completed.returncode, 0, completed.stderr)
        self.assertEqual(self.read("selection.json")["selected"], ["c"])
        self.assertEqual(self.read("selection.json")["objective"], "5")
        self.assertEqual(self.read("problem.json")["budget_bytes"], 4)
        self.assertEqual(self.read("evaluation.json")["problem"]["budget_bytes"], 4)
        self.assertEqual(json.loads(self.profile_path.read_text())["budget_bytes"], 10)
        completed = self.run_cli("--budget-bytes", "0")
        self.assertEqual(completed.returncode, 0, completed.stderr)
        self.assertEqual(self.read("selection.json")["selected"], [])
        self.assertEqual(self.read("selection.json")["objective"], "0")
        self.assertTrue(self.read("selection.json")["optimal"])

    def test_complementary_bundle_passes_through_full_plan_model(self):
        self.profile["query_costs"]["q1"]["alternatives"] = [
            {"id": "joint", "requires": ["a", "b"], "cost": self.quantity(2)}]
        completed = self.run_cli()
        self.assertEqual(completed.returncode, 0, completed.stderr)
        self.assertEqual(self.read("selection.json")["selected"], ["a", "b"])
        self.assertEqual(self.read("selection.json")["objective"], "20")

    def test_stopped_search_reports_sound_gap_instead_of_claiming_zero_optimum(self):
        completed = self.run_cli("--max-nodes", "0", "--max-heuristic-evaluations", "0")
        self.assertEqual(completed.returncode, 0, completed.stderr)
        selection = self.read("selection.json")
        self.assertEqual(selection["selected"], [])
        self.assertEqual(selection["objective"], "0")
        self.assertGreaterEqual(Fraction(selection["upper_bound"]), 15)
        self.assertFalse(selection["optimal"])
        self.assertIn("no 1/Q structural guarantee is claimed", (self.output / "report.md").read_text(encoding="utf-8"))

    def test_independent_mode_cannot_override_refuted_additivity(self):
        self.profile["assumptions"]["independent_additive"] = True
        completed = self.run_cli("--mode", "independent")
        self.assertEqual(completed.returncode, 2, completed.stderr)
        self.assertEqual(self.read("selection.json")["status"], "model_assumption_refuted")
        self.assertIsNone(self.read("selection.json")["selected"])

    def test_invalid_cli_limits_and_missing_cost_profile_are_usage_errors(self):
        for option, value in (("--budget-bytes", "-1"), ("--budget-bytes", "1.5"),
                              ("--epsilon", "NaN"), ("--epsilon", "0"), ("--epsilon", "1"),
                              ("--epsilon", "1/0"), ("--max-nodes", "-1"),
                              ("--max-dp-work", "-1"), ("--max-heuristic-evaluations", "-1")):
            with self.subTest(option=option, value=value):
                completed = self.run_cli(option, value)
                self.assertEqual(completed.returncode, 2, completed.stderr)
                self.assertIn(option, completed.stderr)
                self.assertNotIn("Traceback", completed.stderr)
        completed = self.run_cli(raw=["--enumeration", str(self.enumeration_path)])
        self.assertEqual(completed.returncode, 2, completed.stderr)
        self.assertIn("requires --cost-profile", completed.stderr)

    def test_invalid_cost_context_returns_error_without_selecting(self):
        self.profile["query_costs"]["q1"]["baseline"]["context_id"] = "other-dataset"
        completed = self.run_cli()
        self.assertEqual(completed.returncode, 1)
        self.assertIn("Incomparable cost context", completed.stderr)
        self.assertFalse((self.output / "selection.json").exists())

    def test_normalized_problem_retains_exact_json_decimal_and_accepts_budget_override(self):
        problem_path = self.root / "problem.json"
        problem_path.write_text(
            '{"mode":"independent","budget_bytes":0,"candidates":'
            '[{"id":"precise","size_bytes":1,"gain":0.100000000000000000000000000001}]}',
            encoding="utf-8")
        completed = self.run_cli("--budget-bytes", "1", "--epsilon", "1/10",
                                 raw=["--problem", str(problem_path)])
        self.assertEqual(completed.returncode, 0, completed.stderr)
        selection = self.read("selection.json")
        self.assertEqual(selection["selected"], ["precise"])
        self.assertEqual(Fraction(selection["objective"]), Fraction("0.100000000000000000000000000001"))
        self.assertNotIn("evaluation_context", selection)

    def test_partial_multiview_generation_is_not_reported_as_global_rewrite_optimum(self):
        self.profile["plan_generation"] = {
            "complete": False, "truncated": True,
            "supported_scopes": ["verified-disjoint-parts"],
            "unsupported_scopes": ["arbitrary-overlapping-uses"],
            "queries": {"q1": {"complete": False, "truncated": True,
                                "limits": {"max_plans": 2}}},
        }
        completed = self.run_cli()
        self.assertEqual(completed.returncode, 0, completed.stderr)
        selected = self.read("selection.json")
        self.assertTrue(selected["optimal_for_supplied_plans"])
        self.assertEqual(selected["global_rewrite_optimality"], "not_established")
        self.assertIsNone(selected["global_rewrite_upper_bound"])
        self.assertEqual(selected["plan_universe"]["completeness"], "truncated")
        self.assertEqual(self.read("problem.json")["plan_generation"], self.profile["plan_generation"])
        report = (self.output / "report.md").read_text(encoding="utf-8")
        for text in ("Upper bound on the optimal benefit within the supplied plan set", "no upper bound on the benefit of all rewrites is given",
                     "omitted valid multi-view combinations", "verified-disjoint-parts"):
            self.assertIn(text, report)

    def test_actual_joint_read_evidence_is_visible_without_global_deployment_conflict(self):
        self.profile["query_costs"]["q1"]["alternatives"] = [
            {"id": "joint", "requires": ["a", "b"], "explicit_views": ["a", "b"],
             "read_use_count": 2, "use_ids": ["left", "right"], "usage_ids": ["left", "right"],
             "cost_scope": "whole_query", "cost": self.quantity(2)}]
        completed = self.run_cli()
        self.assertEqual(completed.returncode, 0, completed.stderr)
        result = self.read("selection.json")
        self.assertEqual(result["selected"], ["a", "b"])
        self.assertEqual(result["plan_universe"]["multi_view_plan_count"], 1)
        self.assertEqual(self.read("problem.json")["queries"][0]["plans"][0]["use_ids"], ["left", "right"])
        self.assertEqual(self.read("problem.json")["queries"][0]["plans"][0]["usage_ids"], ["left", "right"])
        self.assertEqual(self.read("problem.json")["queries"][0]["plans"][0]["cost_scope"], "whole_query")
        self.assertEqual(self.read("problem.json")["conflicts"], [])


if __name__ == "__main__":
    unittest.main()
