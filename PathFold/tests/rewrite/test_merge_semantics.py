"""Regressions for behaviour that develop and selection implemented differently
before their merge (see the merge plan, S4/S5/S6).

S4  Intersect over parallel edges: every edge is a separate binding, so a
    neighbour reached by m left edges and n right edges yields m*n rows.
S5  A FILL column on a node table: whole-node and explicit reads agree with
    and without rewriting (selection 0da90c9e shows the column in RETURN p for
    an ALTER-added column, and the merge keeps that).
S6  OPTIONAL MATCH filters on a reused anchor: a false/NULL WHERE must give a
    null-extended row, never drop the outer row or ignore the filter.
Each query is checked against hand-computed rows with rewriting off and on.
"""
import gc
import os
import tempfile
import unittest

from neug.database import Database

SCHEMA = [
    "CREATE NODE TABLE Person(id INT64, age INT64, PRIMARY KEY(id))",
    "CREATE REL TABLE KNOWS(FROM Person TO Person)",
    "CREATE REL TABLE LIKES(FROM Person TO Person)",
]
PEOPLE = [(1, 20), (2, 30), (3, 40), (4, 50)]
# KNOWS has parallel edges: 1->3 twice, 2->3 three times.
KNOWS = [(1, 2), (1, 3), (1, 3), (2, 3), (2, 3), (2, 3), (3, 4)]
LIKES = [(1, 3), (2, 3), (4, 1)]
DATA = (
    [f"CREATE (:Person {{id:{p}, age:{a}}})" for p, a in PEOPLE]
    + [f"MATCH (a:Person {{id:{a}}}), (b:Person {{id:{b}}}) CREATE (a)-[:KNOWS]->(b)"
       for a, b in KNOWS]
    + [f"MATCH (a:Person {{id:{a}}}), (b:Person {{id:{b}}}) CREATE (a)-[:LIKES]->(b)"
       for a, b in LIKES]
)


class MergeSemanticsTest(unittest.TestCase):
    def setUp(self):
        self.db_directory = tempfile.TemporaryDirectory(prefix="merge-semantics-")
        self.db = Database(db_path=self.db_directory.name, mode="w",
                           max_thread_num=1, checkpoint_on_close=False)
        self.c = self.db.connect()
        self.serial = 0
        for statement in SCHEMA + DATA:
            self.execute(statement)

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
            return list(self.c.execute(f"// merge {self.serial} {rewrite}\n" + query))
        finally:
            if previous is None:
                os.environ.pop("NEUG_DISABLE_INDEX_REWRITE", None)
            else:
                os.environ["NEUG_DISABLE_INDEX_REWRITE"] = previous

    def check(self, query, expected):
        self.assertEqual(self.execute(query), expected, query)
        self.assertEqual(self.execute(query, True), expected, query)

    # S4 ------------------------------------------------------------------
    def test_intersect_counts_parallel_edges_as_bindings(self):
        # Closing node 3 of (1)->(2) is reached by two 1->3 and three 2->3 edges.
        self.check("MATCH (a:Person)-[:KNOWS]->(b:Person), (a)-[:KNOWS]->(c:Person), "
                   "(b)-[:KNOWS]->(c) RETURN a.id, b.id, c.id, count(*)",
                   [[1, 2, 3, 6]])
        self.check("MATCH (a:Person)-[:KNOWS]->(c:Person)<-[:KNOWS]-(b:Person) "
                   "WHERE a.id = 1 AND b.id = 2 RETURN count(*)", [[6]])

    def test_distinct_edges_keep_parallel_edges_apart(self):
        self.check("MATCH (a:Person)-[e:KNOWS]->(b:Person) "
                   "RETURN count(DISTINCT e)", [[len(KNOWS)]])
        self.check("MATCH (a:Person)-[e:KNOWS]-(b:Person) WHERE a.id = 3 "
                   "RETURN count(DISTINCT e)", [[6]])

    # S5 ------------------------------------------------------------------
    def test_fill_column_is_not_part_of_the_node_value(self):
        self.execute("ALTER TABLE Person ADD IF NOT EXISTS knowsCount INT64 DEFAULT 0")
        self.execute("FILL Person(knowsCount) FROM (MATCH (a:Person)-[:KNOWS]->(b:Person) "
                     "RETURN a.id, count(*))")
        whole = "MATCH (p:Person) WHERE p.id = 1 RETURN p"
        self.assertEqual(self.execute(whole), self.execute(whole, True))
        # An explicit reference still reads the materialized value.
        self.check("MATCH (p:Person) WHERE p.id = 1 RETURN p.knowsCount", [[3]])

    # S6 ------------------------------------------------------------------
    def test_optional_filter_on_reused_anchor(self):
        self.check("MATCH (a:Person) OPTIONAL MATCH (a)-[:LIKES]->(b:Person) "
                   "WHERE a.age > 100 RETURN a.id, b.id ORDER BY a.id",
                   [[1, None], [2, None], [3, None], [4, None]])
        self.check("MATCH (a:Person) OPTIONAL MATCH (a)-[:LIKES]->(b:Person) "
                   "WHERE a.age < 25 RETURN a.id, b.id ORDER BY a.id",
                   [[1, 3], [2, None], [3, None], [4, None]])
        self.check("MATCH (a:Person)-[:KNOWS]->(x:Person) WITH DISTINCT a "
                   "OPTIONAL MATCH (a)-[:LIKES]->(b:Person) WHERE b.age > 35 "
                   "RETURN a.id, b.id ORDER BY a.id",
                   [[1, 3], [2, 3], [3, None]])
        self.check("MATCH (a:Person) OPTIONAL MATCH (a)-[:LIKES]->(b:Person), "
                   "(b)-[:KNOWS]->(a) RETURN a.id, b.id ORDER BY a.id",
                   [[1, None], [2, None], [3, None], [4, None]])

    def test_optional_count_with_filtered_anchor(self):
        self.check("MATCH (a:Person) OPTIONAL MATCH (a)-[:KNOWS]->(b:Person) "
                   "WHERE a.id <> 2 RETURN a.id, count(b) ORDER BY a.id",
                   [[1, 3], [2, 0], [3, 1], [4, 0]])


if __name__ == "__main__":
    unittest.main()
