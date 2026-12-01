"""Joint usages must produce and price complete executable query alternatives."""

import copy
import importlib.util
import itertools
from pathlib import Path
import sqlite3
import unittest


ROOT = Path(__file__).resolve().parents[2]
SPEC = importlib.util.spec_from_file_location("combinations", ROOT / "myscripts/index_query_plan_combinations.py")
combinations = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(combinations)


def candidate(identifier):
    return {"id": identifier, "definition_key": identifier.upper(),
            "validation": {"semantic_proof": "rule_checked_under_declared_contracts", "source_binding": "passed"}}


def usage(part, *ids, owner="q", scope="local"):
    result = {"source": f"{owner}/0/{part}", "scope": scope, "candidate_ids": list(ids),
              "definitions": [identifier.upper() for identifier in ids],
              "reads": [{"covered_relationships": [index], "bindings": {f"p{part}": "n0"}}
                        for index, _ in enumerate(ids)], "remaining_relationships": []}
    if scope == "prefix":
        result.update(replaced_through_part=part, residual_query="RETURN key_0")
    return result


class JointPlanCombinationTests(unittest.TestCase):
    def setUp(self):
        self.candidates = {key: candidate(key) for key in ("a", "b", "c", "d", "producer")}
        self.calls = []

    def oracle(self, bundle):
        self.calls.append(bundle)
        return {"status": "ok", "semantic_check": "passed", "cost_scope": "whole_query",
                "requires": bundle["explicit_views"], "cost": 10,
                "evidence": {"test_only": True}}

    def generate(self, uses, **kwargs):
        return combinations.enumerate_query_plans("q", uses, self.candidates, self.oracle,
                                                  baseline={"cost": 100}, **kwargs)

    def test_same_part_is_one_atomic_proof_but_existing_multi_index_usage_is_preserved(self):
        result = self.generate([usage(0, "a"), usage(0, "b"), usage(0, "a", "b", "c")])
        self.assertEqual(len(result["plans"]), 3)
        self.assertTrue(all(len(call["uses"]) == 1 for call in self.calls))
        atomic = next(p for p in result["plans"] if len(p["explicit_views"]) == 3)
        self.assertEqual(atomic["read_use_count"], 3)
        self.assertEqual(atomic["composition"], "atomic_usage")
        self.assertTrue(result["plan_generation"]["complete"])

    def test_three_and_four_stage_compositions_are_real_oracle_calls(self):
        result = self.generate([usage(i, key) for i, key in enumerate("abcd")], max_views=4)
        self.assertEqual(len(result["plans"]), 15)
        self.assertIn(4, [len(call["uses"]) for call in self.calls])
        self.assertEqual(result["baseline"], {"cost": 100})
        self.assertTrue(result["plan_generation"]["complete"])
        self.calls.clear()
        capped = self.generate([usage(i, key) for i, key in enumerate("abcd")], max_views=4, max_plans=4)
        self.assertIn(3, [len(call["uses"]) for call in self.calls])
        self.assertTrue(capped["plan_generation"]["truncated"])

    def test_prefix_only_composes_with_later_local_parts(self):
        self.generate([usage(1, "a", scope="prefix"), usage(0, "b"), usage(2, "c"),
                       usage(3, "d", scope="prefix")], max_views=4)
        seen = {frozenset(call["explicit_views"]) for call in self.calls}
        self.assertIn(frozenset(["a", "c"]), seen)
        for forbidden in (("a", "b"), ("a", "d"), ("c", "d"), ("b", "d")):
            self.assertNotIn(frozenset(forbidden), seen)

    def test_proposal_order_is_deterministic_and_has_joint_opportunities_under_caps(self):
        many = [usage(0, key) for key in "abcd"] + [usage(1, "producer")]
        first = self.generate(many, max_plans=4)
        first_calls = [c["id"] for c in self.calls]
        self.assertTrue(any(len(c["uses"]) == 2 for c in self.calls))
        self.assertTrue(first["plan_generation"]["truncated"])
        self.assertIn("max_plans", first["plan_generation"]["queries"]["q"]["truncation_reasons"])
        self.calls.clear()
        second = self.generate(list(reversed(many)), max_plans=4)
        self.assertEqual(first_calls, [c["id"] for c in self.calls])
        self.assertEqual(first["plans"], second["plans"])

    def test_small_probe_budget_covers_parts_before_repeating_the_first_part(self):
        self.candidates.update({f"variant{i}": candidate(f"variant{i}") for i in range(40)})
        many = [usage(0, f"variant{i}") for i in range(40)] + [usage(1, "b"), usage(2, "c")]
        result = self.generate(many, max_plans=6)
        self.assertEqual([call["uses"][0]["source"] for call in self.calls[:3]],
                         ["q/0/0", "q/0/1", "q/0/2"])
        counts = result["plan_generation"]["queries"]["q"]["counts"]
        self.assertEqual(counts["attempted_query_parts"], 3)
        self.assertEqual(counts["input_physical_candidates"], 42)
        self.assertLess(counts["attempted_physical_candidates"], 42)
        self.assertTrue(result["plan_generation"]["truncated"])

    def test_physical_sets_get_probes_before_repeated_embedding_variants(self):
        many = []
        for index in range(40):
            variant = usage(0, "a")
            variant["aliases"] = {"outer_binding": f"binding_{index}"}
            many.append(variant)
        many.append(usage(0, "b"))
        self.generate(many, max_plans=2)
        self.assertEqual({tuple(call["explicit_views"]) for call in self.calls}, {("a",), ("b",)})

    def test_joint_exploration_reaches_later_parts_without_singleton_savings(self):
        self.candidates.update({f"variant{i}": candidate(f"variant{i}") for i in range(40)})
        many = [usage(0, f"variant{i}") for i in range(40)] + [usage(1, "b"), usage(2, "c")]
        def complementary(bundle):
            answer = self.oracle(bundle)
            answer["cost"] = 1 if set(bundle["explicit_views"]) == {"b", "c"} else 100
            return answer
        result = combinations.enumerate_query_plans("q", many, self.candidates, complementary,
            baseline=100, max_views=2, max_plans=10)
        self.assertEqual(min(int(plan["cost"]) for plan in result["plans"]), 1)
        self.assertTrue(all(plan["cost"] == "100" for plan in result["plans"]
                            if plan["composition"] == "atomic_usage"))
        self.assertEqual(len(result["plans"]), 10)
        self.assertTrue(result["plan_generation"]["truncated"])

    def test_candidate_names_do_not_change_which_physical_definitions_are_explored(self):
        uses = [usage(0, key) for key in "abcd"] + [usage(1, "producer")]
        original = self.generate(uses, max_plans=4)
        rename = {"a": "manual-looking", "b": "BI-special-looking", "c": "0000", "d": "zzzz",
                  "producer": "unrelated-benchmark"}
        renamed_candidates = {rename[key]: dict(value, id=rename[key])
                              for key, value in self.candidates.items()}
        renamed_uses = copy.deepcopy(uses)
        for use in renamed_uses:
            use["candidate_ids"] = [rename[key] for key in use["candidate_ids"]]
        renamed = combinations.enumerate_query_plans("q", list(reversed(renamed_uses)),
            renamed_candidates, self.oracle, baseline={"cost": 100}, max_plans=4)
        inverse = {value: key for key, value in rename.items()}
        self.assertEqual([set(plan["requires"]) for plan in original["plans"]],
                         [{inverse[key] for key in plan["requires"]} for plan in renamed["plans"]])
        self.assertEqual([plan["usage_ids"] for plan in original["plans"]],
                         [plan["usage_ids"] for plan in renamed["plans"]])

    def test_variant_layers_exhaust_the_same_universe_without_duplicate_probes(self):
        slots = [[f"slot{part}_variant{i}" for i in range(count)]
                 for part, count in enumerate((4, 2, 1, 3))]
        candidates = {key: candidate(key) for slot in slots for key in slot}
        uses = [usage(part, key) for part, slot in enumerate(slots) for key in slot]
        result = combinations.enumerate_query_plans("q", uses, candidates, self.oracle,
            baseline=100, max_views=4, max_plans=1000)
        expected = {frozenset(key for key in choice if key is not None)
                    for choice in itertools.product(*[(None, *slot) for slot in slots])}
        expected.remove(frozenset())
        actual = [frozenset(plan["requires"]) for plan in result["plans"]]
        self.assertEqual(set(actual), expected)
        self.assertEqual(len(actual), len(expected))
        self.assertTrue(result["plan_generation"]["complete"])

    def test_one_probe_budget_is_honest_about_unexplored_candidates(self):
        result = self.generate([usage(0, "a"), usage(1, "b"), usage(2, "c")], max_combinations=1)
        self.assertEqual(len(self.calls), 1)
        details = result["plan_generation"]["queries"]["q"]
        self.assertEqual(details["counts"]["attempted_physical_candidates"], 1)
        self.assertEqual(details["counts"]["unattempted_atomic_uses"], 2)
        self.assertIn("max_combinations", details["truncation_reasons"])
        self.assertFalse(details["exploration"]["uses_cost_estimates"])

    def test_repeated_index_is_used_at_all_stages_under_a_tight_plan_budget(self):
        self.candidates.update({f'v{i}': candidate(f'v{i}') for i in range(30)})
        uses = [usage(part, f'v{i}') for part in range(3) for i in range(30)]
        result = self.generate(uses, max_views=1, max_plans=100, max_combinations=1000)
        full = [p for p in result['plans'] if p['read_use_count'] == 3]
        self.assertTrue(full)
        self.assertTrue(all(len(p['requires']) == 1 for p in full))
        self.assertEqual(len(self.calls), len({c['id'] for c in self.calls}))
        self.assertTrue(result['plan_generation']['truncated'])

    def test_limits_and_unknown_oracle_results_never_make_up_costs(self):
        uses = [usage(i, key) for i, key in enumerate("abc")]
        result = self.generate(uses, max_views=2)
        self.assertTrue(result["plan_generation"]["truncated"])
        self.assertIn("max_views", result["plan_generation"]["queries"]["q"]["truncation_reasons"])
        self.calls.clear()
        result = self.generate(uses, max_combinations=0)
        self.assertEqual(self.calls, [])
        self.assertEqual(result["plans"], [])
        self.assertEqual(result["baseline"], {"cost": 100})
        self.assertTrue(result["plan_generation"]["truncated"])
        result = combinations.enumerate_query_plans("q", uses, self.candidates,
            lambda _: {"status": "unsupported", "reason": "Cannot rebind full residual"}, baseline=100)
        self.assertEqual(result["plans"], [])
        self.assertFalse(result["plan_generation"]["complete"])
        self.assertFalse(result["plan_generation"]["truncated"])
        self.assertEqual(len(result["plan_generation"]["queries"]["q"]["unsupported"]), 7)

    def test_pending_batches_have_no_dummy_cost_and_dependencies_are_not_read_uses(self):
        def pending(bundle):
            return {"status": "pending", "semantic_check": "passed", "cost_scope": "whole_query",
                    "requires": bundle["explicit_views"] + ["producer"], "job_id": "batch:" + bundle["id"]}
        result = combinations.enumerate_query_plans("q", [usage(0, "a"), usage(1, "b")],
            self.candidates, pending, baseline=100, max_views=2)
        self.assertEqual(result["plans"], [])
        self.assertEqual(len(result["pending_plans"]), 3)
        self.assertTrue(result["plan_generation"]["generation_complete"])
        self.assertFalse(result["plan_generation"]["complete"])
        self.assertEqual(result["plan_generation"]["pending_count"], 3)
        joint = next(p for p in result["pending_plans"] if p["read_use_count"] == 2)
        self.assertEqual(joint["explicit_views"], ["a", "b"])
        self.assertEqual(joint["dependency_ids"], ["producer"])
        self.assertNotIn("cost", joint)
        self.assertTrue(all("cost" not in plan for plan in result["pending_plans"]))
        single = combinations.enumerate_query_plans("q", [usage(0, "a")], self.candidates,
            pending, baseline=100, max_views=1)
        self.assertEqual(single["pending_plans"][0]["read_use_count"], 1)
        self.assertEqual(single["pending_plans"][0]["explicit_views"], ["a"])
        self.assertEqual(single["pending_plans"][0]["requires"], ["a", "producer"])

    def test_pipeline_components_are_explicit_and_need_pipeline_cost_scope(self):
        uses = [usage(0, "a"), usage(0, "b", owner="source")]
        result = self.generate(uses)
        self.assertEqual(len(result["plans"]), 1)
        with self.assertRaisesRegex(ValueError, "pipeline cost accounting"):
            self.generate(uses, component_query_ids=["source"])
        def oracle(bundle):
            return {"status": "ok", "semantic_check": "passed", "cost_scope": "whole_query_pipeline",
                    "requires": bundle["explicit_views"], "cost": 20}
        result = combinations.enumerate_query_plans("q", uses, self.candidates, oracle,
            baseline=100, component_query_ids=["source"])
        joint = next(p for p in result["plans"] if p["read_use_count"] == 2)
        self.assertEqual(joint["component_query_ids"], ["q", "source"])

    def test_validation_checks_proofs_complete_costs_and_physical_requirements(self):
        corrupt = usage(0, "a", "b")
        corrupt["reads"][1]["covered_relationships"] = [0]
        result = self.generate([corrupt])
        self.assertEqual(result["plans"], [])
        self.assertEqual(len(result["plan_generation"]["queries"]["q"]["invalid_input_uses"]), 1)
        for mutate in (lambda a: a.update(semantic_check="not_checked"),
                       lambda a: a.update(cost_scope="local_delta"),
                       lambda a: a.update(cost="NaN"),
                       lambda a: a.update(requires=[]),
                       lambda a: a.update(status="pending")):
            def bad(bundle):
                answer = self.oracle(bundle)
                mutate(answer)
                return answer
            with self.assertRaises(ValueError):
                combinations.enumerate_query_plans("q", [usage(0, "a")], self.candidates, bad, baseline=100)
        for key in ("max_views", "max_plans", "max_combinations"):
            with self.assertRaises(ValueError):
                self.generate([], **{key: -1})

    def test_sqlite_executes_whole_three_view_compositions_and_cost_is_not_additive(self):
        # This oracle actually rewrites and executes each complete query on a
        # tiny database. VM instruction counts are work observations for this
        # test only, never database latency or production SF1 measurements.
        db = sqlite3.connect(":memory:", cached_statements=0)
        self.addCleanup(db.close)
        db.execute("PRAGMA automatic_index=OFF")
        for key, size in (("a", 31), ("b", 37), ("c", 41)):
            db.execute(f"CREATE TABLE base_{key}(id INTEGER, keep INTEGER)")
            db.executemany(f"INSERT INTO base_{key} VALUES (?,?)", [(i, int(i < 4)) for i in range(size)])
            db.execute(f"CREATE TABLE view_{key} AS SELECT * FROM base_{key} WHERE keep=1")
        db.execute("ANALYZE")
        def execute(selected):
            tables = {key: ("view_" if key in selected else "base_") + key for key in "abc"}
            query = (f"SELECT a.id,b.id,c.id FROM {tables['a']} a JOIN {tables['b']} b "
                     f"JOIN {tables['c']} c WHERE a.keep=1 AND b.keep=1 AND c.keep=1 "
                     "AND a.id=b.id AND b.id=c.id")
            steps = [0]
            def step():
                steps[0] += 1
                return 0
            db.set_progress_handler(step, 1)
            rows = sorted(db.execute(query).fetchall())
            db.set_progress_handler(None, 0)
            return rows, steps[0], query
        expected, baseline, _ = execute(set())
        calls = []
        def execution_oracle(bundle):
            rows, steps, query = execute(set(bundle["explicit_views"]))
            self.assertEqual(rows, expected)
            calls.append((set(bundle["explicit_views"]), query))
            return {"status": "ok", "semantic_check": "passed", "cost_scope": "whole_query",
                    "requires": bundle["explicit_views"], "cost": steps,
                    "evidence": {"executed_query": query, "rows_equal_to_baseline": True}}
        result = combinations.enumerate_query_plans("q", [usage(i, key) for i, key in enumerate("abc")],
            self.candidates, execution_oracle, baseline=baseline)
        self.assertEqual(len(result["plans"]), 7)
        triple = next(p for p in result["plans"] if p["read_use_count"] == 3)
        self.assertTrue(any(selected == set("abc") for selected, _ in calls))
        self.assertTrue(all("view_" + key in triple["evidence"]["executed_query"] for key in "abc"))
        joint_saving = baseline - int(triple["cost"])
        singleton_sum = sum(baseline - int(p["cost"]) for p in result["plans"] if p["read_use_count"] == 1)
        self.assertNotEqual(joint_saving, singleton_sum)


if __name__ == "__main__":
    unittest.main()
