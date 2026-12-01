"""Relationship identity across traversal directions and parallel edges.

Pins the behaviour of selection's canonical edge identity (an edge reached in
the incoming direction is the same entity as when reached outgoing) for edge
tables without properties, with one property and with two properties, which
NeuG stores bundled or unbundled.
"""
import gc
import os
import tempfile
import unittest

from neug.database import Database

TABLES = {
    "E0": "",
    "E1": ", w INT64",
    "E2": ", w INT64, t INT64",
}
# Edges per table: 1->2 twice (parallel), 2->3, 3->1.
EDGES = [(1, 2, 10), (1, 2, 11), (2, 3, 12), (3, 1, 13)]


class EdgeIdentityTest(unittest.TestCase):
    def setUp(self):
        self.db_directory = tempfile.TemporaryDirectory(prefix="edge-identity-")
        self.db = Database(db_path=self.db_directory.name, mode="w",
                           max_thread_num=1, checkpoint_on_close=False)
        self.c = self.db.connect()
        self.serial = 0
        self.execute("CREATE NODE TABLE N(id INT64, PRIMARY KEY(id))")
        self.execute("CREATE (:N {id:1}), (:N {id:2}), (:N {id:3})")
        for table, props in TABLES.items():
            self.execute(f"CREATE REL TABLE {table}(FROM N TO N{props})")
            for a, b, w in EDGES:
                values = {"E0": "", "E1": f" {{w:{w}}}", "E2": f" {{w:{w}, t:{w + 100}}}"}[table]
                self.execute(f"MATCH (a:N {{id:{a}}}), (b:N {{id:{b}}}) CREATE (a)-[:{table}{values}]->(b)")

    def tearDown(self):
        self.c.close()
        self.db._connections.clear()
        self.c = None
        gc.collect()
        self.db.close()
        self.db_directory.cleanup()

    def execute(self, query, rewrite=False):
        self.serial += 1
        previous = os.environ.get("NEUG_DISABLE_INDEX_REWRITE")
        os.environ["NEUG_DISABLE_INDEX_REWRITE"] = "0" if rewrite else "1"
        try:
            return list(self.c.execute(f"// edge {self.serial} {rewrite}\n" + query))
        finally:
            if previous is None:
                os.environ.pop("NEUG_DISABLE_INDEX_REWRITE", None)
            else:
                os.environ["NEUG_DISABLE_INDEX_REWRITE"] = previous

    def check(self, query, expected):
        self.assertEqual(self.execute(query), expected, query)
        self.assertEqual(self.execute(query, True), expected, query)

    def test_count_distinct_undirected(self):
        for t in TABLES:
            with self.subTest(table=t):
                self.check(f"MATCH (a:N)-[e:{t}]-(b:N) RETURN count(*), count(DISTINCT e)",
                           [[8, 4]])
                self.check(f"MATCH (a:N)<-[e:{t}]-(b:N) RETURN count(DISTINCT e)", [[4]])

    def test_equality_across_directions(self):
        for t in TABLES:
            with self.subTest(table=t):
                # Each of the 8 (edge, orientation) bindings meets itself once
                # from the opposite orientation; parallel edges stay distinct.
                self.check(f"MATCH (x:N)-[e1:{t}]-(y:N) MATCH (y)-[e2:{t}]-(x) "
                           f"WHERE e1 = e2 RETURN count(*)", [[8]])
                self.check(f"MATCH (x:N)-[e1:{t}]->(y:N) MATCH (y)<-[e2:{t}]-(x) "
                           f"WHERE e1 <> e2 RETURN count(*)", [[2]])

    def test_return_edge_same_from_both_directions(self):
        for t in TABLES:
            with self.subTest(table=t):
                out = sorted(str(r[0]) for r in self.execute(
                    f"MATCH (a:N {{id:1}})-[e:{t}]->(b:N {{id:2}}) RETURN e"))
                inc = sorted(str(r[0]) for r in self.execute(
                    f"MATCH (b:N {{id:2}})<-[e:{t}]-(a:N {{id:1}}) RETURN e"))
                self.assertEqual(len(out), 2)
                if t != "E0":
                    self.assertNotEqual(out[0], out[1], "parallel edges must stay distinct")
                # E0 (no properties): the printed value of the two parallel
                # edges is identical on selection 0da90c9e (_ID is per
                # endpoint pair there); engine identity is still distinct,
                # see the DISTINCT/equality/DELETE tests.
                self.assertEqual(out, inc)

    def test_delete_after_incoming_match(self):
        for t in TABLES:
            with self.subTest(table=t):
                self.execute(f"MATCH (b:N {{id:2}})<-[e:{t}]-(a:N {{id:1}}) WITH e LIMIT 1 DELETE e")
                self.check(f"MATCH (a:N {{id:1}})-[e:{t}]->(b:N {{id:2}}) RETURN count(e)", [[1]])
                self.check(f"MATCH (a:N)-[e:{t}]->(b:N) RETURN count(e)", [[3]])

    def test_set_after_incoming_match(self):
        for t in ("E1", "E2"):
            with self.subTest(table=t):
                self.execute(f"MATCH (b:N {{id:2}})<-[e:{t}]-(a:N {{id:1}}) "
                             f"WHERE e.w = 11 SET e.w = 99")
                self.check(f"MATCH (a:N {{id:1}})-[e:{t}]->(b:N {{id:2}}) "
                           f"RETURN e.w ORDER BY e.w", [[10], [99]])


if __name__ == "__main__":
    unittest.main()
