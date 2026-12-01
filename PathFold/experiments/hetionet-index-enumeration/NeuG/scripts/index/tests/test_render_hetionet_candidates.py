"""Verify the readable view preserves key roles, direction and usage requirements."""

import copy
import importlib.util
from pathlib import Path
import unittest


SCRIPT = Path(__file__).resolve().parents[1] / "render_hetionet_candidates.py"
spec = importlib.util.spec_from_file_location("hetionet_readable", SCRIPT)
render = importlib.util.module_from_spec(spec)
spec.loader.exec_module(render)


def fixture():
    candidate = {
        "id": "I-a", "kind": "aggregate", "keys": ["n0"], "predicates": [],
        "nodes": [{"binding": "n0", "labels": ["Gene"]}, {"binding": "n1", "labels": ["Gene"]}, {"binding": "n2", "labels": ["Compound"]}],
        "source_query": "MATCH (`n0`:`Gene`)-[`e0`:`INTERACTS_GiG`]-(`n1`:`Gene`)\nMATCH (`n1`:`Gene`)-[`e1`:`BINDS_CbG`]-(`n2`:`Compound`)\nRETURN `n0` AS key_0, COUNT(*) AS value_0",
        "columns": [{"kind": "count_rows", "type": "INT64", "distinct": False}],
        "carrier_ids": [0], "history_execution_count": 3, "query_names": ["q1"], "usage_ids": ["U-a"],
    }
    read = {"bindings": {"_c": "n2", "_g1": "n1", "_g2": "n0"}}
    use = {"id": "U-a", "candidate_ids": ["I-a"], "reads": [read], "query_names": ["q1"],
           "remaining_pattern": ["(`_g2`)-[`_edge`:ASSOCIATES_DaG]-(`_d`)"],
           "aliases": {"_g2": "g2", "_d": "d", "_c": "c", "_g1": "g1"}, "recoveries": [{"rule": "R2a"}]}
    return {"candidates": [candidate], "uses": [use], "queries": [{}], "enumeration": {"carriers": [{"kind": "vertex"}, {"kind": "derived_edge"}]}}


