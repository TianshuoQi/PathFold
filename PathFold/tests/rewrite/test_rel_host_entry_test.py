"""Entry test psi = I.cnt > 0 for FILL values read from an existing REL host.

Paper Sec. 4: when the index host is an existing edge and the query needs the
eliminated path to exist (mandatory MATCH), the rewritten filter is
theta' AND psi. Host edges whose eliminated path has no match carry the
default value and must not produce rows. OPTIONAL MATCH adds no psi, and a
relation derived by FILL (it holds only edges with matches) needs none.
"""
import gc
import os
import sys
import tempfile
import unittest

from neug.database import Database

SCHEMA = [
    "CREATE NODE TABLE Person(id INT64, age INT64, PRIMARY KEY(id))",
    "CREATE NODE TABLE Message(id INT64, PRIMARY KEY(id))",
    "CREATE NODE TABLE Tag(id INT64, w INT64, PRIMARY KEY(id))",
    "CREATE REL TABLE KNOWS(FROM Person TO Person)",
    "CREATE REL TABLE HAS_INTEREST(FROM Person TO Tag)",
    "CREATE REL TABLE HAS_CREATOR(FROM Message TO Person)",
]
DATA = (
    [f"CREATE (:Person {{id:{p}, age:{20 + p}}})" for p in range(1, 8)]
    + [f"CREATE (:Tag {{id:{t}, w:{t * 10}}})" for t in range(1, 4)]
    + [f"CREATE (:Message {{id:{m}}})" for m in range(1, 5)]
    + [f"MATCH (a:Person {{id:{a}}}), (b:Person {{id:{b}}}) CREATE (a)-[:KNOWS]->(b)"
       for a, b in [(1, 2), (2, 3), (3, 4), (1, 5), (5, 6), (2, 6), (4, 1), (6, 7), (7, 1)]]
    + [f"MATCH (a:Person {{id:{p}}}), (t:Tag {{id:{t}}}) CREATE (a)-[:HAS_INTEREST]->(t)"
       for p, t in [(1, 1), (1, 2), (2, 1), (3, 2), (3, 3), (4, 3), (5, 1), (6, 1), (6, 2)]]
    + [f"MATCH (m:Message {{id:{m}}}), (p:Person {{id:{p}}}) CREATE (m)-[:HAS_CREATOR]->(p)"
       for m, p in [(1, 1), (2, 1), (3, 3), (4, 6)]]
)
SHARED = ("MATCH (x:Person)-[:HAS_INTEREST]->(t:Tag)<-[:HAS_INTEREST]-(y:Person), "
          "(x)-[:KNOWS]->(y)")
QUERY = ("MATCH (x:Person)-[:KNOWS]->(y:Person), "
         "(x)-[:HAS_INTEREST]->(t:Tag)<-[:HAS_INTEREST]-(y) ")
# KNOWS edges with a shared interest: (1,2) tag 1, (1,5) tag 1, (2,6) tag 1,
# (3,4) tag 3, (5,6) tag 1. The others, e.g. (2,3) and (4,1), have none.
PAIRS = [[1, 2], [1, 5], [2, 6], [3, 4], [5, 6]]


