"""A new relationship carrier needs a schema-proven linear pivot."""

import gc
import os
import tempfile
import unittest
from unittest.mock import patch

from neug.database import Database


class LinearFillPivot(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory(prefix="linear-fill-pivot-")
        self.db = Database(db_path=self.directory.name, mode="w",
                           max_thread_num=1, checkpoint_on_close=False)
        self.conn = self.db.connect()
        for sql in (
            "CREATE NODE TABLE A(id INT64, PRIMARY KEY(id))",
            "CREATE NODE TABLE B(id INT64, PRIMARY KEY(id))",
            "CREATE NODE TABLE C(id INT64, PRIMARY KEY(id))",
            "CREATE REL TABLE R(FROM A TO B)",
            "CREATE REL TABLE S(FROM B TO C)",
            "CREATE REL TABLE S_FUNCTIONAL(FROM B TO C, MANY_ONE)",
            "CREATE REL TABLE UNBOUNDED(FROM A TO C)",
            "CREATE REL TABLE BOUNDED(FROM A TO C)",
            "CREATE REL TABLE BOUNDED_TARGET(FROM A TO C, MANY_ONE)",
            "CREATE (:A{id:1}),(:B{id:1}),(:C{id:1})",
            "MATCH (a:A),(b:B),(c:C) CREATE (a)-[:R]->(b),"
            "(b)-[:S]->(c),(b)-[:S_FUNCTIONAL]->(c)",
        ):
            list(self.conn.execute(sql))

    def tearDown(self):
        self.conn.close()
        self.db._connections.clear()
        gc.collect()
        self.db.close()
        self.directory.cleanup()

    def test_reports_two_independent_fanouts(self):
        with tempfile.TemporaryFile() as log:
            saved = os.dup(2)
            try:
                os.dup2(log.fileno(), 2)
                list(self.conn.execute(
                    "FILL UNBOUNDED() FROM (MATCH (a:A)-[:R]->(b:B)-[:S]->(c:C) "
                    "RETURN a.id,c.id)"))
            finally:
                os.dup2(saved, 2)
                os.close(saved)
            log.seek(0)
            self.assertIn("no schema-proven linear pivot",
                          log.read().decode(errors="replace"))

    def test_strict_mode_rejects_before_materialization(self):
        with patch.dict(os.environ, NEUG_REQUIRE_LINEAR_FILL="1"):
            with self.assertRaisesRegex(Exception, "no schema-proven linear pivot"):
                list(self.conn.execute(
                    "FILL UNBOUNDED() FROM (MATCH (a:A)-[:R]->(b:B)-[:S]->(c:C) "
                    "RETURN a.id,c.id)"))
            self.assertEqual(list(self.conn.execute(
                "MATCH ()-[:UNBOUNDED]->() RETURN count(*)")), [[0]])
            list(self.conn.execute(
                "FILL UNBOUNDED() FROM (MATCH (a:A)-[:R]->(b:B)-[:S_FUNCTIONAL]->(c:C) "
                "RETURN a.id,c.id)"))

    def test_strict_mode_distinguishes_terminals_from_intermediate_parents(self):
        list(self.conn.execute("CREATE REL TABLE NEXT(FROM B TO B, MANY_ONE)"))
        list(self.conn.execute("CREATE REL TABLE ALL_PARENTS(FROM B TO B)"))
        with patch.dict(os.environ, NEUG_REQUIRE_LINEAR_FILL="1"):
            with self.assertRaisesRegex(Exception, "no schema-proven linear pivot"):
                list(self.conn.execute(
                    "FILL ALL_PARENTS() FROM (MATCH (b:B)-[:NEXT*0..4294967295]->(p:B) "
                    "RETURN DISTINCT b.id,p.id)"))
            list(self.conn.execute(
                "FILL BOUNDED() FROM (MATCH (a:A)-[:R]->(b:B)"
                "-[:S_FUNCTIONAL*1..3]->(c:C) RETURN DISTINCT a.id,c.id)"))
            self.assertEqual(list(self.conn.execute(
                "MATCH (a:A)-[:BOUNDED]->(c:C) RETURN a.id,c.id")), [[1, 1]])

    def test_edge_pivot_with_functional_suffix(self):
        list(self.conn.execute(
            "FILL BOUNDED() FROM (MATCH (a:A)-[:R]->(b:B)-[:S_FUNCTIONAL]->(c:C) "
            "RETURN a.id,c.id)"))
        self.assertEqual(
            list(self.conn.execute("MATCH (a:A)-[:BOUNDED]->(c:C) RETURN a.id,c.id")),
            [[1, 1]])

    def test_target_schema_can_supply_the_linear_bound(self):
        list(self.conn.execute(
            "FILL BOUNDED_TARGET() FROM (MATCH (a:A)-[:R]->(b:B)-[:S]->(c:C) "
            "RETURN a.id,c.id)"))
        self.assertEqual(
            list(self.conn.execute(
                "MATCH (a:A)-[:BOUNDED_TARGET]->(c:C) RETURN a.id,c.id")),
            [[1, 1]])

    def test_recursive_group_preserves_legacy_multi_endpoint_targets(self):
        for sql in (
            "CREATE REL TABLE PARENT(FROM B TO B, FROM B TO C)",
            "CREATE REL TABLE R_NO_BOUND(FROM B TO C)",
            "CREATE REL TABLE R_REVERSE(FROM B TO C, ONE_MANY)",
            "MATCH (b:B{id:1}),(c:C{id:1}) CREATE (b)-[:PARENT]->(c)",
        ):
            list(self.conn.execute(sql))
        source = ("MATCH (b:B)-[:PARENT*0..4294967295]->(c:C) "
                  "RETURN DISTINCT b.id,c.id")
        list(self.conn.execute("CREATE (:C{id:2})"))
        list(self.conn.execute(
            "MATCH (b:B{id:1}),(c:C{id:2}) CREATE (b)-[:PARENT]->(c)"))
        for target in ("R_NO_BOUND", "R_REVERSE"):
            list(self.conn.execute(f"FILL {target}() FROM ({source})"))
            self.assertEqual(sorted(self.conn.execute(
                f"MATCH (b:B)-[:{target}]->(c:C) RETURN b.id,c.id")),
                [[1, 1], [1, 2]])


if __name__ == "__main__":
    unittest.main()
