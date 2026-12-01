"""Correlated scans that inherit predicates proven for every outer row.

The planner copies a predicate on node n into n's correlated ID scan only
when it holds for every outer row's n (row-preserving path, DISTINCT or
AGGREGATE only with n's identity as a key). These cases pin the rows; all
expectations are hand-computed with Cypher bag semantics.
"""
import gc
import os
import tempfile
import unittest

from neug.database import Database

SCHEMA = [
    "CREATE NODE TABLE Person(id INT64, name STRING, age INT64, PRIMARY KEY(id))",
    "CREATE REL TABLE KNOWS(FROM Person TO Person)",
    "CREATE REL TABLE LIKES(FROM Person TO Person)",
]
PEOPLE = [(1, "A", 20), (2, "B", 30), (3, "C", 40), (4, "D", 50), (5, "B", 60)]
# KNOWS 1->2 is a parallel pair.
KNOWS = [(1, 2), (1, 2), (2, 3), (3, 4), (5, 1), (4, 5)]
LIKES = [(3, 1), (4, 2), (1, 5), (2, 5)]
DATA = (
    [f"CREATE (:Person {{id:{i}, name:'{n}', age:{a}}})" for i, n, a in PEOPLE]
    + [f"MATCH (a:Person {{id:{a}}}), (b:Person {{id:{b}}}) CREATE (a)-[:KNOWS]->(b)" for a, b in KNOWS]
    + [f"MATCH (a:Person {{id:{a}}}), (b:Person {{id:{b}}}) CREATE (a)-[:LIKES]->(b)" for a, b in LIKES]
)


class OuterNodePredicateTest(unittest.TestCase):
    def setUp(self):
        self.db_directory = tempfile.TemporaryDirectory(prefix="outer-node-")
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
            return list(self.c.execute(f"// outer {self.serial} {rewrite}\n" + query))
        finally:
            if previous is None:
                os.environ.pop("NEUG_DISABLE_INDEX_REWRITE", None)
            else:
                os.environ["NEUG_DISABLE_INDEX_REWRITE"] = previous

    def check(self, query, expected):
        self.assertEqual(self.execute(query), expected, query)
        self.assertEqual(self.execute(query, True), expected, query)

    def test_carried_node_rescanned_after_with(self):
        self.check("MATCH (a:Person {name:'A'}) WITH a MATCH (a)-[:KNOWS]->(b:Person) "
                   "RETURN a.id, b.id ORDER BY a.id, b.id", [[1, 2], [1, 2]])

    def test_parallel_edge_duplicates_kept(self):
        self.check("MATCH (a:Person {name:'A'}) WITH a MATCH (a)-[k:KNOWS]->(b:Person) "
                   "RETURN count(k)", [[2]])

    def test_carried_through_with_distinct_node(self):
        self.check("MATCH (a:Person)-[:KNOWS]->(x:Person) WHERE a.name = 'A' WITH DISTINCT a "
                   "MATCH (a)<-[:LIKES]-(c:Person) RETURN a.id, c.id", [[1, 3]])

    def test_predicate_on_optional_side_not_copied(self):
        self.check("MATCH (a:Person) OPTIONAL MATCH (a)-[:KNOWS]->(b:Person {name:'B'}) WITH a, b "
                   "MATCH (b)-[:LIKES]->(c:Person) RETURN a.id, b.id, c.id ORDER BY a.id, b.id, c.id",
                   [[1, 2, 5], [1, 2, 5]])

    def test_null_extended_node(self):
        self.check("MATCH (a:Person) OPTIONAL MATCH (a)-[:KNOWS]->(b:Person {name:'B'}) WITH a, b "
                   "OPTIONAL MATCH (b)-[:LIKES]->(c:Person) RETURN a.id, b.id, c.id ORDER BY a.id, b.id, c.id",
                   [[1, 2, 5], [1, 2, 5], [2, None, None], [3, None, None], [4, 5, None], [5, None, None]])

    def test_group_key_with_having(self):
        self.check("MATCH (a:Person)-[:KNOWS]->(b:Person) WHERE a.age > 25 WITH a, count(b) AS k WHERE k >= 1 "
                   "MATCH (a)<-[:LIKES]-(c:Person) RETURN a.id, k, c.id ORDER BY a.id, c.id",
                   [[2, 1, 4], [5, 1, 1], [5, 1, 2]])

    def test_collected_node_stops_the_walk(self):
        self.check("MATCH (a:Person) WHERE a.age > 25 WITH collect(a) AS xs UNWIND xs AS a2 "
                   "MATCH (a2)-[:KNOWS]->(b:Person) RETURN a2.id, b.id ORDER BY a2.id, b.id",
                   [[2, 3], [3, 4], [4, 5], [5, 1]])

    def test_distinct_on_property_stops_the_walk(self):
        self.check("MATCH (a:Person) WHERE a.age > 25 WITH DISTINCT a.name AS nm "
                   "MATCH (p:Person {name: nm})-[:KNOWS]->(b:Person) RETURN nm, b.id ORDER BY nm, b.id",
                   [["B", 1], ["B", 3], ["C", 4], ["D", 5]])


if __name__ == "__main__":
    unittest.main()
