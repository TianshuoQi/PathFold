"""Contextual one-edge what-if estimates preserve input work and bag rows."""

import copy
import importlib.util
from pathlib import Path
import unittest


ROOT = Path(__file__).resolve().parents[2]
SPEC = importlib.util.spec_from_file_location("local_estimation", ROOT / "myscripts/estimate_local_index_uses.py")
local = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(local)


def row_work(node):
    """The shared estimator's unchanged-row EXTEND/GET_V/projection rules."""
    kids = [row_work(child) for child in node.get("children", [])]
    inputs = sum(x["rows"] for x in kids)
    own = node["cardinality"] if not kids else inputs
    if node["type"] in ("EXTEND", "GET_V", "HASH_JOIN"):
        own += node["cardinality"]
    return {"rows": node["cardinality"], "work": sum(x["work"] for x in kids) + own}


class LocalUseEstimationTests(unittest.TestCase):
    def setUp(self):
        self.candidate = {
            "id": "copy-edge", "kind": 0, "keys": ["n0", "n1"], "columns": [], "predicates": [],
            "nodes": [{"binding": "n0", "labels": ["PERSON"]}, {"binding": "n1", "labels": ["POST"]}],
            "source_query": "MATCH (`n0`:`PERSON`)-[`e0`:`LIKES`]->(`n1`:`POST`)\nRETURN `n0` AS key_0, `n1` AS key_1",
            "storage": {"kind": "derived_edge"},
            "validation": {"semantic_proof": "rule_checked_under_declared_contracts", "source_binding": "passed"},
        }
        self.use = {
            "scope": "local", "source": "q/0/0", "candidate_ids": ["copy-edge"],
            "aliases": {"_1_p": "p", "_2_m": "m"}, "recoveries": [],
            "remaining_relationships": [], "remaining_pattern": [],
            "reads": [{"bindings": {"_1_p": "n0", "_2_m": "n1", "_3_": "e0"},
                       "optional": False, "covered_relationships": [0], "columns": {},
                       "match_predicates": [], "null_bindings": [], "no_match_projections": {}}],
        }
        scan = {"type": "SCAN_NODE_TABLE", "cardinality": 10, "expressions": "p._ID", "children": []}
        extend = {"type": "EXTEND", "cardinality": 20, "expressions": "p-LIKES,->m Cardinality: 20", "children": [scan]}
        get_v = {"type": "GET_V", "cardinality": 20, "expressions": "GET_V() Cardinality: 20", "children": [extend]}
        self.probe = {"ok": True, "operators": {"type": "PROJECTION", "cardinality": 20,
                                                 "expressions": "p,m", "children": [get_v]}}

    def estimate(self, **kwargs):
        return local.estimate_local_use(self.candidate, self.use, self.probe,
                                        estimate_subtree=row_work, query_part_count=1, **kwargs)

    def test_copying_one_edge_has_equal_cost_without_an_invented_fused_lookup(self):
        result = self.estimate()
        self.assertEqual(result["status"], "estimated")
        self.assertEqual(result["baseline_consumer_cost"], 100)
        self.assertEqual(result["alternative_cost"], 100)
        self.assertEqual(result["removed_fragment_work"], 70)
        self.assertEqual(result["replacement_read_work"], 70)
        self.assertFalse(result["source_global_work_subtracted"])
        self.assertEqual(result["evidence"]["operator_path"], [0])
        self.assertEqual(result["evidence"]["preserved_input_path"], [0, 0, 0])
        self.assertEqual(result["evidence"]["output_rows_preserved"], 20)
        self.assertEqual(result["evidence"]["read_formula"], "input_rows + 3 * output_rows")

    def test_external_input_work_is_preserved_even_when_expensive(self):
        extend = self.probe["operators"]["children"][0]["children"][0]
        original = extend["children"][0]
        extend["children"] = [{"type": "FILTER", "cardinality": 10, "children": [original]}]
        result = self.estimate()
        self.assertEqual(result["baseline_consumer_cost"], 110)
        self.assertEqual(result["alternative_cost"], 110)
        self.assertEqual(result["removed_fragment_work"], 70)

    def test_reversed_plan_traversal_preserves_original_edge_orientation(self):
        extend = self.probe["operators"]["children"][0]["children"][0]
        extend["expressions"] = "m<-LIKES,-p Cardinality: 20"
        self.assertEqual(self.estimate()["status"], "estimated")
        extend["expressions"] = "m-LIKES,->p Cardinality: 20"
        self.assertEqual(self.estimate()["status"], "unsupported")

    def test_stage_and_duplicate_operator_ambiguity_are_rejected(self):
        for count in (None, 0, 2):
            result = local.estimate_local_use(self.candidate, self.use, self.probe,
                                              estimate_subtree=row_work, query_part_count=count)
            self.assertEqual(result["status"], "unsupported")
        self.probe["operators"]["children"].append(copy.deepcopy(self.probe["operators"]["children"][0]))
        self.assertEqual(self.estimate()["status"], "unsupported")

    def test_optional_aggregation_filters_hidden_keys_and_rel_identity_are_not_guessed(self):
        baseline_candidate, baseline_use = copy.deepcopy(self.candidate), copy.deepcopy(self.use)
        mutations = [
            lambda: self.candidate.update(kind=1),
            lambda: self.use["reads"][0].update(optional=True),
            lambda: self.use.update(recoveries=[{"rule": "R2"}]),
            lambda: self.candidate.update(columns=[{"kind": 1, "type": "INT64"}]),
            lambda: self.use["reads"][0].update(match_predicates=["p.id>0"]),
            lambda: self.candidate.update(keys=["n0"]),
            lambda: self.use["aliases"].pop("_2_m"),
            lambda: self.use["aliases"].update({"_3_": "relationship"}),
            lambda: self.use.update(remaining_relationships=[0]),
            lambda: self.use.update(remaining_pattern=["(`_1_p`)-[`_9_`:LIKES]->(`_2_m`)"]),
            lambda: self.candidate.update(validation={}),
        ]
        for index, mutate in enumerate(mutations):
            with self.subTest(index=index):
                self.candidate, self.use = copy.deepcopy(baseline_candidate), copy.deepcopy(baseline_use)
                mutate()
                self.assertEqual(self.estimate()["status"], "unsupported")

    def test_changed_get_v_rows_need_a_real_replacement_plan(self):
        self.probe["operators"]["children"][0]["cardinality"] = 5
        result = self.estimate()
        self.assertEqual(result["status"], "unsupported")
        self.assertIn("GET_V changes rows", result["reason"])


if __name__ == "__main__":
    unittest.main()
