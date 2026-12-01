"""Index rewriting follows the paper's Algorithm 1 (gap item 19).

Within a stage, rewriting continues while some index has an applicable
embedding, and each step uses the one with the longest index path:
- two embeddings that share an edge: the longer index wins;
- two disjoint Type-A indexes in one MATCH: both are used;
- a pre-pass route and the per-MATCH route compete on the same edges: the
  longer index wins whichever route serves it.
Ties between equal lengths keep the legacy order (index names). A value index
after a count index on another region of the same key needs the rule
SUM(A * Z) = SUM(Z * I.sum_A) (paper Sec. 7, extension 2), where Z reads only
variables the rewrite keeps; it also serves that extension on its own.
Every rewritten query must return the rows of the unrewritten one. The
NEUG_TEST_CHECK_REWRITE_DECLINE hook makes a route that declines but changed
the statement fail. Run with DEBUG=ON GLOG_v=1.
"""
import gc
import os
import re
import tempfile
import unittest
from unittest.mock import patch

from neug.database import Database

CHECK = "NEUG_TEST_CHECK_REWRITE_DECLINE"
RETAINED_FACTOR = "Applied SUM retained-factor rule"
APPLIED = re.compile(r"Successfully applied [^:\n]*index[^:\n]*: (\S+)")
SCHEMA = [
    "CREATE NODE TABLE A(id INT64, PRIMARY KEY(id))",
    "CREATE NODE TABLE B(id INT64, PRIMARY KEY(id))",
    "CREATE NODE TABLE C(id INT64, PRIMARY KEY(id))",
    "CREATE NODE TABLE Person(id INT64, age INT64, PRIMARY KEY(id))",
    "CREATE NODE TABLE Tag(id INT64, PRIMARY KEY(id))",
    # LSQB Q3's shape; declare the functional directions used by the
    # shared-endpoint key proof.
    "CREATE NODE TABLE Resident(id INT64, PRIMARY KEY(id))",
    "CREATE NODE TABLE City(id INT64, PRIMARY KEY(id))",
    "CREATE NODE TABLE Country(id INT64, PRIMARY KEY(id))",
    "CREATE REL TABLE R1(FROM A TO B)",
    "CREATE REL TABLE R2(FROM B TO C)",
    "CREATE REL TABLE KNOWS(FROM Person TO Person)",
    "CREATE REL TABLE HAS_INTEREST(FROM Person TO Tag)",
    "CREATE REL TABLE Resident_isLocatedIn_City(FROM Resident TO City, MANY_ONE)",
    "CREATE REL TABLE City_isPartOf_Country(FROM City TO Country, MANY_ONE)",
]
DATA = (
    [f"CREATE (:A {{id:{i}}})" for i in range(1, 5)]
    + [f"CREATE (:B {{id:{i}}})" for i in range(1, 5)]
    + [f"CREATE (:C {{id:{i}}})" for i in range(1, 6)]
    + [f"MATCH (a:A {{id:{a}}}), (b:B {{id:{b}}}) CREATE (a)-[:R1]->(b)"
       for a, b in [(1, 1), (1, 2), (2, 2), (3, 3), (3, 1), (4, 4)]]
    + [f"MATCH (b:B {{id:{b}}}), (c:C {{id:{c}}}) CREATE (b)-[:R2]->(c)"
       for b, c in [(1, 1), (1, 2), (2, 3), (3, 4), (3, 5), (3, 1)]]
    + [f"CREATE (:Person {{id:{p}, age:{17 + 3 * p}}})" for p in range(1, 8)]
    + [f"CREATE (:Tag {{id:{t}}})" for t in range(1, 4)]
    + [f"MATCH (a:Person {{id:{a}}}), (b:Person {{id:{b}}}) CREATE (a)-[:KNOWS]->(b)"
       for a, b in [(1, 2), (2, 3), (3, 4), (1, 5), (5, 6), (2, 6), (4, 1), (6, 7), (1, 7)]]
    + [f"MATCH (a:Person {{id:{p}}}), (t:Tag {{id:{t}}}) CREATE (a)-[:HAS_INTEREST]->(t)"
       for p, t in [(1, 1), (1, 2), (2, 1), (3, 2), (3, 3), (4, 3), (6, 1), (6, 2), (7, 3)]]
    + [f"CREATE (:Resident {{id:{r}}})" for r in range(1, 8)]
    + [f"CREATE (:City {{id:{c}}})" for c in range(1, 6)]
    + [f"CREATE (:Country {{id:{k}}})" for k in range(1, 4)]
    # one city per resident (resident 7 has none), one country per city
    + [f"MATCH (r:Resident {{id:{r}}}), (c:City {{id:{c}}}) "
       f"CREATE (r)-[:Resident_isLocatedIn_City]->(c)"
       for r, c in [(1, 1), (2, 1), (3, 2), (4, 3), (5, 4), (6, 5)]]
    + [f"MATCH (c:City {{id:{c}}}), (k:Country {{id:{k}}}) "
       f"CREATE (c)-[:City_isPartOf_Country]->(k)"
       for c, k in [(1, 1), (2, 1), (3, 2), (4, 2)]]
)
PATH2 = "MATCH (a:A)-[:R1]->(b:B)-[:R2]->(c:C) "
FILLS = [
    # two indexes on the same path: lengths 2 and 1, sharing R2
    ("A", "pathCount2", f"{PATH2}RETURN a.id, count(*)"),
    ("B", "stepCount1", "MATCH (b:B)-[:R2]->(c:C) RETURN b.id, count(*)"),
    # disjoint Type-A indexes keyed on the same Person
    ("Person", "knowsCount", "MATCH (x:Person)-[:KNOWS]->(y:Person) RETURN x.id, count(*)"),
    ("Person", "knowsAgeSum", "MATCH (x:Person)-[:KNOWS]->(y:Person) RETURN x.id, sum(y.age)"),
    # the same SUM under a name ordered before interestCount: SUM goes first
    ("Person", "ageSumKnows", "MATCH (x:Person)-[:KNOWS]->(y:Person) RETURN x.id, sum(y.age)"),
    ("Person", "knowsAgeMin", "MATCH (x:Person)-[:KNOWS]->(y:Person) RETURN x.id, min(y.age)"),
    ("Person", "interestCount",
     "MATCH (x:Person)-[:HAS_INTEREST]->(t:Tag) RETURN x.id, count(*)"),
    # a pre-pass index (shared endpoint key, length 2) and a per-MATCH
    # Type-A index (length 4) over the same edges
    ("Resident", "countryId",
     "MATCH (r:Resident)-[:Resident_isLocatedIn_City]->(:City)-[:City_isPartOf_Country]->"
     "(k:Country) RETURN r.id, k.id"),
    ("Resident", "compatriots",
     "MATCH (r:Resident)-[:Resident_isLocatedIn_City]->(:City)-[:City_isPartOf_Country]->"
     "(k:Country)<-[:City_isPartOf_Country]-(:City)<-[:Resident_isLocatedIn_City]-(s:Resident) "
     "RETURN r.id, count(*)"),
]
SAME_COUNTRY = ("MATCH (r:Resident)-[:Resident_isLocatedIn_City]->(c1:City)"
                "-[:City_isPartOf_Country]->(k:Country), "
                "(s:Resident)-[:Resident_isLocatedIn_City]->(c2:City)"
                "-[:City_isPartOf_Country]->(k) ")
