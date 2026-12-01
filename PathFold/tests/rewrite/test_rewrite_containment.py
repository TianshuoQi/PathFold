"""A failing FILL index rewrite must not fail the query (audit A4).

The fault hook NEUG_TEST_FAIL_INDEX_REWRITE makes RewriterV4 throw after it has
already modified the bound statement. The query must then return the rows of
the unrewritten query; the failed attempt's rewrite count is discarded and the
contained compile is not cached, so the same text runs rewritten once the
failure is gone. Run with DEBUG=ON GLOG_v=1 (the counters are logged at v=1).
"""
import gc
import os
import re
import sys
import tempfile
import unittest

from neug.database import Database

SCHEMA = [
    "CREATE NODE TABLE Person(id INT64, age INT64, PRIMARY KEY(id))",
    "CREATE NODE TABLE Tag(id INT64, PRIMARY KEY(id))",
    "CREATE REL TABLE KNOWS(FROM Person TO Person)",
    "CREATE REL TABLE HAS_INTEREST(FROM Person TO Tag)",
]
DATA = (
    [f"CREATE (:Person {{id:{p}, age:{20 + p}}})" for p in range(1, 8)]
    + [f"CREATE (:Tag {{id:{t}}})" for t in range(1, 4)]
    + [f"MATCH (a:Person {{id:{a}}}), (b:Person {{id:{b}}}) CREATE (a)-[:KNOWS]->(b)"
       for a, b in [(1, 2), (2, 3), (3, 4), (1, 5), (5, 6), (2, 6), (4, 1), (6, 7), (7, 1)]]
    + [f"MATCH (a:Person {{id:{p}}}), (t:Tag {{id:{t}}}) CREATE (a)-[:HAS_INTEREST]->(t)"
       for p, t in [(1, 1), (1, 2), (2, 1), (3, 2), (3, 3), (4, 3), (5, 1), (6, 1), (6, 2)]]
)
SHARED = ("MATCH (x:Person)-[:HAS_INTEREST]->(t:Tag)<-[:HAS_INTEREST]-(y:Person), "
          "(x)-[:KNOWS]->(y)")
QUERY = ("MATCH (x:Person)-[:KNOWS]->(y:Person), "
         "(x)-[:HAS_INTEREST]->(t:Tag)<-[:HAS_INTEREST]-(y) "
         "RETURN x.id, y.id, count(*) ORDER BY x.id, y.id")
PARAM_QUERY = ("MATCH (x:Person)-[:KNOWS]->(y:Person), "
               "(x)-[:HAS_INTEREST]->(t:Tag)<-[:HAS_INTEREST]-(y) "
               "WHERE x.age > $age RETURN x.id, y.id, count(*) ORDER BY x.id, y.id")
EXPECTED = [[1, 2, 1], [1, 5, 1], [2, 6, 1], [3, 4, 1], [5, 6, 1]]
CONTAINED = re.compile(r"FILL_REWRITE_CONTAINED where=(\w+) contained_failures=(\d+) "
                       r"committed_at_start=(\d+) committed_discarded=(\d+)")
RETRY = re.compile(r"FILL_REWRITE_RETRY committed_after_retry=(\d+)")
HOOK = "NEUG_TEST_FAIL_INDEX_REWRITE"


