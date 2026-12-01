"""Exact-oracle tests for selection feasibility, bounds and model assumptions."""
import copy
from fractions import Fraction as F
import importlib.util
import json
from pathlib import Path
import random
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[2]
SPEC = importlib.util.spec_from_file_location("index_selection", ROOT / "myscripts/index_selection.py")
selection = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(selection)


def brute(problem):
    model = selection._Problem(problem)
    return max(model.objective(mask) for mask in range(1 << model.n)
               if not model.violations(mask))


def independent(rows, budget, conflicts=()):
    return {"mode": "independent", "budget_bytes": budget,
            "candidates": [{"id": name, "size_bytes": size, "gain": gain}
                           for name, size, gain in rows], "conflicts": list(conflicts)}


class IndexSelectionTests(unittest.TestCase):
    def test_bounded_exchange_escapes_a_greedy_budget_trap(self):
        # The original addition-only searches stop at gain 128 with h and
        # three bytes left. Replacing h (2 bytes) with d (5) reaches OPT=129.
        sizes = dict(zip('abcdefghij', [6,5,1,5,4,1,3,2,8,1]))
        specifications = [
            [('j',19),('eci',20),('e',7),('cbe',24),('g',24)],
            [('af',0),('gi',24),('dcf',26),('hd',14),('ad',24)],
            [('iah',2),('gf',14),('jbg',9),('idb',27),('fag',21)],
            [('g',11),('jgc',21),('gd',0),('gej',23),('hfg',1)],
            [('jg',24),('ijh',29),('c',24),('jf',0),('cib',28)]]
        problem = {'mode':'plans', 'budget_bytes':20,
            'candidates':[{'id':key,'size_bytes':size} for key,size in sizes.items()],
            'queries':[{'id':'q'+str(i),'frequency':1,'baseline_cost':30,
                'plans':[{'id':'p'+str(j),'requires':list(keys),'cost':cost}
                         for j,(keys,cost) in enumerate(rows)]}
                       for i,rows in enumerate(specifications)]}
        result = selection.optimize(problem,max_nodes=0,max_heuristic_evaluations=2000)
        self.assertEqual(result['objective'],'129')
        self.assertEqual(result['selected'],list('adefgj'))
        self.assertGreater(result['statistics']['heuristic_exchange_improving_rounds'],0)
        self.assertLessEqual(result['statistics']['heuristic_evaluations'],2000)
        self.assertLessEqual(result['statistics']['heuristic_exchange_checks'],4000)
        self.assert_certificate(problem,result)

    def assert_certificate(self, problem, result, optimum=None):
        self.assertTrue(result["feasible"])
        self.assertEqual(result["violations"], [])
        self.assertEqual(selection.evaluate(problem, result["selected"])["objective"], result["objective"])
        optimum = brute(problem) if optimum is None else optimum
        lower, upper = F(result["objective"]), F(result["upper_bound"])
        self.assertLessEqual(lower, optimum)
        self.assertGreaterEqual(upper, optimum)
        self.assertEqual(F(result["absolute_gap"]), upper - lower)
        if result["optimal"]:
            self.assertEqual(lower, optimum)
            self.assertEqual(lower, upper)
        beta = result["certificate"].get("structural_ratio")
        if beta is not None:
            self.assertGreaterEqual(lower, F(beta) * optimum)
            self.assertGreaterEqual(F(result["guarantee"]["certified_ratio"]), F(beta))

    def test_wiki_example_and_exact_certificate(self):
        problem = independent([("a", 6, 100), ("b", 4, 80),
                               ("c", 4, 70), ("d", 6, 90)], 10,
                              [("a", "b"), ("b", "d")])
        result = selection.optimize(problem)
        self.assertEqual(result["selected"], ["a", "c"])
        self.assertEqual(result["objective"], "170")
        self.assertEqual(result["upper_bound"], "550/3")
        self.assertEqual(result["guarantee"]["certified_ratio"], "51/55")
        self.assertEqual(result["certificate"]["q"], 2)
        self.assert_certificate(problem, result)

    def test_dp_resource_fallback_keeps_a_proved_ratio(self):
        problem = independent([("a", 6, 100), ("b", 4, 80), ("c", 4, 70)], 10,
                              [("a", "b")])
        result = selection.optimize(problem, max_dp_work=0)
        self.assertEqual(result["algorithm"], "independent_density_prefix_coloring")
        self.assertIn("exceeds", result["certificate"]["fallback_reason"])
        self.assertEqual(result["statistics"]["dp_transitions"], 0)
        self.assert_certificate(problem, result)

    def test_density_prefix_stops_at_first_item_that_does_not_fit(self):
        # d fits after b fails, but the relaxation prefix must stop at b.
        problem = independent([("a", 6, 60), ("b", 6, 54), ("d", 4, 4)], 10)
        result = selection.optimize(problem, algorithm="fast")
        self.assertEqual(result["certificate"]["intermediate"], ["a"])
        self.assertEqual(result["selected"], ["a", "d"])
        self.assert_certificate(problem, result)

    def test_bipartite_coloring_avoids_crown_first_fit_bad_family(self):
        k = 12
        rows = [(f"{i:02d}-{side}", 1, 1) for i in range(k) for side in ("u", "v")]
        edges = [(f"{i:02d}-u", f"{j:02d}-v") for i in range(k)
                 for j in range(k) if i != j]
        problem = independent(rows, 2 * k, edges)
        result = selection.optimize(problem, algorithm="fast")
        self.assertEqual(result["certificate"]["coloring_method"], "bipartite")
        self.assertEqual(result["certificate"]["q"], 2)
        self.assertEqual(F(result["objective"]), k)
        self.assert_certificate(problem, result, F(k))

    def test_nonbipartite_coloring_and_clique_upper_bound(self):
        problem = independent([("a", 1, 10), ("b", 1, 9), ("c", 1, 8)], 3,
                              [("a", "b"), ("a", "c"), ("b", "c")])
        result = selection.optimize(problem)
        self.assertEqual(result["certificate"]["coloring_method"], "degree_order_first_fit")
        self.assertEqual(result["certificate"]["clique_upper_bound"], "10")
        self.assertTrue(result["optimal"])
        self.assert_certificate(problem, result)

    def test_random_independent_instances_against_exhaustive_oracle(self):
        rng = random.Random(814)
        for _ in range(45):
            n = rng.randrange(1, 9)
            rows = [(str(i), rng.randrange(1, 8), F(rng.randrange(-4, 20), 3))
                    for i in range(n)]
            conflicts = [(str(i), str(j)) for i in range(n) for j in range(i)
                         if rng.random() < .28]
            problem = independent(rows, rng.randrange(0, 20), conflicts)
            optimum = brute(problem)
            for algorithm in ("wiki", "fast", "branch_and_bound"):
                result = selection.optimize(problem, algorithm=algorithm,
                                            epsilon="1/7", max_nodes=10000)
                self.assert_certificate(problem, result, optimum)
                if algorithm == "branch_and_bound":
                    self.assertTrue(result["optimal"])

    def test_large_budget_and_decimal_rounding_remain_exact(self):
        large = 10 ** 30
        problem = independent([("a", large, "1.000000000000000000000000000001"),
                               ("b", large + 1, 2)], large)
        result = selection.optimize(problem, epsilon="1/3")
        self.assertEqual(result["selected"], ["a"])
        self.assert_certificate(problem, result)
        problem = independent([("a", "0.1", "0.1"), ("b", "0.2", "0.2")], "0.3")
        result = selection.optimize(problem)
        self.assertEqual(result["size_bytes"], "3/10")
        self.assertEqual(result["objective"], "3/10")
        self.assert_certificate(problem, result)

    def test_zero_scaled_profits_never_duplicate_an_item(self):
        problem = independent([("large", 2, 100), ("tiny", 1, "1/10000")], 3)
        result = selection.optimize(problem, epsilon="0.9")
        self.assertEqual(len(result["selected"]), len(set(result["selected"])))
        self.assert_certificate(problem, result)

    def test_empty_or_nonpositive_independent_model_is_certified_zero(self):
        for problem in (independent([], 0), independent([("a", 1, -2)], 10),
                        independent([("a", 5, 10)], 0)):
            result = selection.optimize(problem)
            self.assertEqual(result["selected"], [])
            self.assertEqual(result["objective"], "0")
            self.assertEqual(result["upper_bound"], "0")
            self.assertTrue(result["optimal"])

    def test_alternative_plans_are_not_summed(self):
        problem = {"budget_bytes": 2, "candidates": [
            {"id": "a", "size_bytes": 1}, {"id": "b", "size_bytes": 1}],
            "queries": [{"id": "q", "frequency": 10, "baseline_cost": 100,
                         "plans": [{"id": "pa", "requires": ["a"], "cost": 60},
                                   {"id": "pb", "requires": ["b"], "cost": 50}]}]}
        self.assertEqual(selection.evaluate(problem, ["a", "b"])["objective"], "500")
        result = selection.optimize(problem)
        self.assert_certificate(problem, result)
        self.assertEqual(result["objective"], "500")
        self.assertEqual(result["query_plans"][0]["plan"], "pb")

    def test_complementary_views_need_complete_bundle(self):
        problem = {"budget_bytes": 2, "candidates": [
            {"id": "a", "size_bytes": 1}, {"id": "b", "size_bytes": 1}],
            "queries": [{"id": "q", "frequency": 1, "baseline_cost": 10,
                         "plans": [{"id": "ab", "requires": ["a", "b"], "cost": 0}]}]}
        self.assertEqual(selection.evaluate(problem, ["a"])["objective"], "0")
        self.assertEqual(selection.evaluate(problem, ["b"])["objective"], "0")
        result = selection.optimize(problem, max_nodes=0)
        self.assertEqual(result["selected"], ["a", "b"])
        self.assert_certificate(problem, result)

    def test_bundle_density_trajectory_avoids_large_absolute_gain_trap(self):
        problem = {"budget_bytes": 10, "candidates": [
            {"id": "large", "size_bytes": 10},
            {"id": "small-a", "size_bytes": 5},
            {"id": "small-b", "size_bytes": 5}], "queries": [
                {"id": name, "baseline_cost": benefit,
                 "plans": [{"requires": [name], "cost": 0}]}
                for name, benefit in (("large", 11), ("small-a", 10), ("small-b", 10))]}
        result = selection.optimize(problem, max_nodes=0)
        self.assertEqual(result["selected"], ["small-a", "small-b"])
        self.assertEqual(result["objective"], "20")
        paths = result["certificate"]["heuristic_trajectories"]
        self.assertEqual(paths["absolute_gain"]["objective"], "11")
        self.assertEqual(paths["marginal_gain_per_byte"]["objective"], "20")
        self.assert_certificate(problem, result)

    def test_plan_pair_seeds_escape_both_greedy_budget_traps(self):
        problem = {"budget_bytes": 10, "candidates": [
            {"id": "large", "size_bytes": 10},
            {"id": "bait", "size_bytes": 1},
            {"id": "medium-a", "size_bytes": 5},
            {"id": "medium-b", "size_bytes": 5}], "queries": [
                {"id": name, "baseline_cost": benefit,
                 "plans": [{"requires": [name], "cost": 0}]}
                for name, benefit in (("large", 15), ("bait", 3),
                                      ("medium-a", 10), ("medium-b", 10))]}
        result = selection.optimize(problem, max_nodes=0)
        paths = result["certificate"]["heuristic_trajectories"]
        self.assertEqual(paths["absolute_gain"]["objective"], "15")
        self.assertEqual(paths["marginal_gain_per_byte"]["objective"], "13")
        self.assertEqual(result["selected"], ["medium-a", "medium-b"])
        self.assertEqual(result["objective"], "20")
        self.assertTrue(result["certificate"]["pair_coverage"]["complete"])
        self.assertEqual(result["certificate"]["structural_ratio"], "1/2")
        self.assertEqual(result["statistics"]["expanded_nodes"], 0)
        self.assert_certificate(problem, result)

    def test_short_budget_prioritizes_complete_plans_independently_of_candidate_names(self):
        original = {"budget_bytes": 2, "candidates": [
            {"id": "unused-0", "size_bytes": 1}, {"id": "unused-1", "size_bytes": 1},
            {"id": "large-a", "size_bytes": 1}, {"id": "large-b", "size_bytes": 1},
            {"id": "small", "size_bytes": 1}, {"id": "medium", "size_bytes": 2}],
            "queries": [
                {"id": "large", "baseline_cost": 100,
                 "plans": [{"requires": ["large-a", "large-b"], "cost": 0}]},
                {"id": "small", "baseline_cost": 70,
                 "plans": [{"requires": ["small"], "cost": 0}]},
                {"id": "medium", "baseline_cost": 80,
                 "plans": [{"requires": ["medium"], "cost": 0}]}]}
        identifiers = [row["id"] for row in original["candidates"]]
        for reverse in (False, True):
            renamed = {name: f"{i:02d}" for i, name in enumerate(identifiers[::(-1 if reverse else 1)])}
            problem = copy.deepcopy(original)
            for row in problem["candidates"]:
                row["id"] = renamed[row["id"]]
            for query in problem["queries"]:
                for plan in query["plans"]:
                    plan["requires"] = [renamed[name] for name in plan["requires"]]
            for cap in (1, 2):
                result = selection.optimize(problem, max_nodes=0, max_heuristic_evaluations=cap)
                self.assertEqual(set(result["selected"]), {renamed["large-a"], renamed["large-b"]})
                self.assertEqual(result["objective"], "100")
                self.assertEqual(result["statistics"]["heuristic_evaluations"], cap)
                self.assertIsNone(result["certificate"]["structural_ratio"])
                priority = result["certificate"]["initial_bundle_priority"]
                self.assertEqual(priority["scored_complete_plan_bundles"], 3)
                self.assertEqual(len(priority["evaluated_prefix"]), cap)
                if cap == 2:
                    self.assertEqual(priority["evaluated_prefix"][1]["selected"], [renamed["small"]])
                shuffled = copy.deepcopy(problem)
                shuffled["candidates"].reverse()
                shuffled["queries"].reverse()
                shuffled_result = selection.optimize(shuffled, max_nodes=0, max_heuristic_evaluations=cap)
                for key in ("selected", "objective", "upper_bound", "statistics"):
                    self.assertEqual(result[key], shuffled_result[key])
                self.assertEqual(priority, shuffled_result["certificate"]["initial_bundle_priority"])
                self.assertEqual(sorted(result["query_plans"], key=lambda row: row["query"]),
                                 sorted(shuffled_result["query_plans"], key=lambda row: row["query"]))
                self.assert_certificate(problem, result)

    def test_short_budget_priority_never_sums_same_query_alternatives(self):
        problem = {"budget_bytes": 1, "candidates": [
            {"id": "a", "size_bytes": 1, "maintenance_cost": 10},
            {"id": "b", "size_bytes": 1}, {"id": "unused", "size_bytes": 1}],
            "queries": [
                {"id": "q1", "frequency": 2, "baseline_cost": 100, "plans": [
                    {"id": "a-slower", "requires": ["a"], "cost": 60},
                    {"id": "a-faster", "requires": ["a"], "cost": 40},
                    {"id": "b", "requires": ["b"], "cost": 5}]},
                {"id": "q2", "frequency": 3, "baseline_cost": 20,
                 "plans": [{"requires": ["a"], "cost": 0}]}]}
        # a's lower bound is 2*60 + 3*20 - 10 = 170, not 250.
        # b's bound is 2*95 = 190, so one evaluation must examine b.
        result = selection.optimize(problem, max_nodes=0, max_heuristic_evaluations=1)
        self.assertEqual(result["selected"], ["b"])
        self.assertEqual(result["objective"], "190")
        evidence = result["certificate"]["initial_bundle_priority"]["evaluated_prefix"]
        self.assertEqual(evidence[0]["complete_plan_gain_lower_bound"], "190")
        # The slower same-requirement plan is dominated before priority scans;
        # the full input still retains both alternatives as evidence.
        self.assertEqual(result["statistics"]["heuristic_priority_plan_scans"], 3)
        self.assertIsNone(result["certificate"]["structural_ratio"])
        self.assert_certificate(problem, result)

    def test_short_budget_priority_does_not_overstate_enabled_subplan_benefits(self):
        problem = {"budget_bytes": 3, "candidates": [
            {"id": "hub", "size_bytes": 1, "maintenance_cost": 2},
            {"id": "child", "size_bytes": 1, "requires": ["hub"]},
            {"id": "unused", "size_bytes": 1}], "queries": [
                {"id": "parent-query", "baseline_cost": 10,
                 "plans": [{"requires": ["hub"], "cost": 0}]},
                {"id": "child-query", "baseline_cost": 30,
                 "plans": [{"requires": ["child"], "cost": 0}]}]}
        result = selection.optimize(problem, max_nodes=0, max_heuristic_evaluations=1)
        evidence = result["certificate"]["initial_bundle_priority"]["evaluated_prefix"][0]
        self.assertEqual(evidence["complete_plan_gain_lower_bound"], "28")
        self.assertEqual(evidence["evaluated_objective"], "38")
        self.assertEqual(result["statistics"]["heuristic_evaluations"], 1)
        self.assert_certificate(problem, result)

    def test_negative_pair_seed_can_cross_shared_cost_barrier_by_augmentation(self):
        # No individual or paired query-plan deployment is profitable.
        # Three views sharing a prerequisite are jointly worth +2.
        problem = {"budget_bytes": 4, "candidates": [
            {"id": "hub", "size_bytes": 1, "maintenance_cost": 10}] + [
            {"id": name, "size_bytes": 1, "requires": ["hub"]}
            for name in ("a", "b", "c")], "queries": [
                {"id": name, "baseline_cost": 4,
                 "plans": [{"requires": [name], "cost": 0}]}
                for name in ("a", "b", "c")]}
        result = selection.optimize(problem, max_nodes=0)
        self.assertEqual(result["objective"], "2")
        self.assertEqual(result["selected"], ["a", "b", "c", "hub"])
        self.assertEqual(result["certificate"]["heuristic_trajectories"]["absolute_gain"]["objective"], "0")
        self.assertIsNone(result["certificate"]["structural_ratio"])
        self.assert_certificate(problem, result)

    def test_pair_check_cap_counts_infeasible_unions_without_objective_calls(self):
        problem = {"budget_bytes": 1,
                   "candidates": [{"id": str(i), "size_bytes": 1} for i in range(12)],
                   "queries": [{"id": str(i), "baseline_cost": 1,
                                "plans": [{"requires": [str(i)], "cost": 0}]} for i in range(12)]}
        result = selection.optimize(problem, max_nodes=0, max_heuristic_evaluations=13)
        stats = result["statistics"]
        self.assertEqual(stats["heuristic_evaluations"], 12)
        self.assertEqual(stats["heuristic_pair_checks"], 13)
        self.assertEqual(stats["heuristic_pair_objective_evaluations"], 0)
        self.assertFalse(result["certificate"]["pair_coverage"]["complete"])
        self.assertEqual(result["certificate"]["structural_ratio"], "1/12")
        self.assert_certificate(problem, result, F(1))
        completed = selection.optimize(problem, max_nodes=0, max_heuristic_evaluations=100)
        self.assertEqual(completed["statistics"]["heuristic_pair_checks"], 66)
        self.assertTrue(completed["certificate"]["pair_coverage"]["complete"])
        self.assertEqual(completed["certificate"]["structural_ratio"], "1/6")
        self.assert_certificate(problem, completed, F(1))

    def test_random_pair_search_caps_and_certificates_with_general_costs(self):
        rng = random.Random(310197)
        for _ in range(35):
            n = rng.randrange(3, 8)
            problem = {"budget_bytes": rng.randrange(2, 13),
                "candidates": [{"id": str(i), "size_bytes": rng.randrange(1, 4),
                                "maintenance_cost": rng.randrange(0, 4),
                                "requires": [str(j) for j in range(i) if rng.random() < .1]}
                               for i in range(n)],
                "conflicts": [[str(i), str(j)] for i in range(n) for j in range(i) if rng.random() < .1],
                "queries": [{"id": str(q), "frequency": rng.randrange(0, 4), "baseline_cost": 10,
                    "plans": [{"cost": rng.randrange(0, 12),
                               "requires": rng.sample([str(i) for i in range(n)], rng.randrange(1, 4))}
                              for _ in range(3)]} for q in range(4)]}
            optimum = brute(problem)
            for cap in (0, 1, 5, 20, 200):
                result = selection.optimize(problem, max_nodes=0, max_heuristic_evaluations=cap)
                self.assertLessEqual(result["statistics"]["heuristic_evaluations"], cap)
                self.assertLessEqual(result["statistics"]["heuristic_pair_checks"], cap)
                self.assert_certificate(problem, result, optimum)


    def test_node_bound_removes_plans_that_no_longer_fit_with_included_views(self):
        problem = {"budget_bytes": 10, "candidates": [
            {"id": "a", "size_bytes": 9}, {"id": "b", "size_bytes": 9},
            {"id": "c", "size_bytes": 4}], "queries": [
                {"id": name, "baseline_cost": benefit,
                 "plans": [{"requires": [name], "cost": 0}]}
                for name, benefit in (("a", 10), ("b", 9), ("c", 8))]}
        result = selection.optimize(problem, max_nodes=1, max_heuristic_evaluations=0)
        self.assertEqual(result["certificate"]["root_upper_bound"], "27")
        self.assertEqual(result["upper_bound"], "19")
        self.assert_certificate(problem, result)
        completed = selection.optimize(problem, max_nodes=2, max_heuristic_evaluations=0)
        self.assertTrue(completed["optimal"])
        self.assertEqual(completed["objective"], "10")
        self.assert_certificate(problem, completed)

    def test_shared_dependency_and_physical_cost_are_counted_once(self):
        problem = {"budget_bytes": 3, "candidates": [
            {"id": "a", "size_bytes": 1, "maintenance_cost": 10},
            {"id": "b", "size_bytes": 1, "requires": ["a"]},
            {"id": "c", "size_bytes": 1, "requires": ["a"]}],
            "queries": [
                {"id": "q1", "baseline_cost": 6, "plans": [{"requires": ["b"], "cost": 0}]},
                {"id": "q2", "baseline_cost": 6, "plans": [{"requires": ["c"], "cost": 0}]}]}
        self.assertEqual(selection.evaluate(problem, ["a", "b"])["objective"], "-4")
        result = selection.optimize(problem)
        self.assertEqual(result["selected"], ["a", "b", "c"])
        self.assertEqual(result["objective"], "2")
        self.assertEqual(result["cost_breakdown"]["maintenance_cost"], "10")
        self.assertEqual(result["build_order"][0], "a")
        self.assert_certificate(problem, result)
        paired = selection.optimize(problem, max_nodes=0)
        self.assertEqual(paired["objective"], "2")
        self.assert_certificate(problem, paired)
        stopped = selection.optimize(problem, max_nodes=0, max_heuristic_evaluations=0)
        self.assertEqual(stopped["objective"], "0")
        self.assertFalse(stopped["optimal"])
        self.assertFalse(stopped["guarantee"]["positive_ratio_certified"])
        self.assert_certificate(problem, stopped)

    def test_negative_net_gain_prerequisite_is_not_deleted(self):
        problem = independent([("prerequisite", 1, -4), ("benefit", 1, 10)], 2)
        problem["candidates"][1]["requires"] = ["prerequisite"]
        result = selection.optimize(problem)
        self.assertEqual(result["algorithm"], "bundle_branch_and_bound")
        self.assertEqual(result["objective"], "6")
        self.assertEqual(set(result["selected"]), {"prerequisite", "benefit"})
        self.assert_certificate(problem, result)
        with self.assertRaises(ValueError):
            selection.optimize(problem, algorithm="wiki")

    def test_conflicting_or_overbudget_prerequisite_closure_is_rejected(self):
        problem = independent([("a", 2, -1), ("b", 2, 20)], 3)
        problem["candidates"][1]["requires"] = ["a"]
        self.assertEqual(selection.optimize(problem)["objective"], "0")
        problem["budget_bytes"] = 4
        problem["conflicts"] = [["a", "b"]]
        self.assertEqual(selection.optimize(problem)["objective"], "0")
        self.assertFalse(selection.evaluate(problem, ["b"])["feasible"])

    def test_maintenance_and_build_costs_can_make_gain_nonmonotone(self):
        problem = {"budget_bytes": 2, "candidates": [
            {"id": "a", "size_bytes": 1, "maintenance_cost": 2, "build_cost": 3},
            {"id": "b", "size_bytes": 1, "maintenance_cost": 100}],
            "queries": [{"id": "q", "frequency": 2, "baseline_cost": 10,
                         "plans": [{"requires": ["a"], "cost": 1}]}]}
        self.assertEqual(selection.evaluate(problem, ["a"])["objective"], "13")
        self.assertEqual(selection.evaluate(problem, ["a", "b"])["objective"], "-87")
        result = selection.optimize(problem)
        self.assertEqual(result["selected"], ["a"])
        self.assert_certificate(problem, result)

    def test_anytime_frontier_bounds_against_random_plan_oracle(self):
        rng = random.Random(9271)
        for _ in range(35):
            n = rng.randrange(2, 9)
            candidates = [{"id": str(i), "size_bytes": rng.randrange(1, 5),
                           "maintenance_cost": rng.randrange(0, 5),
                           "requires": [str(j) for j in range(i) if rng.random() < .12]}
                          for i in range(n)]
            queries = [{"id": str(q), "frequency": rng.randrange(0, 5), "baseline_cost": 10,
                        "plans": [{"id": str(p), "cost": rng.randrange(0, 13),
                                   "requires": rng.sample([str(i) for i in range(n)], rng.randrange(1, min(n, 3) + 1))}
                                  for p in range(3)]} for q in range(3)]
            problem = {"budget_bytes": rng.randrange(1, 15), "candidates": candidates,
                       "queries": queries, "conflicts": [(str(i), str(j))
                           for i in range(n) for j in range(i) if rng.random() < .12]}
            optimum = brute(problem)
            for cap in (0, 1, 5, 10000):
                result = selection.optimize(problem, max_nodes=cap, max_heuristic_evaluations=0)
                self.assertLessEqual(result["statistics"]["expanded_nodes"], cap)
                self.assert_certificate(problem, result, optimum)
                if cap == 10000:
                    self.assertTrue(result["optimal"])

    def test_dependency_chains_do_not_depend_on_python_recursion_limit(self):
        n = 1100
        problem = independent([(str(i), 1, -1) for i in range(n)], 1)
        for i in range(1, n):
            problem["candidates"][i]["requires"] = [str(i - 1)]
        result = selection.optimize(problem, max_nodes=0, max_heuristic_evaluations=0)
        self.assertEqual(result["objective"], "0")
        self.assertTrue(result["optimal"])

    def test_validation_rejects_missing_references_cycles_and_invalid_numbers(self):
        base = independent([("a", 1, 1), ("b", 1, 1)], 2)
        for mutate in (
            lambda p: p["candidates"][0].update(requires=["missing"]),
            lambda p: (p["candidates"][0].update(requires=["b"]), p["candidates"][1].update(requires=["a"])),
            lambda p: p["candidates"][0].update(size_bytes=0),
            lambda p: p["candidates"][0].update(maintenance_cost=-1),
            lambda p: p.update(budget_bytes=float("nan")),
            lambda p: p.update(budget_bytes=True),
            lambda p: p.update(conflicts=[["a", "missing"]]),
        ):
            problem = copy.deepcopy(base)
            mutate(problem)
            with self.assertRaises(ValueError):
                selection.optimize(problem)
        for kwargs in ({"epsilon": 0}, {"epsilon": 1}, {"max_nodes": -1},
                       {"max_dp_work": True}, {"algorithm": "unknown"}):
            with self.assertRaises(ValueError):
                selection.optimize(base, **kwargs)

    def test_input_order_and_conflict_pair_order_are_irrelevant(self):
        problem = independent([("z", 2, 5), ("a", 2, 5), ("m", 2, 5)], 4,
                              [("z", "a")])
        first = selection.optimize(problem)
        problem["candidates"].reverse()
        problem["conflicts"] = [["a", "z"]]
        self.assertEqual(first, selection.optimize(problem))

    def test_json_cli_preserves_decimal_precision(self):
        with tempfile.TemporaryDirectory() as directory:
            source = Path(directory) / "problem.json"
            target = Path(directory) / "selection.json"
            source.write_text(json.dumps(independent([("a", 1, "1/3")], 1)))
            self.assertEqual(selection.main([str(source), str(target)]), 0)
            result = json.loads(target.read_text())
            self.assertEqual(result["objective"], "1/3")
            self.assertTrue(result["optimal"])

    def test_zero_penalty_complete_bundle_pass_certifies_one_over_positive_query_count(self):
        problem = {"budget_bytes": 2, "candidates": [{"id": "a", "size_bytes": 1},
                                                      {"id": "b", "size_bytes": 1}],
                   "queries": [{"id": key + "-parameter-variant", "frequency": 1, "baseline_cost": 10,
                                "plans": [{"requires": [key], "cost": 0}]} for key in ("a", "b")]}
        result = selection.optimize(problem, max_nodes=0, max_heuristic_evaluations=2)
        self.assertEqual(result["objective"], "10")
        self.assertEqual(result["upper_bound"], "20")
        self.assertFalse(result["optimal"])
        certificate = result["certificate"]
        self.assertEqual(certificate["structural_ratio"], "1/2")
        self.assertEqual(certificate["positive_query_count"], 2)
        self.assertEqual(certificate["first_round_best_plan_bundle_objective"], "10")
        self.assertEqual(certificate["bundle_coverage"],
                         {"required_plan_closures": 2, "evaluated_first_round": 2, "complete": True})
        self.assert_certificate(problem, result)
        for cap in (0, 1):
            stopped = selection.optimize(problem, max_nodes=0, max_heuristic_evaluations=cap)
            self.assertIsNone(stopped["certificate"]["structural_ratio"])
            self.assertFalse(stopped["certificate"]["bundle_coverage"]["complete"])
            self.assert_certificate(problem, stopped)

    def test_zero_penalty_plan_certificate_excludes_infeasible_and_nonpositive_queries(self):
        problem = {"budget_bytes": 2, "conflicts": [["a", "b"]],
                   "candidates": [{"id": "a", "size_bytes": 1}, {"id": "b", "size_bytes": 1}],
                   "queries": [
                       {"id": "useful", "frequency": 2, "baseline_cost": 10,
                        "plans": [{"requires": ["a"], "cost": 5}]},
                       {"id": "impossible-bundle", "frequency": 100, "baseline_cost": 100,
                        "plans": [{"requires": ["a", "b"], "cost": 0}]},
                       {"id": "no-arrivals", "frequency": 0, "baseline_cost": 100,
                        "plans": [{"requires": ["b"], "cost": 0}]},
                       {"id": "slower", "frequency": 100, "baseline_cost": 10,
                        "plans": [{"requires": ["b"], "cost": 20}]}]}
        result = selection.optimize(problem, max_nodes=0)
        self.assertEqual(result["certificate"]["positive_query_count"], 1)
        self.assertEqual(result["certificate"]["structural_ratio"], "1")
        self.assertEqual(result["certificate"]["feasible_plan_upper_bound"], "10")
        self.assertEqual(result["upper_bound"], "10")
        self.assertTrue(result["optimal"])
        self.assert_certificate(problem, result)
        problem["queries"][0]["frequency"] = 0
        zero = selection.optimize(problem, max_nodes=0, max_heuristic_evaluations=0)
        self.assertEqual(zero["certificate"]["positive_query_count"], 0)
        self.assertEqual(zero["certificate"]["structural_ratio_reason"], "no_feasible_positive_query_plan")
        self.assertEqual(zero["objective"], "0")
        self.assertEqual(zero["upper_bound"], "0")
        self.assertTrue(zero["optimal"])

    def test_query_count_ratio_is_not_claimed_with_build_or_maintenance_penalties(self):
        for penalty in ("maintenance_cost", "build_cost"):
            problem = {"budget_bytes": 1, "candidates": [{"id": "a", "size_bytes": 1, penalty: 1}],
                       "queries": [{"id": "q", "baseline_cost": 10,
                                    "plans": [{"requires": ["a"], "cost": 0}]}]}
            result = selection.optimize(problem, max_nodes=0)
            self.assertFalse(result["certificate"]["zero_candidate_costs"])
            self.assertIsNone(result["certificate"]["structural_ratio"])
            self.assert_certificate(problem, result)

    def test_zero_penalty_ratio_with_random_conflicts_dependencies_and_complementary_plans(self):
        rng = random.Random(31529)
        for _ in range(50):
            n = rng.randrange(2, 9)
            candidates = [{"id": str(i), "size_bytes": rng.randrange(1, 4),
                           "requires": [str(j) for j in range(i) if rng.random() < .15]}
                          for i in range(n)]
            queries = [{"id": str(q), "frequency": rng.randrange(0, 4), "baseline_cost": 10,
                        "plans": [{"cost": rng.randrange(0, 14),
                                   "requires": rng.sample([str(i) for i in range(n)], rng.randrange(1, min(n, 3) + 1))}
                                  for _ in range(3)]} for q in range(rng.randrange(1, 5))]
            problem = {"budget_bytes": rng.randrange(1, 12), "candidates": candidates,
                       "queries": queries, "conflicts": [(str(i), str(j))
                           for i in range(n) for j in range(i) if rng.random() < .1]}
            optimum = brute(problem)
            result = selection.optimize(problem, max_nodes=0)
            beta = F(result["certificate"]["structural_ratio"])
            self.assertGreaterEqual(F(result["objective"]), beta * optimum)
            self.assertGreaterEqual(F(result["guarantee"]["certified_ratio"]), beta)
            self.assertLessEqual(F(result["upper_bound"]), F(result["certificate"]["feasible_plan_upper_bound"]))
            self.assert_certificate(problem, result, optimum)


    def test_direct_api_restricted_plan_upper_does_not_bound_omitted_joint_plan(self):
        problem = {"budget_bytes": 2,
                   "candidates": [{"id": "a", "size_bytes": 1}, {"id": "b", "size_bytes": 1}],
                   "queries": [{"id": "q", "baseline_cost": 10, "frequency": 1,
                                "plans": [{"id": "a-only", "requires": ["a"], "cost": 6},
                                          {"id": "b-only", "requires": ["b"], "cost": 7}]}],
                   "plan_generation": {"complete": False, "truncated": True,
                                       "queries": {"q": {"truncated": True}}}}
        restricted = selection.optimize(problem)
        self.assertEqual(restricted["upper_bound"], "4")
        self.assertTrue(restricted["optimal"])
        self.assertTrue(restricted["optimal_for_supplied_plans"])
        self.assertEqual(restricted["global_rewrite_optimality"], "not_established")
        self.assertIsNone(restricted["global_rewrite_upper_bound"])
        self.assertEqual(restricted["plan_universe"]["completeness"], "truncated")
        self.assertEqual(restricted["plan_generation"], problem["plan_generation"])
        expanded = copy.deepcopy(problem)
        expanded["queries"][0]["plans"].append({"id": "joint", "requires": ["a", "b"],
                                              "explicit_views": ["a", "b"], "read_use_count": 2, "cost": 0})
        full = selection.optimize(expanded)
        self.assertEqual(full["objective"], "10")
        self.assertGreater(F(full["objective"]), F(restricted["upper_bound"]))
        self.assertEqual(full["plan_universe"]["multi_view_plan_count"], 1)

    def test_complete_supported_scope_never_auto_proves_all_legal_rewrites(self):
        problem = independent([("a", 1, 3)], 1)
        problem["plan_generation"] = {"complete": True, "truncated": False,
                                       "supported_scopes": ["one-querypart"]}
        problem["plan_universe"] = {"global_rewrite_coverage_proven": True}
        result = selection.optimize(problem)
        self.assertTrue(result["optimal_for_supplied_plans"])
        self.assertFalse(result["plan_universe"]["global_rewrite_coverage_proven"])
        self.assertEqual(result["plan_universe"]["completeness"], "declared_complete_within_supported_scopes")
        self.assertEqual(result["bound_scope"], "supplied_independent_additive_model")
        self.assertEqual(result["guarantee"]["plan_universe_scope"], result["bound_scope"])


if __name__ == "__main__":
    unittest.main()
