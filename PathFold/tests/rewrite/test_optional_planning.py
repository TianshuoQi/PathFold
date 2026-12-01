"""OPTIONAL / correlated planning regressions kept from selection's
plan_subquery.cpp, plus the merge's node-local guard push-down.

Every expectation is computed by hand with Cypher bag semantics and checked
with rewriting off and on.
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
# Person 5 omits age. The storage default for this INT64 property is zero.
DATA = (
    ["CREATE (:Person {id:1, age:20}), (:Person {id:2, age:30}), "
     "(:Person {id:3, age:40}), (:Person {id:4, age:50}), (:Person {id:5})"]
    + [f"MATCH (a:Person {{id:{a}}}), (b:Person {{id:{b}}}) CREATE (a)-[:KNOWS]->(b)"
       for a, b in [(1, 2), (1, 3), (1, 3), (2, 3), (3, 4), (5, 1)]]
    + [f"MATCH (a:Person {{id:{a}}}), (b:Person {{id:{b}}}) CREATE (a)-[:LIKES]->(b)"
       for a, b in [(1, 3), (2, 3), (4, 1)]]
)


class OptionalPlanningTest(unittest.TestCase):
    def setUp(self):
        self.db_directory = tempfile.TemporaryDirectory(prefix="optional-planning-")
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
            return list(self.c.execute(f"// optional {self.serial} {rewrite}\n" + query))
        finally:
            if previous is None:
                os.environ.pop("NEUG_DISABLE_INDEX_REWRITE", None)
            else:
                os.environ["NEUG_DISABLE_INDEX_REWRITE"] = previous

    def check(self, query, expected):
        self.assertEqual(self.execute(query), expected, query)
        self.assertEqual(self.execute(query, True), expected, query)

    def test_node_local_guard_false_true(self):
        # Guard on the correlated node itself (pushed into the correlated RHS).
        self.check("MATCH (a:Person) WHERE a.id <= 4 OPTIONAL MATCH (a)-[:KNOWS]->(b:Person) "
                   "WHERE a.age >= 30 RETURN a.id, b.id ORDER BY a.id, b.id",
                   [[1, None], [2, 3], [3, 4], [4, None]])

    def test_node_local_guard_null(self):
        self.check("MATCH (a:Person) WHERE a.id IN [4, 5] OPTIONAL MATCH (a)-[:KNOWS]->(b:Person) "
                   "WHERE a.age > 0 RETURN a.id, b.id ORDER BY a.id",
                   [[4, None], [5, None]])

    def test_node_local_guard_keeps_duplicate_outer_rows(self):
        self.check("MATCH (a:Person)-[:LIKES]->(x:Person) WITH a, x "
                   "OPTIONAL MATCH (x)-[:KNOWS]->(y:Person) WHERE x.age > 35 "
                   "RETURN a.id, x.id, y.id ORDER BY a.id, x.id, y.id",
                   [[1, 3, 4], [2, 3, 4], [4, 1, None]])

    def test_node_local_guard_keeps_parallel_edges(self):
        self.check("MATCH (a:Person {id:1}) OPTIONAL MATCH (a)-[:KNOWS]->(b:Person) "
                   "WHERE a.age < 25 RETURN b.id ORDER BY b.id",
                   [[2], [3], [3]])

    def test_left_only_scalar_guard(self):
        # a is not bound by the OPTIONAL pattern: selection's ON-guard path.
        self.check("MATCH (a:Person)-[:LIKES]->(x:Person) "
                   "OPTIONAL MATCH (x)-[:KNOWS]->(y:Person) WHERE a.age < 25 "
                   "RETURN a.id, x.id, y.id ORDER BY a.id, x.id, y.id",
                   [[1, 3, 4], [2, 3, None], [4, 1, None]])

    def test_guard_mixing_inner_and_outer_values_is_rejected(self):
        # selection rejects a mixed outer/inner OPTIONAL predicate instead of
        # planning it with wrong NULL-extension semantics.
        for rewrite in (False, True):
            with self.assertRaisesRegex(Exception, "mixed outer/inner correlation"):
                self.execute("MATCH (a:Person)-[:LIKES]->(x:Person) "
                             "OPTIONAL MATCH (x)-[:KNOWS]->(y:Person) WHERE y.age > a.age "
                             "RETURN a.id, x.id, y.id", rewrite)

    def test_optional_count_with_guard(self):
        self.check("MATCH (a:Person {id:5}) RETURN a.age, a.age IS NULL", [[0, False]])
        self.check("MATCH (a:Person) OPTIONAL MATCH (a)-[:KNOWS]->(b:Person) "
                   "WHERE a.age <= 30 RETURN a.id, count(b) ORDER BY a.id",
                   [[1, 3], [2, 1], [3, 0], [4, 0], [5, 1]])
        # Exercise a genuinely NULL guard on a vertex with an outgoing edge.
        self.check("MATCH (a:Person) OPTIONAL MATCH (a)-[:KNOWS]->(b:Person) "
                   "WHERE (CASE WHEN a.id=5 THEN NULL ELSE a.age END) <= 30 "
                   "RETURN a.id, count(b) ORDER BY a.id",
                   [[1, 3], [2, 1], [3, 0], [4, 0], [5, 0]])

    def test_mandatory_match_filters_outer_input(self):
        self.check("MATCH (a:Person) WITH a MATCH (a)-[:KNOWS]->(b:Person) "
                   "WHERE a.age > 25 RETURN a.id, b.id ORDER BY a.id, b.id",
                   [[2, 3], [3, 4]])

    def test_exists_on_node_carried_by_with(self):
        self.check("MATCH (a:Person) WITH a WHERE EXISTS { MATCH (a)-[:LIKES]->(:Person) } "
                   "RETURN a.id ORDER BY a.id",
                   [[1], [2], [4]])


if __name__ == "__main__":
    unittest.main()
