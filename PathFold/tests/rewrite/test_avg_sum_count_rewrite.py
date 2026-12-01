"""AVG can use a complete FILL SUM and a matching public count."""

import gc
import os
import tempfile
import unittest

from neug.database import Database


class AvgSumCountRewrite(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory(prefix="avg-sum-count-")
        self.db = Database(db_path=self.directory.name, mode="w",
                           max_thread_num=1, checkpoint_on_close=False)
        self.connection = self.db.connect()
        self.serial = 0
        for statement in [
            "CREATE NODE TABLE P(id INT64, score DOUBLE, PRIMARY KEY(id))",
            "CREATE NODE TABLE M(id INT64, val DOUBLE, vali INT64, PRIMARY KEY(id))",
            "CREATE REL TABLE E(FROM M TO P, MANY_ONE)",
            "CREATE (:P{id:1,score:2.0}),(:P{id:2,score:4.0}),"
            "(:P{id:3,score:6.0})",
            "CREATE (:M{id:1,val:10.0,vali:10}),(:M{id:2,val:20.0,vali:21}),"
            "(:M{id:3,val:NULL,vali:NULL})",
            "MATCH (m:M{id:1}),(p:P{id:1}) CREATE (m)-[:E]->(p)",
            "MATCH (m:M{id:2}),(p:P{id:1}) CREATE (m)-[:E]->(p)",
            "MATCH (m:M{id:3}),(p:P{id:2}) CREATE (m)-[:E]->(p)",
            "ALTER TABLE P ADD IF NOT EXISTS total DOUBLE DEFAULT 0",
            "ALTER TABLE P ADD IF NOT EXISTS n INT64 DEFAULT 0",
            "ALTER TABLE P ADD IF NOT EXISTS nRows INT64 DEFAULT 0",
            "FILL P(total,n,nRows) FROM (MATCH (p:P)<-[:E]-(m:M) "
            "RETURN p.id,sum(m.val),count(m.val),count(*))",
        ]:
            self.execute(statement, False)

    def tearDown(self):
        self.connection.close()
        self.db._connections.clear()
        gc.collect()
        self.db.close()
        self.directory.cleanup()

    def execute(self, query, rewrite):
        self.serial += 1
        old = os.environ.get("NEUG_DISABLE_INDEX_REWRITE")
        os.environ["NEUG_DISABLE_INDEX_REWRITE"] = "0" if rewrite else "1"
        try:
            return list(self.connection.execute(f"// avg-sum-count {self.serial}\n" + query))
        finally:
            if old is None:
                os.environ.pop("NEUG_DISABLE_INDEX_REWRITE", None)
            else:
                os.environ["NEUG_DISABLE_INDEX_REWRITE"] = old

    def compare(self, query, expected, hit):
        self.assertEqual(self.execute(query, False), expected)
        with tempfile.TemporaryFile() as log:
            saved = os.dup(2)
            try:
                os.dup2(log.fileno(), 2)
                rows = self.execute(query, True)
            finally:
                os.dup2(saved, 2)
                os.close(saved)
            log.seek(0)
            evidence = log.read().decode(errors="replace")
        self.assertEqual(rows, expected, evidence[-3000:])
        self.assertEqual("Successfully applied" in evidence, hit, evidence[-3000:])

    def test_exact_distinct_aggregates_track_duplicates_and_group_presence(self):
        self.execute("CREATE NODE TABLE A(id INT64 PRIMARY KEY, "
                     "mean DOUBLE, total DOUBLE, present BOOL DEFAULT false)", False)
        self.execute("CREATE NODE TABLE B(id INT64 PRIMARY KEY, v DOUBLE)", False)
        self.execute("CREATE REL TABLE R(FROM A TO B)", False)
        self.execute("CREATE (:A{id:1}),(:A{id:2}),(:B{id:10,v:2.0}),"
                     "(:B{id:11,v:8.0}),(:B{id:12,v:2.0})", False)
        for key in (10, 11, 12):
            self.execute(f"MATCH (a:A{{id:1}}),(b:B{{id:{key}}}) CREATE (a)-[:R]->(b)", False)
        source = "MATCH (a:A)-[:R]->(b:B) RETURN a.id,"
        aggregates = "avg(DISTINCT b.v),sum(DISTINCT b.v)"
        self.execute(f"FILL A(mean,total,present) FROM ({source}{aggregates},true)", False)
        query = source + aggregates + " ORDER BY a.id"
        self.compare(query, [[1, 5.0, 10.0]], True)
        self.execute("MATCH (a:A{id:2}),(b:B{id:11}) CREATE (a)-[:R]->(b)", False)
        self.compare(query, [[1, 5.0, 10.0], [2, 8.0, 8.0]], True)
        self.execute("MATCH (a:A{id:1})-[r:R]->(b:B{id:11}) DELETE r", False)
        self.compare(query, [[1, 2.0, 2.0], [2, 8.0, 8.0]], True)
        self.execute("MATCH (a:A{id:2})-[r:R]->(b:B{id:11}) DELETE r", False)
        self.compare(query, [[1, 2.0, 2.0]], True)

    def test_mandatory_average_and_null_input(self):
        self.compare("MATCH (p:P)<-[:E]-(m:M) RETURN p.id,avg(m.val) ORDER BY p.id",
                     [[1, 15.0], [2, 0.0]], True)

    def test_null_input_matches_current_executor_semantics(self):
        self.execute("CREATE (:M{id:4,val:NULL,vali:NULL})", False)
        self.execute("MATCH (m:M{id:4}),(p:P{id:1}) CREATE (m)-[:E]->(p)", False)
        self.compare("MATCH (p:P)<-[:E]-(m:M) RETURN p.id,avg(m.val) ORDER BY p.id",
                     [[1, 10.0], [2, 0.0]], True)

    def test_optional_empty_group(self):
        self.compare("MATCH (p:P) OPTIONAL MATCH (p)<-[:E]-(m:M) "
                     "RETURN p.id,avg(m.val) ORDER BY p.id",
                     [[1, 15.0], [2, 0.0], [3, None]], True)

    def test_unique_anchor_prefix_keeps_average_bag(self):
        self.compare("MATCH (p:P) WITH DISTINCT p "
                     "MATCH (p)<-[:E]-(m:M) "
                     "RETURN p.id,avg(m.val) ORDER BY p.id",
                     [[1, 15.0], [2, 0.0]], True)

    def test_integer_operand_casts_sum_before_division(self):
        for statement in [
            "ALTER TABLE P ADD IF NOT EXISTS sumInt INT64 DEFAULT 0",
            "ALTER TABLE P ADD IF NOT EXISTS nInt INT64 DEFAULT 0",
            "FILL P(sumInt,nInt) FROM (MATCH (p:P)<-[:E]-(m:M) "
            "RETURN p.id,sum(m.vali),count(*))",
        ]:
            self.execute(statement, False)
        self.compare("MATCH (p:P)<-[:E]-(m:M) "
                     "RETURN p.id,avg(m.vali) ORDER BY p.id",
                     [[1, 15.5], [2, 0.0]], True)

    def test_primary_key_can_use_count_star(self):
        for statement in [
            "ALTER TABLE P ADD IF NOT EXISTS sumIds INT64 DEFAULT 0",
            "ALTER TABLE P ADD IF NOT EXISTS idRows INT64 DEFAULT 0",
            "FILL P(sumIds,idRows) FROM (MATCH (p:P)<-[:E]-(m:M) "
            "RETURN p.id,sum(m.id),count(*))",
        ]:
            self.execute(statement, False)
        self.compare("MATCH (p:P)<-[:E]-(m:M) "
                     "RETURN p.id,avg(m.id) ORDER BY p.id",
                     [[1, 1.5], [2, 3.0]], True)

    def test_exact_arithmetic_argument(self):
        for statement in [
            "ALTER TABLE P ADD IF NOT EXISTS sumPlus DOUBLE DEFAULT 0",
            "ALTER TABLE P ADD IF NOT EXISTS nPlus INT64 DEFAULT 0",
            "FILL P(sumPlus,nPlus) FROM (MATCH (p:P)<-[:E]-(m:M) "
            "RETURN p.id,sum(m.val+1.0),count(*))",
        ]:
            self.execute(statement, False)
        self.compare("MATCH (p:P)<-[:E]-(m:M) "
                     "RETURN p.id,avg(m.val+1.0) ORDER BY p.id",
                     [[1, 16.0], [2, 1.0]], True)

    def test_uncovered_operand_and_filter_decline(self):
        self.compare("MATCH (p:P)<-[:E]-(m:M) RETURN p.id,avg(m.val+1.0) "
                     "ORDER BY p.id", [[1, 16.0], [2, 1.0]], False)
        self.compare("MATCH (p:P)<-[:E]-(m:M) WHERE m.id=1 "
                     "RETURN p.id,avg(m.val)", [[1, 10.0]], False)

    def test_average_of_retained_anchor_value(self):
        self.compare("MATCH (p:P)<-[:E]-(m:M) RETURN avg(p.score)",
                     [[8.0 / 3.0]], False)
        self.execute("CREATE (:P{id:4,score:NULL}),(:M{id:4,val:40.0})", False)
        self.execute("MATCH (m:M{id:4}),(p:P{id:4}) CREATE (m)-[:E]->(p)", False)
        self.compare("MATCH (p:P)<-[:E]-(m:M) RETURN avg(p.score)",
                     [[2.0]], False)

    def test_fractional_inputs_keep_exact_result(self):
        for number, value in [(4, 0.1), (5, 0.2), (6, 0.3)]:
            self.execute(f"CREATE (:M{{id:{number},val:{value}}})", False)
            self.execute(f"MATCH (m:M{{id:{number}}}),(p:P{{id:1}}) "
                         "CREATE (m)-[:E]->(p)", False)
        query = "MATCH (p:P)<-[:E]-(m:M) RETURN p.id,avg(m.val) ORDER BY p.id"
        self.compare(query, self.execute(query, False), True)
        # Multiplication by a stored count would round 0.1 only once.
        self.execute("MATCH (p:P) WHERE p.id=1 SET p.score=0.1", False)
        self.execute("MATCH (p:P) WHERE p.id=2 SET p.score=0.0", False)
        for number in range(7, 12):
            self.execute(f"CREATE (:M{{id:{number}}})", False)
            self.execute(f"MATCH (m:M{{id:{number}}}),(p:P{{id:1}}) CREATE (m)-[:E]->(p)", False)
        query = "MATCH (p:P)<-[:E]-(m:M) RETURN avg(p.score)"
        self.compare(query, self.execute(query, False), False)

    def test_private_fill_row_count_is_not_average_denominator(self):
        for statement in [
            "CREATE NODE TABLE Q(id INT64, PRIMARY KEY(id))",
            "CREATE NODE TABLE N(id INT64, val DOUBLE, PRIMARY KEY(id))",
            "CREATE REL TABLE F(FROM N TO Q)",
            "CREATE (:Q{id:1}),(:N{id:1,val:10.0}),(:N{id:2,val:20.0})",
            "MATCH (n:N{id:1}),(q:Q{id:1}) CREATE (n)-[:F]->(q)",
            "MATCH (n:N{id:2}),(q:Q{id:1}) CREATE (n)-[:F]->(q)",
            "ALTER TABLE Q ADD IF NOT EXISTS total DOUBLE DEFAULT 0",
            "FILL Q(total) FROM (MATCH (q:Q)<-[:F]-(n:N) "
            "RETURN q.id,sum(n.val))",
        ]:
            self.execute(statement, False)
        self.compare("MATCH (q:Q)<-[:F]-(n:N) RETURN q.id,avg(n.val)",
                     [[1, 15.0]], False)

    def test_ordered_derived_relation_average(self):
        for statement in [
            "CREATE NODE TABLE Q2(id INT64, PRIMARY KEY(id))",
            "CREATE REL TABLE F2(FROM M TO Q2, MANY_ONE)",
            "CREATE REL TABLE PQ_AVG(FROM P TO Q2, total DOUBLE, n INT64)",
            "CREATE (:Q2{id:1}),(:Q2{id:2})",
            "MATCH (m:M{id:1}),(q:Q2{id:1}) CREATE (m)-[:F2]->(q)",
            "MATCH (m:M{id:2}),(q:Q2{id:1}) CREATE (m)-[:F2]->(q)",
            "MATCH (m:M{id:3}),(q:Q2{id:2}) CREATE (m)-[:F2]->(q)",
            "MATCH (p:P{id:1}),(q:Q2{id:1}) CREATE (p)-[:PQ_AVG]->(q)",
            "MATCH (p:P{id:2}),(q:Q2{id:2}) CREATE (p)-[:PQ_AVG]->(q)",
            "FILL PQ_AVG(total,n) FROM (MATCH (p:P)<-[:E]-(m:M)-[:F2]->(q:Q2) "
            "RETURN p.id,q.id,sum(m.val),count(*))",
        ]:
            self.execute(statement, False)
        self.compare(
            "MATCH (p:P)<-[:E]-(m:M)-[:F2]->(q:Q2) "
            "RETURN p.id,q.id,avg(m.val) ORDER BY p.id,q.id",
            [[1, 1, 15.0], [2, 2, 0.0]], True)


if __name__ == "__main__":
    unittest.main()