class RewriteContainmentTest(unittest.TestCase):
    def setUp(self):
        self.db_directory = tempfile.TemporaryDirectory(prefix="rewrite-containment-")
        self.db = Database(db_path=self.db_directory.name, mode="w",
                           max_thread_num=1, checkpoint_on_close=False)
        self.c = self.db.connect()
        self.serial = 0
        os.environ.pop(HOOK, None)
        os.environ.pop("NEUG_INDEX_REWRITE_SEARCH_MODE", None)
        for statement in SCHEMA + DATA + [
                "ALTER TABLE KNOWS ADD IF NOT EXISTS sharedTags INT64 DEFAULT 0",
                f"FILL KNOWS(sharedTags) FROM ({SHARED} RETURN x.id, y.id, count(*))"]:
            self.run_query(statement, rewrite=False)

    def tearDown(self):
        os.environ.pop(HOOK, None)
        os.environ.pop("NEUG_INDEX_REWRITE_SEARCH_MODE", None)
        self.c.close()
        self.db._connections.clear()
        self.c = None
        gc.collect()
        self.db.close()
        self.db_directory.cleanup()

    def run_query(self, query, rewrite=True, hook=False, text=None, parameters=None,
                  env=None):
        """Returns (rows, engine log). `text` fixes the query text (default: a
        fresh comment prefix, so no plan-cache entry is shared)."""
        self.serial += 1
        if text is None:
            text = f"// containment {self.serial}\n" + query
        saved_env = {k: os.environ.get(k) for k in ["NEUG_DISABLE_INDEX_REWRITE", HOOK, *(env or {})]}
        os.environ["NEUG_DISABLE_INDEX_REWRITE"] = "0" if rewrite else "1"
        if hook:
            os.environ[HOOK] = "1"
        else:
            os.environ.pop(HOOK, None)
        for key, value in (env or {}).items():
            os.environ[key] = value
        with tempfile.TemporaryFile() as log:
            saved = os.dup(2)
            failure, rows = None, None
            try:
                os.dup2(log.fileno(), 2)
                rows = list(self.c.execute(text, parameters=parameters) if parameters
                            else self.c.execute(text))
            except Exception as exc:
                failure = exc
            finally:
                os.dup2(saved, 2)
                os.close(saved)
                for key, value in saved_env.items():
                    if value is None:
                        os.environ.pop(key, None)
                    else:
                        os.environ[key] = value
            log.seek(0)
            evidence = log.read().decode(errors="replace")
        if failure is not None:
            failure.evidence = evidence
            raise failure
        return rows, evidence

    def contained(self, log):
        """(where, contained_failures, committed_at_start, committed_discarded)."""
        return [(m.group(1), *map(int, m.group(2, 3, 4))) for m in CONTAINED.finditer(log)]

    def test_failed_rewrite_runs_unrewritten_and_is_not_cached(self):
        baseline, _ = self.run_query(QUERY, rewrite=False)
        self.assertEqual(baseline, EXPECTED)
        text = "// containment fixed text\n" + QUERY
        # (a) the hook fails the rewrite after it changed the statement
        rows, log = self.run_query(QUERY, hook=True, text=text)
        self.assertEqual(rows, baseline, log[-3000:])
        events = self.contained(log)
        self.assertEqual(len(events), 1, log[-3000:])
        where, failures_a, at_start, discarded = events[0]
        self.assertEqual(where, "prepare")
        self.assertGreaterEqual(discarded, 1, "the failure must follow a committed rewrite")
        retry = [int(v) for v in RETRY.findall(log)]
        self.assertEqual(retry, [at_start], "committedIndexRewrites must be unchanged")
        self.assertIn("FILL index rewrite failed", log)
        # a second contained failure raises the counter by exactly one
        _, log2 = self.run_query(QUERY, hook=True)
        self.assertEqual([e[1] for e in self.contained(log2)], [failures_a + 1], log2[-3000:])
        # (b) the same text without the hook is rewritten, not served from cache
        rows, log = self.run_query(QUERY, text=text)
        self.assertEqual(rows, baseline, log[-3000:])
        self.assertIn("Successfully applied", log, log[-3000:])
        self.assertEqual(self.contained(log), [])

    def test_parameterized_read(self):
        # (c) the parameterized read path, including literal specialization
        text = "// containment parameterized\n" + PARAM_QUERY
        baseline, _ = self.run_query(PARAM_QUERY, rewrite=False, parameters={"age": 21})
        rows, log = self.run_query(PARAM_QUERY, hook=True, text=text, parameters={"age": 21})
        self.assertEqual(rows, baseline, log[-3000:])
        self.assertTrue(self.contained(log), log[-3000:])
        rows, log = self.run_query(PARAM_QUERY, text=text, parameters={"age": 21})
        self.assertEqual(rows, baseline, log[-3000:])
        self.assertIn("Successfully applied", log, log[-3000:])
        self.assertEqual(self.contained(log), [])

    def test_binder_errors_still_fail(self):
        # (d) a genuine binder error is not contained
        with self.assertRaises(Exception) as caught:
            self.run_query("MATCH (x:Person) RETURN x.noSuchProperty", hook=True)
        self.assertEqual(self.contained(getattr(caught.exception, "evidence", "")), [])

    def test_search_mode_keeps_the_unrewritten_fallback(self):
        baseline, _ = self.run_query(QUERY, rewrite=False)
        rows, log = self.run_query(QUERY, hook=True,
                                   env={"NEUG_INDEX_REWRITE_SEARCH_MODE": "search"})
        self.assertEqual(rows, baseline, log[-3000:])
        self.assertTrue(self.contained(log), log[-3000:])


if __name__ == "__main__":
    unittest.main()
