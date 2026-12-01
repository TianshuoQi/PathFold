"""Rewriter result regressions: queries whose rewritten results once differed.

Each case runs the query with rewriting off and on and requires equal rows;
`hit` additionally pins whether a FILL substitution happens.
"""
import gc
import os
import sys
import tempfile
import unittest

from neug.database import Database

SCHEMA = [
    "CREATE NODE TABLE Person(id INT64, age INT64, PRIMARY KEY(id))",
    "CREATE NODE TABLE Message(id INT64, len INT64, PRIMARY KEY(id))",
    "CREATE NODE TABLE Tag(id INT64, w INT64, PRIMARY KEY(id))",
    "CREATE REL TABLE HAS_CREATOR(FROM Message TO Person)",
    "CREATE REL TABLE KNOWS(FROM Person TO Person)",
    "CREATE REL TABLE HAS_INTEREST(FROM Person TO Tag)",
]
DATA = (
    [f"CREATE (:Person {{id:{p}, age:{20 + p}}})" for p in range(1, 8)]
    + [f"CREATE (:Tag {{id:{t}, w:{t * 10}}})" for t in range(1, 4)]
    + [f"CREATE (:Message {{id:{m}, len:{m * 3 % 17 + 1}}})" for m in range(1, 11)]
    # Persons 6 and 7 create no message.
    + [f"MATCH (m:Message {{id:{m}}}), (p:Person {{id:{m % 5 + 1}}}) "
       "CREATE (m)-[:HAS_CREATOR]->(p)" for m in range(1, 11)]
    + [f"MATCH (a:Person {{id:{a}}}), (b:Person {{id:{b}}}) CREATE (a)-[:KNOWS]->(b)"
       for a, b in [(1, 2), (2, 3), (3, 4), (1, 5), (5, 6), (2, 6), (4, 1), (6, 7), (7, 1)]]
    + [f"MATCH (a:Person {{id:{p}}}), (t:Tag {{id:{t}}}) CREATE (a)-[:HAS_INTEREST]->(t)"
       for p, t in [(1, 1), (1, 2), (2, 1), (3, 2), (3, 3), (4, 3), (5, 1), (6, 1), (6, 2)]]
)
CREATED = "MATCH (p:Person)<-[:HAS_CREATOR]-(m:Message)"
SHARED = ("MATCH (x:Person)-[:HAS_INTEREST]->(t:Tag)<-[:HAS_INTEREST]-(y:Person), "
          "(x)-[:KNOWS]->(y)")


class RewriterResultFixes(unittest.TestCase):
    def setUp(self):
        self.db_directory = tempfile.TemporaryDirectory(prefix="rewrite-fixes-")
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
            return list(self.c.execute(f"// fixes {self.serial} {rewrite}\n" + query))
        finally:
            if previous is None:
                os.environ.pop("NEUG_DISABLE_INDEX_REWRITE", None)
            else:
                os.environ["NEUG_DISABLE_INDEX_REWRITE"] = previous

    def compare(self, query, expected, hit):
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

    # A2: SUM over an OPTIONAL source with no row is NULL, not the stored 0.
    def test_optional_sum_of_empty_source_is_null(self):
        self.fill("ALTER TABLE Person ADD IF NOT EXISTS msgCnt INT64 DEFAULT 0",
                  "ALTER TABLE Person ADD IF NOT EXISTS msgLen INT64 DEFAULT 0",
                  f"FILL Person(msgCnt, msgLen) FROM ({CREATED} "
                  "RETURN p.id, count(m), sum(m.len))")
        query = ("MATCH (p:Person) OPTIONAL MATCH (p)<-[:HAS_CREATOR]-(m:Message) "
                 "RETURN p.id, sum(m.len) ORDER BY p.id")
        rows = self.execute(query)
        self.assertEqual([r[1] for r in rows[5:]], [None, None])
        self.compare(query, rows, True)
        self.compare("MATCH (p:Person) OPTIONAL MATCH (p)<-[:HAS_CREATOR]-(m:Message) "
                     "RETURN p.id, count(m), sum(m.len) ORDER BY p.id", None, True)

    # A3: a post-WITH filter on a FILL-backed aggregate must not read a
    # relationship the WITH projection dropped ("unordered_map::at").
    def test_with_filter_on_rel_host_count_reads_projected_column(self):
        self.fill("ALTER TABLE KNOWS ADD IF NOT EXISTS sharedTags INT64 DEFAULT 0",
                  f"FILL KNOWS(sharedTags) FROM ({SHARED} RETURN x.id, y.id, count(*))")
        prefix = ("MATCH (x:Person)-[:KNOWS]->(y:Person), "
                  "(x)-[:HAS_INTEREST]->(t:Tag)<-[:HAS_INTEREST]-(y) WITH x, y, count(*) AS v ")
        pairs = [[1, 2, 1], [1, 5, 1], [2, 6, 1], [3, 4, 1], [5, 6, 1]]
        self.compare(prefix + "WHERE v > 0 RETURN x.id, y.id, v ORDER BY x.id, y.id", pairs, True)
        self.compare(prefix + "WHERE v > 0 AND x.age > 21 RETURN x.id, y.id, v "
                     "ORDER BY x.id, y.id", pairs[2:], True)

    # A5: a value aggregate in a mandatory MATCH needs a source row count for
    # the entry test (hidden state, or a public COUNT of a pattern variable);
    # a FILL with neither is declined at validation instead of keeping hosts
    # without source rows. Current FILL registration always stores the hidden
    # state, so these cases pin the results of the WITH-chain (workload) route.
    def test_value_aggregate_entry_test_uses_public_count(self):
        self.fill("ALTER TABLE Person ADD IF NOT EXISTS wCnt INT64 DEFAULT 0",
                  "ALTER TABLE Person ADD IF NOT EXISTS wMin INT64 DEFAULT 0",
                  "FILL Person(wCnt, wMin) FROM (MATCH (p:Person) WITH p "
                  "MATCH (p)<-[:HAS_CREATOR]-(m:Message) RETURN p.id, count(m), min(m.len))")
        self.compare(f"{CREATED} RETURN p.id, min(m.len) ORDER BY p.id", None, None)
        self.compare(f"{CREATED} RETURN min(m.len)", None, None)

    def test_workload_route_value_aggregates_keep_entry_test(self):
        self.fill("ALTER TABLE Person ADD IF NOT EXISTS wSum INT64 DEFAULT 0",
                  "FILL Person(wSum) FROM (MATCH (p:Person) WITH p "
                  "MATCH (p)<-[:HAS_CREATOR]-(m:Message) RETURN p.id, sum(m.len))",
                  "ALTER TABLE KNOWS ADD IF NOT EXISTS wShared INT64 DEFAULT 0",
                  "FILL KNOWS(wShared) FROM (MATCH (x:Person)-[:KNOWS]->(y:Person) WITH x, y "
                  "MATCH (x)-[:HAS_INTEREST]->(t:Tag)<-[:HAS_INTEREST]-(y) "
                  "RETURN x.id, y.id, sum(t.w))")
        self.compare(f"{CREATED} RETURN p.id, sum(m.len) ORDER BY p.id", None, True)
        self.compare("MATCH (x:Person)-[:KNOWS]->(y:Person), "
                     "(x)-[:HAS_INTEREST]->(t:Tag)<-[:HAS_INTEREST]-(y) "
                     "RETURN x.id, y.id, sum(t.w) ORDER BY x.id, y.id",
                     [[1, 2, 10], [1, 5, 10], [2, 6, 10], [3, 4, 30], [5, 6, 10]], True)


if __name__ == "__main__":
    unittest.main()