class ReadableContract(unittest.TestCase):
    def test_gene_key_stays_on_the_correct_end_of_the_path(self):
        r = render.readable_catalogue(fixture())["candidates"][0]
        self.assertEqual(["Gene g2"], r["lookup keys"])
        self.assertEqual("Compound c —BINDS_CbG— Gene g1 —INTERACTS_GiG— Gene g2", r["computed path"])
        self.assertEqual([False, False, True], [n["is key"] for n in r["path diagram"]["nodes"]])
        self.assertEqual(2, r["source computation"].count("MATCH "))
        self.assertEqual([{"Gene g2": "g2"}], r["query usage"][0]["example"]["index keys to query variables"])

    def test_endpoint_pair_order_is_not_silently_reversed(self):
        raw = fixture()
        raw["candidates"][0]["keys"] = ["n0", "n2"]
        raw["candidates"][0]["carrier_ids"] = [1]
        r = render.readable_catalogue(raw)["candidates"][0]
        self.assertEqual(["Gene g2", "Compound c"], r["lookup keys"])
        self.assertIn("key order is fixed", r["storage"][0])

    def test_usage_mode_is_specific_to_each_query_and_keeps_repeated_reads(self):
        raw = fixture()
        c = raw["candidates"][0]
        c["query_names"].append("q2")
        c["usage_ids"].append("U-b")
        u = copy.deepcopy(raw["uses"][0])
        u.update(id="U-b", query_names=["q2"], candidate_ids=["I-a", "I-a"], recoveries=[{"rule": "R7"}])
        u["reads"] *= 2
        raw["uses"].append(u)
        modes = render.readable_catalogue(raw)["candidates"][0]["query usage"]
        self.assertEqual("usable alone", modes[0]["usage"])
        self.assertEqual("must be combined", modes[1]["usage"])
        self.assertEqual(["C001", "C001"], modes[1]["example"]["joint reads"])
        self.assertIn("multiply", modes[1]["example"]["recovery"])

    def test_directed_relationship_keeps_arrow_when_display_order_reverses(self):
        c = fixture()["candidates"][0]
        c["source_query"] = "MATCH (`n0`:`Gene`)-[`e0`:`BINDS_CbG`]->(`n2`:`Compound`)\nRETURN `n0`, COUNT(*)"
        c["nodes"] = [c["nodes"][0], c["nodes"][2]]
        p = render.display_pattern(c)
        self.assertEqual("Compound c ←BINDS_CbG— Gene g", p["path"])
        self.assertEqual("leftward", p["edges"][0]["direction"])

    def test_html_escapes_query_names_and_has_no_broken_example_links(self):
        raw = fixture()
        hostile = '<script>alert("query")</script>'
        raw["candidates"][0]["query_names"] = [hostile]
        raw["uses"][0]["query_names"] = [hostile]
        page = render.html_page(render.readable_catalogue(raw))
        self.assertNotIn(hostile, page)
        self.assertIn("&lt;script&gt;", page)
        self.assertNotIn('href="#C225"', page)
        self.assertIn('href="#C001"', page)

    def test_renderer_does_not_modify_machine_output(self):
        raw = fixture()
        before = copy.deepcopy(raw)
        render.readable_catalogue(raw)
        self.assertEqual(before, raw)

    def test_statistics_keep_definitions_queries_and_witnesses_separate(self):
        raw = fixture()
        a = raw["candidates"][0]
        a.update(query_ids=["q1", "q2"], query_names=["q1", "q2"], history_execution_count=3)
        b = copy.deepcopy(a)
        b.update(id="I-b", keys=["n2"], query_ids=["q1"], query_names=["q1"], history_execution_count=2)
        b["source_query"] = b["source_query"].replace("RETURN `n0`", "RETURN `n2`")
        raw["candidates"].append(b)
        raw["queries"] = [{"id": "q1", "names": ["q1"], "executions": [{"count": 2}]},
                          {"id": "q2", "names": ["q2"], "executions": [{"count": 1}]}]
        raw["history"] = {"execution_count": 3}
        template = raw["uses"][0]
        raw["uses"] = []
        for number, (query, ids) in enumerate([
            ("q1", ["I-a"]), ("q1", ["I-a"]), ("q2", ["I-a"]),
            ("q1", ["I-b"]), ("q1", ["I-a", "I-b"]),
        ]):
            use = copy.deepcopy(template)
            use.update(id=f"U-{number}", query_id=query, query_names=[query], candidate_ids=ids,
                       reads=use["reads"] * len(ids))
            raw["uses"].append(use)
        for c in raw["candidates"]:
            c["usage_ids"] = [u["id"] for u in raw["uses"] if c["id"] in u["candidate_ids"]]
        stats = render.readable_catalogue(raw)["full statistics"]
        self.assertEqual(2, stats["overview"]["total candidates"])
        self.assertEqual(3, stats["overview"]["candidate-query links"])
        self.assertEqual(5, stats["overview"]["total usage plans"])
        self.assertEqual(3, stats["overview"]["history executions"])
        self.assertEqual(5, stats["overview"]["sum of candidate link frequencies"])
        self.assertEqual([2, 1], [q["candidate count"] for q in stats["per-query coverage"]])
        self.assertEqual([{"reads": 1, "plans": 4}, {"reads": 2, "plans": 1}], stats["usage plans"])
        self.assertEqual(0, stats["overview"]["combination-only candidate-query links"])

    def test_statistics_group_key_order_but_do_not_delete_candidates(self):
        raw = fixture()
        a = raw["candidates"][0]
        a["keys"] = ["n0", "n2"]
        b = copy.deepcopy(a)
        b.update(id="I-b", keys=["n2", "n0"], usage_ids=["U-b"])
        raw["candidates"].append(b)
        use = copy.deepcopy(raw["uses"][0])
        use.update(id="U-b", candidate_ids=["I-b"])
        raw["uses"].append(use)
        catalogue = render.readable_catalogue(raw)
        stats = catalogue["full statistics"]
        self.assertEqual(2, len(catalogue["candidates"]))
        self.assertEqual(1, stats["key order analysis"]["key-order-only pairs"])
        self.assertEqual(1, stats["key order analysis"]["groups ignoring key order"])
        self.assertEqual(1, stats["overview"]["canonical source path groups"])
        self.assertEqual(2, sum(g["candidate count"] for g in stats["all source path groups"]))

    def test_statistics_preserve_match_boundaries_when_grouping(self):
        raw = fixture()
        a = raw["candidates"][0]
        a["keys"] = ["n0", "n2"]
        b = copy.deepcopy(a)
        b.update(id="I-b", keys=["n2", "n0"], usage_ids=["U-b"])
        b["source_query"] = b["source_query"].replace("\nMATCH ", ", ")
        raw["candidates"].append(b)
        use = copy.deepcopy(raw["uses"][0])
        use.update(id="U-b", candidate_ids=["I-b"])
        raw["uses"].append(use)
        stats = render.readable_catalogue(raw)["full statistics"]
        self.assertEqual(0, stats["key order analysis"]["key-order-only pairs"])
        self.assertEqual(2, stats["key order analysis"]["groups ignoring key order"])
        self.assertEqual(2, stats["overview"]["canonical source path groups"])


if __name__ == "__main__":
    unittest.main()