TWO_REGIONS = "MATCH (x:Person)-[:KNOWS]->(y:Person), (x)-[:HAS_INTEREST]->(t:Tag) "


class Algorithm1Test(unittest.TestCase):
    def setUp(self):
        # The longest-first assertions describe the default greedy route.
        mode = patch.dict(os.environ)
        mode.start()
        self.addCleanup(mode.stop)
        os.environ.pop("NEUG_INDEX_REWRITE_SEARCH_MODE", None)
        self.db_directory = tempfile.TemporaryDirectory(prefix="rewrite-algorithm1-")
        self.db = Database(db_path=self.db_directory.name, mode="w",
                           max_thread_num=1, checkpoint_on_close=False)
        self.c = self.db.connect()
        self.serial = 0
        for statement in SCHEMA + DATA:
            self.run_query(statement, rewrite=False)

    def fill(self, *columns):
        """Create only the FILL indexes a test names, so no other index can
        serve its query (FILLs also keep hidden row-count states)."""
        for table, column, source in FILLS:
            if column not in columns:
                continue
            self.run_query(f"ALTER TABLE {table} ADD IF NOT EXISTS {column} INT64 DEFAULT 0",
                           rewrite=False)
            self.run_query(f"FILL {table}({column}) FROM ({source})", rewrite=False)

    def tearDown(self):
        self.c.close()
        self.db._connections.clear()
        self.c = None
        gc.collect()
        self.db.close()
        self.db_directory.cleanup()

    def run_query(self, query, rewrite=True):
        """(rows, engine log). Each call gets a fresh plan-cache key."""
        self.serial += 1
        text = f"// algorithm1 {self.serial}\n" + query
        env = {"NEUG_DISABLE_INDEX_REWRITE": "0" if rewrite else "1",
               CHECK: "1"}
        saved_env = {k: os.environ.get(k) for k in env}
        os.environ.update(env)
        with tempfile.TemporaryFile() as log:
            saved = os.dup(2)
            try:
                os.dup2(log.fileno(), 2)
                rows = list(self.c.execute(text))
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
        self.assertNotIn("FILL_ROUTE_DECLINE_CHANGED", evidence, evidence[-3000:])
        self.assertNotIn("FILL_REWRITE_CONTAINED", evidence, evidence[-3000:])
        return rows, evidence

    def rewritten(self, query):
        """Rows equal the unrewritten query's; returns the FILL columns read."""
        baseline, _ = self.run_query(query, rewrite=False)
        rows, log = self.run_query(query)
        self.assertEqual(rows, baseline, log[-3000:])
        columns = set()
        for name in APPLIED.findall(log):
            columns |= {column for _, column, _ in FILLS if f"_{column}_" in name + "_"}
        return columns, log

    def test_longest_index_wins_on_shared_edge(self):
        self.fill("pathCount2", "stepCount1")
        columns, log = self.rewritten(PATH2 + "RETURN a.id, count(*) ORDER BY a.id")
        self.assertEqual(columns, {"pathCount2"}, log[-3000:])

    def test_shorter_index_applies_where_the_longer_does_not_embed(self):
        self.fill("pathCount2", "stepCount1")
        columns, log = self.rewritten(
            "MATCH (b:B)-[:R2]->(c:C) RETURN b.id, count(*) ORDER BY b.id")
        self.assertEqual(columns, {"stepCount1"}, log[-3000:])

    def test_two_disjoint_count_indexes(self):
        self.fill("knowsCount", "interestCount")
        columns, log = self.rewritten(TWO_REGIONS + "RETURN x.id, count(*) ORDER BY x.id")
        self.assertEqual(columns, {"knowsCount", "interestCount"}, log[-3000:])

    def test_two_disjoint_indexes_sum_times_count(self):
        # interestCount sorts first, leaves SUM(y.age * x.interestCount), and
        # the SUM index then folds it by the retained-factor rule
        self.fill("knowsAgeSum", "interestCount")
        columns, log = self.rewritten(TWO_REGIONS + "RETURN x.id, sum(y.age) ORDER BY x.id")
        self.assertEqual(columns, {"knowsAgeSum", "interestCount"}, log[-3000:])
        self.assertIn(RETAINED_FACTOR, log, log[-3000:])

    def test_two_disjoint_indexes_sum_first_times_count(self):
        # ageSumKnows sorts first; interestCount then weights the stored SUM
        self.fill("ageSumKnows", "interestCount")
        columns, log = self.rewritten(TWO_REGIONS + "RETURN x.id, sum(y.age) ORDER BY x.id")
        self.assertEqual(columns, {"ageSumKnows", "interestCount"}, log[-3000:])
        self.assertNotIn(RETAINED_FACTOR, log, log[-3000:])

    def test_retained_factor_on_the_key(self):
        # paper Sec. 7 (2): sum(A * Z) with Z on the key, one SUM index only
        self.fill("knowsAgeSum")
        columns, log = self.rewritten(
            "MATCH (x:Person)-[:KNOWS]->(y:Person) RETURN x.id, sum(y.age * x.age) ORDER BY x.id")
        self.assertEqual(columns, {"knowsAgeSum"}, log[-3000:])
        self.assertIn(RETAINED_FACTOR, log, log[-3000:])

    def test_retained_factor_on_a_non_key_vertex(self):
        # t stays after the rewrite, so t.id is fixed within each residual
        # row; interestCount cannot remove t, whose id the SUM reads
        self.fill("knowsAgeSum", "interestCount")
        columns, log = self.rewritten(TWO_REGIONS + "RETURN x.id, sum(y.age * t.id) ORDER BY x.id")
        self.assertEqual(columns, {"knowsAgeSum"}, log[-3000:])
        self.assertIn(RETAINED_FACTOR, log, log[-3000:])

    def test_retained_factor_multi_factor_product(self):
        self.fill("knowsAgeSum")
        for product in ("y.age * x.age * t.id", "x.age * (t.id * y.age)", "t.id * x.age * y.age"):
            columns, log = self.rewritten(
                TWO_REGIONS + f"RETURN x.id, sum({product}) ORDER BY x.id")
            self.assertEqual(columns, {"knowsAgeSum"}, product + "\n" + log[-3000:])
            self.assertIn(RETAINED_FACTOR, log, log[-3000:])

    def test_retained_factor_declines_on_a_private_vertex(self):
        # SUM(y.age * y.id): y.id reads the private y, and the stored
        # SUM(y.age) cannot give the product
        self.fill("knowsAgeSum")
        columns, log = self.rewritten(
            "MATCH (x:Person)-[:KNOWS]->(y:Person) RETURN x.id, sum(y.age * y.id) ORDER BY x.id")
        self.assertEqual(columns, set(), log[-3000:])
        self.assertNotIn(RETAINED_FACTOR, log, log[-3000:])

    def test_retained_factor_declines_on_values_carried_through_with(self):
        # Z reads a graph variable or an alias bound in an earlier part
        self.fill("knowsAgeSum")
        for carried, factor in (("t", "t.id"), ("t.id AS tid", "tid")):
            columns, log = self.rewritten(
                f"MATCH (x:Person)-[:HAS_INTEREST]->(t:Tag) WITH x, {carried} "
                f"MATCH (x)-[:KNOWS]->(y:Person) RETURN x.id, sum(y.age * {factor}) ORDER BY x.id")
            self.assertEqual(columns, set(), factor + "\n" + log[-3000:])
            self.assertNotIn(RETAINED_FACTOR, log, log[-3000:])

    def test_two_disjoint_indexes_min_under_count(self):
        self.fill("knowsAgeMin", "interestCount")
        columns, log = self.rewritten(TWO_REGIONS + "RETURN x.id, min(y.age) ORDER BY x.id")
        self.assertEqual(columns, {"knowsAgeMin", "interestCount"}, log[-3000:])

    def test_pre_pass_index_applies_alone(self):
        self.fill("countryId")
        columns, log = self.rewritten(SAME_COUNTRY + "RETURN r.id, count(*) ORDER BY r.id")
        self.assertEqual(columns, {"countryId"}, log[-3000:])

    def test_schema_multiplicity_proves_shared_endpoint_without_ldbc_assumption(self):
        self.run_query("CREATE REL TABLE LocalHome(FROM Resident TO City,MANY_ONE)", rewrite=False)
        self.run_query("CREATE REL TABLE ParentCountry(FROM City TO Country,MANY_ONE)", rewrite=False)
        for resident, city in [(1, 1), (2, 1), (3, 2), (4, 3), (5, 4), (6, 5)]:
            self.run_query(
                f"MATCH (r:Resident {{id:{resident}}}), (c:City {{id:{city}}}) "
                "CREATE (r)-[:LocalHome]->(c)", rewrite=False)
        for city, country in [(1, 1), (2, 1), (3, 2), (4, 2)]:
            self.run_query(
                f"MATCH (c:City {{id:{city}}}), (k:Country {{id:{country}}}) "
                "CREATE (c)-[:ParentCountry]->(k)", rewrite=False)
        self.run_query("ALTER TABLE Resident ADD schemaCountryId INT64 DEFAULT 0", rewrite=False)
        self.run_query(
            "FILL Resident(schemaCountryId) FROM ("
            "MATCH (r:Resident)-[:LocalHome]->(:City)-[:ParentCountry]->(k:Country) "
            "RETURN r.id, k.id)", rewrite=False)
        query = ("MATCH (r:Resident)-[:LocalHome]->(:City)-[:ParentCountry]->(k:Country), "
                 "(s:Resident)-[:LocalHome]->(:City)-[:ParentCountry]->(k) "
                 "RETURN r.id, count(*) ORDER BY r.id")
        previous = os.environ.get("NEUG_ASSUME_LDBC_CARDINALITY")
        os.environ["NEUG_ASSUME_LDBC_CARDINALITY"] = "0"
        try:
            baseline, _ = self.run_query(query, rewrite=False)
            rewritten, log = self.run_query(query)
        finally:
            if previous is None:
                os.environ.pop("NEUG_ASSUME_LDBC_CARDINALITY", None)
            else:
                os.environ["NEUG_ASSUME_LDBC_CARDINALITY"] = previous
        self.assertEqual(rewritten, baseline, log[-3000:])
        self.assertTrue(any("schemaCountryId" in name for name in APPLIED.findall(log)),
                        log[-3000:])

    def test_search_explores_prepass_and_per_match_choices(self):
        self.fill("countryId", "compatriots")
        query = SAME_COUNTRY + "RETURN r.id, count(*) ORDER BY r.id"
        baseline, _ = self.run_query(query, rewrite=False)
        with patch.dict(os.environ, {"NEUG_INDEX_REWRITE_SEARCH_MODE": "search"}):
            rows, evidence = self.run_query(query)
        self.assertEqual(rows, baseline)
        # Search logs every attempted route, including alternatives it discards.
        attempts = APPLIED.findall(evidence)
        for column in ("countryId", "compatriots"):
            self.assertTrue(any(f"_{column}_" in name for name in attempts), evidence[-3000:])

    def test_longer_per_match_index_beats_pre_pass(self):
        self.fill("countryId", "compatriots")
        columns, log = self.rewritten(SAME_COUNTRY + "RETURN r.id, count(*) ORDER BY r.id")
        self.assertEqual(columns, {"compatriots"}, log[-3000:])

if __name__ == "__main__":
    unittest.main()