class RelHostEntryTest(unittest.TestCase):
    def setUp(self):
        self.db_directory = tempfile.TemporaryDirectory(prefix="rel-host-entry-")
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
            return list(self.c.execute(f"// entry {self.serial} {rewrite}\n" + query))
        finally:
            if previous is None:
                os.environ.pop("NEUG_DISABLE_INDEX_REWRITE", None)
            else:
                os.environ["NEUG_DISABLE_INDEX_REWRITE"] = previous

    def compare(self, query, expected, hit):
        """Rows with rewriting off and on must equal `expected` (None: equal
        to the rewrite-off rows); `hit` (None: either) says whether a FILL
        substitution must happen."""
        baseline = self.execute(query)
        if expected is not None:
            self.assertEqual(baseline, expected)
        with tempfile.TemporaryFile() as log:
            saved = os.dup(2)
            failure = None
            try:
                os.dup2(log.fileno(), 2)
                rows = self.execute(query, True)
            except Exception as exc:  # report the engine log with the failure
                failure = exc
            finally:
                os.dup2(saved, 2)
                os.close(saved)
            log.seek(0)
            evidence = log.read().decode(errors="replace")
        if failure is not None:
            print(evidence[-3000:], file=sys.stderr)
            raise failure
        self.assertEqual(rows, baseline, evidence[-3000:])
        if hit is not None:
            self.assertEqual("Successfully applied" in evidence, hit, evidence[-3000:])

    def fill(self, *statements):
        for statement in statements:
            self.execute(statement)

    def test_count_on_existing_rel_host_requires_entry(self):
        self.fill("ALTER TABLE KNOWS ADD IF NOT EXISTS sharedTags INT64 DEFAULT 0",
                  f"FILL KNOWS(sharedTags) FROM ({SHARED} RETURN x.id, y.id, count(*))")
        self.compare(QUERY + "RETURN x.id, y.id, count(*) ORDER BY x.id, y.id",
                     [p + [1] for p in PAIRS], True)
        self.compare(QUERY + "RETURN x.id, count(*) ORDER BY x.id",
                     [[1, 2], [2, 1], [3, 1], [5, 1]], True)
        self.compare(QUERY + "WHERE x.age > 21 RETURN x.id, y.id, count(*) ORDER BY x.id, y.id",
                     [[2, 6, 1], [3, 4, 1], [5, 6, 1]], True)
        self.compare(QUERY + "RETURN x.id, y.id, count(t) ORDER BY x.id, y.id",
                     [p + [1] for p in PAIRS], True)
        self.compare(QUERY + "RETURN count(*)", [[5]], True)

    def test_sum_on_existing_rel_host_requires_entry(self):
        self.fill("ALTER TABLE KNOWS ADD IF NOT EXISTS sharedTags INT64 DEFAULT 0",
                  "ALTER TABLE KNOWS ADD IF NOT EXISTS sharedW INT64 DEFAULT 0",
                  f"FILL KNOWS(sharedTags, sharedW) FROM ({SHARED} "
                  "RETURN x.id, y.id, count(*), sum(t.w))")
        weights = [10, 10, 10, 30, 10]
        self.compare(QUERY + "RETURN x.id, y.id, count(*), sum(t.w) ORDER BY x.id, y.id",
                     [p + [1, w] for p, w in zip(PAIRS, weights)], True)
        self.compare(QUERY + "RETURN x.id, y.id, sum(t.w) ORDER BY x.id, y.id",
                     [p + [w] for p, w in zip(PAIRS, weights)], True)

    def test_sum_without_count_uses_row_count_state(self):
        self.fill("ALTER TABLE KNOWS ADD IF NOT EXISTS sharedW INT64 DEFAULT 0",
                  f"FILL KNOWS(sharedW) FROM ({SHARED} RETURN x.id, y.id, sum(t.w))")
        self.compare(QUERY + "RETURN x.id, y.id, sum(t.w) ORDER BY x.id, y.id",
                     [p + [w] for p, w in zip(PAIRS, [10, 10, 10, 30, 10])], True)

    def test_optional_match_keeps_hosts_without_entry(self):
        self.fill("ALTER TABLE KNOWS ADD IF NOT EXISTS sharedTags INT64 DEFAULT 0",
                  f"FILL KNOWS(sharedTags) FROM ({SHARED} RETURN x.id, y.id, count(*))")
        self.compare("MATCH (x:Person)-[:KNOWS]->(y:Person) OPTIONAL MATCH "
                     "(x)-[:HAS_INTEREST]->(t:Tag)<-[:HAS_INTEREST]-(y) "
                     "RETURN x.id, y.id, count(t) ORDER BY x.id, y.id", None, None)

    def test_derived_relation_group_needs_no_entry_test(self):
        # Two FILLs of one REL group, as LSQB q5_index: each has its own
        # row-count state, and a derived edge exists only where it matched.
        self.fill("CREATE REL TABLE CREATOR_INTEREST(FROM Message TO Tag, "
                  "FROM Person TO Tag, cnt INT64 DEFAULT 0)",
                  "FILL CREATOR_INTEREST_Message_Tag() FROM (MATCH (m:Message)-[:HAS_CREATOR]->"
                  "(p:Person)-[:HAS_INTEREST]->(t:Tag) RETURN m.id, t.id, count(*) AS cnt)",
                  "FILL CREATOR_INTEREST_Person_Tag() FROM (MATCH (q:Person)-[:KNOWS]->"
                  "(p:Person)-[:HAS_INTEREST]->(t:Tag) RETURN q.id, t.id, count(*) AS cnt)")
        self.compare("MATCH (m:Message)-[:HAS_CREATOR]->(p:Person)-[:HAS_INTEREST]->(t:Tag) "
                     "RETURN t.id, count(*) ORDER BY t.id", None, True)
        self.compare("MATCH (x)-[:HAS_CREATOR|:KNOWS]->(p:Person)-[:HAS_INTEREST]->(t:Tag) "
                     "RETURN count(*)", None, None)


if __name__ == "__main__":
    unittest.main()
