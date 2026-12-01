"""Catalog isolation before hypothetical row/ref labels are introduced."""

from pathlib import Path
import json
import subprocess
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "myscripts"))
from index_rewrite_catalog_guard import ensure_catalog_isolation


class CatalogIsolationTests(unittest.TestCase):
    def test_typed_paths_and_carried_graph_bindings_are_safe(self):
        for query in (
            "MATCH(p:P)-[:R]->(q) RETURN p,q",
            "MATCH(p:P)-[:R]->(q) WITH q AS z MATCH(z) RETURN z",
            "MATCH(p:P)-[:R]->(q) WITH DISTINCT p,q MATCH(q) RETURN q",
            "MATCH(p:P) WITH * MATCH(p) RETURN p",
            "MATCH(p:P),(q:Q) WHERE NOT (p)-[:R]-(q) RETURN p",
            "MATCH(p:P)-[:R*1..3]->(q) RETURN p,q",
            "MATCH(p:P)-[:R*0..3]->(q:Q) RETURN p,q",
            "MATCH(p:P)-[:R*0..3]->(q) RETURN p,q",
            "MATCH(p:P) WITH p AS z MATCH(z)-[:R*0..3]->(q) RETURN z,q",
            "MATCH(a)-[:R*0..]->(b)-[:R*0..]->(c:C) RETURN a,b,c",
            "MATCH(a)-[:R*0..]->(b),(b:B) RETURN a,b",
            "MATCH(`MATCH`:P)-[:`R`]->(`other`) RETURN 'MATCH(x)--(y)'",
            "MATCH(p:P) // MATCH(x)--(y)\n RETURN p",
        ):
            with self.subTest(query=query):
                self.assertTrue(ensure_catalog_isolation(query)["safe"])

    def test_fresh_open_nodes_in_untouched_later_stages_are_rejected(self):
        for query in (
            "MATCH(p:P) WITH p MATCH(x) RETURN p,x",
            "MATCH(p:P) WITH 1 AS x MATCH(p) RETURN p",
            "MATCH(p:P) WITH p.id AS p MATCH(p) RETURN p",
            "MATCH(p:P) WITH p AS q MATCH(p) RETURN p,q",
            "MATCH() RETURN COUNT(*)",
            "MATCH(p {id:1}) RETURN p",
        ):
            with self.subTest(query=query), self.assertRaisesRegex(ValueError, "fresh isolated"):
                ensure_catalog_isolation(query)

    def test_untyped_relationships_never_see_virtual_reference_types(self):
        for query in (
            "MATCH(p:P)-[r]-(x) RETURN p,x",
            "MATCH(p:P)-->(x) RETURN p,x",
            "MATCH(p:P)<--(x) RETURN p,x",
            "MATCH(p:P)-[{weight:1}]->(x) RETURN p,x",
            "MATCH(p:P),(q:Q) WHERE NOT (p)--(q) RETURN p",
            "MATCH(p:P) WITH p MATCH(p)-[r*1..2]->(x) RETURN x",
        ):
            with self.subTest(query=query), self.assertRaisesRegex(ValueError, "untyped relationships"):
                ensure_catalog_isolation(query)

    def test_scope_and_zero_length_boundaries_are_explicitly_unsupported(self):
        queries = [
            "MATCH(p:P) WHERE EXISTS { MATCH(x) RETURN x } RETURN p",
            "MATCH(p:P) WHERE EXISTS { (x) } RETURN p",
            "CALL { MATCH(x) RETURN x } RETURN x",
            "MATCH(p:P) RETURN p UNION MATCH(x) RETURN x",
            "MATCH(a)-[:R*0..3]->(b) RETURN a,b",
            "MATCH(a:A) WITH 1 AS other MATCH(a)-[:R*0..]->(b) RETURN a,b",
            "MATCH(a:A) WITH a.id AS a MATCH(a)-[:R*0..]->(b) RETURN a,b",
            "MATCH(p:P) RETURN [(p)-[:R]->(q) | q]",
            "RETURN [(x) | x]",
        ]
        for query in queries:
            with self.subTest(query=query), self.assertRaises(ValueError):
                ensure_catalog_isolation(query)

    def test_typed_exists_checks_each_correlated_scope(self):
        for query in (
            "MATCH(p:P),(q:P) WHERE NOT EXISTS { MATCH(p)-[:R]-(q) } RETURN p,q",
            "MATCH(c:C)-[:T]->(tag:T) WHERE NOT EXISTS { MATCH(c)-[:T]->(other:T) } RETURN tag",
            "MATCH(p:P) WHERE EXISTS { MATCH(p)-[:R]->(q) "
            "WHERE NOT EXISTS { MATCH(q)-[:R]->(r) } } RETURN p",
            "MATCH(p:P) WHERE EXISTS { MATCH(`MATCH`:P)-[:`R`]->(q) } RETURN p",
        ):
            with self.subTest(query=query):
                evidence = ensure_catalog_isolation(query)
                self.assertTrue(evidence["safe"])
                self.assertEqual(len(evidence["exists_scopes"]), 1)

    def test_exists_cannot_import_virtual_domains_or_export_local_bindings(self):
        for query in (
            "MATCH(p:P) WHERE EXISTS { MATCH(p)-->(q) } RETURN p",
            "MATCH(p:P) WHERE EXISTS { MATCH(p)-[r]-(q) } RETURN p",
            "MATCH(p:P) WHERE EXISTS { MATCH(p) } RETURN p",
            "MATCH(p:P) WHERE EXISTS { MATCH(q)-[:R*0..]->(r) } RETURN p",
            "MATCH(p:P) WHERE EXISTS { MATCH(p)-[:R]->(q) "
            "WHERE EXISTS { MATCH(q)-->(r) } } RETURN p",
            "MATCH(p:P) WHERE EXISTS { MATCH(q:Q) } WITH p MATCH(q) RETURN q",
            "MATCH(p:P) WHERE EXISTS { MATCH(p)-[:R]->(q) } WITH p MATCH(q) RETURN q",
        ):
            with self.subTest(query=query), self.assertRaises(ValueError):
                ensure_catalog_isolation(query)

    def test_real_bi_zero_length_queries_keep_their_base_domain_anchors(self):
        for relative in ("bi15a/baseline_weight.cypher", "bi17/baseline.cypher"):
            query = (ROOT / "examples/cpp/query_templates/ldbc-bi" / relative).read_text()
            self.assertTrue(ensure_catalog_isolation(query)["safe"], relative)

    @unittest.skipUnless((ROOT / "build/tests/unittest/index_rewrite_fixture_runner").exists(),
                         "build index_rewrite_fixture_runner for engine differential")
    def test_real_engine_virtual_rows_change_open_patterns_but_not_typed_ones(self):
        baseline = [
            "CREATE NODE TABLE P(id INT64, PRIMARY KEY(id))",
            "CREATE REL TABLE R(FROM P TO P)",
            "CREATE (:P {id:1}),(:P {id:2})",
            "MATCH(a:P),(b:P) WHERE a.id=1 AND b.id=2 CREATE(a)-[:R]->(b)",
        ]
        synthetic = [
            "CREATE NODE TABLE IVJ_ROW(id INT64, PRIMARY KEY(id))",
            "CREATE REL TABLE IVJ_REF(FROM IVJ_ROW TO P)",
            "CREATE (:IVJ_ROW {id:1})",
            "MATCH(a:IVJ_ROW),(b:P) WHERE b.id=1 CREATE(a)-[:IVJ_REF]->(b)",
        ]
        queries = [
            "MATCH(p:P) WITH p MATCH(x) RETURN COUNT(*) AS n",
            "MATCH(p:P)-[r]-(x) RETURN COUNT(*) AS n",
            "MATCH(p:P) WITH p MATCH(x:P) RETURN COUNT(*) AS n",
            "MATCH(p:P)-[:R]->(x) RETURN COUNT(*) AS n",
            "MATCH(p:P)-[:R*0..1]->(x) RETURN COUNT(*) AS n",
        ]
        results = []
        with tempfile.TemporaryDirectory() as directory:
            folder = Path(directory)
            for suffix, commands in (("base", baseline), ("virtual", baseline + synthetic)):
                job = {"commands": commands,
                       "queries": [{"id": str(i), "cypher": q} for i, q in enumerate(queries)]}
                source, output = folder / (suffix + ".json"), folder / (suffix + "-out.json")
                source.write_text(json.dumps(job))
                completed = subprocess.run([str(ROOT / "build/tests/unittest/index_rewrite_fixture_runner"),
                                            str(source), str(output)], capture_output=True, text=True, timeout=30)
                self.assertEqual(completed.returncode, 0, completed.stderr)
                rows = json.loads(output.read_text())["queries"]
                self.assertTrue(all(row["ok"] for row in rows), rows)
                results.append([row["rows"] for row in rows])
        self.assertEqual(results[0], [[[4]], [[2]], [[4]], [[1]], [[3]]])
        self.assertEqual(results[1], [[[6]], [[3]], [[4]], [[1]], [[3]]])
        for query in queries[:2]:
            with self.assertRaises(ValueError):
                ensure_catalog_isolation(query)
        for query in queries[2:]:
            self.assertTrue(ensure_catalog_isolation(query)["safe"])


if __name__ == "__main__":
    unittest.main()
