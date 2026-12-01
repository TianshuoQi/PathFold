"""A complete node FILL row count can answer a correlated EXISTS path."""

import gc
import os
import tempfile
import unittest

from neug.database import Database


class ExistsEntryRewrite(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory(prefix="exists-entry-")
        self.db = Database(db_path=self.directory.name, mode="w",
                           max_thread_num=1, checkpoint_on_close=False)
        self.connection = self.db.connect()
        self.serial = 0
        for statement in [
            "CREATE NODE TABLE Person(id INT64, PRIMARY KEY(id))",
            "CREATE NODE TABLE Message(id INT64, PRIMARY KEY(id))",
            "CREATE REL TABLE HAS_CREATOR(FROM Message TO Person, MANY_ONE)",
            "CREATE (:Person {id:1}), (:Person {id:2}), (:Person {id:3})",
            "CREATE (:Message {id:1}), (:Message {id:2}), (:Message {id:3})",
            "MATCH (m:Message {id:1}), (p:Person {id:1}) CREATE (m)-[:HAS_CREATOR]->(p)",
            "MATCH (m:Message {id:2}), (p:Person {id:1}) CREATE (m)-[:HAS_CREATOR]->(p)",
            "MATCH (m:Message {id:3}), (p:Person {id:2}) CREATE (m)-[:HAS_CREATOR]->(p)",
            "ALTER TABLE Person ADD IF NOT EXISTS msgCnt INT64 DEFAULT 0",
            "FILL Person(msgCnt) FROM (MATCH (p:Person)<-[:HAS_CREATOR]-(m:Message) "
            "RETURN p.id, count(*))",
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
            return list(self.connection.execute(f"// exists-entry {self.serial}\n" + query))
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

    def test_exists_and_not_exists(self):
        path = "EXISTS { MATCH (p)<-[:HAS_CREATOR]-(m:Message) }"
        self.compare(f"MATCH (p:Person) WHERE {path} RETURN p.id ORDER BY p.id",
                     [[1], [2]], True)
        self.compare(f"MATCH (p:Person) WHERE NOT {path} RETURN p.id ORDER BY p.id",
                     [[3]], True)

    def test_last_witness_deletion_and_reinsertion(self):
        path = "EXISTS { MATCH (p)<-[:HAS_CREATOR]-(m:Message) }"
        query = "MATCH (p:Person) WHERE {} RETURN p.id ORDER BY p.id"
        for message, present, absent in (
            (1, [[1], [2]], [[3]]),
            (2, [[2]], [[1], [3]]),
        ):
            self.execute(f"MATCH (:Message {{id:{message}}})-[r:HAS_CREATOR]->() DELETE r", False)
            self.compare(query.format(path), present, True)
            self.compare(query.format("NOT " + path), absent, True)
        self.execute("MATCH (m:Message {id:1}), (p:Person {id:3}) "
                     "CREATE (m)-[:HAS_CREATOR]->(p)", False)
        self.compare(query.format(path), [[2], [3]], True)
        self.compare(query.format("NOT " + path), [[1]], True)

    def test_uncovered_filter_and_second_correlated_key_decline(self):
        self.compare("MATCH (p:Person) WHERE EXISTS { MATCH (p)<-[:HAS_CREATOR]-"
                     "(m:Message) WHERE m.id = 1 } RETURN p.id ORDER BY p.id",
                     [[1]], False)
        self.compare("MATCH (p:Person), (m:Message {id:1}) WHERE EXISTS { "
                     "MATCH (m)-[:HAS_CREATOR]->(p) } RETURN p.id ORDER BY p.id",
                     [[1]], False)

    def test_exact_stable_source_filter(self):
        self.execute("ALTER TABLE Person ADD IF NOT EXISTS msgIdOne INT64 DEFAULT 0", False)
        self.execute("FILL Person(msgIdOne) FROM (MATCH (p:Person)"
                     "<-[:HAS_CREATOR]-(m:Message) WHERE m.id = 1 "
                     "RETURN p.id, count(*))", False)
        path = "EXISTS { MATCH (p)<-[:HAS_CREATOR]-(m:Message) WHERE m.id = 1 }"
        self.compare(f"MATCH (p:Person) WHERE {path} RETURN p.id ORDER BY p.id",
                     [[1]], True)
        self.compare(f"MATCH (p:Person) WHERE NOT {path} RETURN p.id ORDER BY p.id",
                     [[2], [3]], True)

    def test_one_correlated_endpoint_with_outer_join(self):
        for statement in [
            "CREATE REL TABLE KNOWS(FROM Person TO Person)",
            "MATCH (a:Person{id:1}),(b:Person{id:2}) CREATE (a)-[:KNOWS]->(b)",
            "MATCH (a:Person{id:1}),(b:Person{id:3}) CREATE (a)-[:KNOWS]->(b)",
            "MATCH (a:Person{id:2}),(b:Person{id:3}) CREATE (a)-[:KNOWS]->(b)",
            "MATCH (a:Person{id:3}),(b:Person{id:1}) CREATE (a)-[:KNOWS]->(b)",
        ]:
            self.execute(statement, False)
        path = "EXISTS { MATCH (p)<-[:HAS_CREATOR]-(m:Message) }"
        self.compare("MATCH (p:Person)-[:KNOWS]->(q:Person) WHERE " + path +
                     " RETURN p.id ORDER BY p.id", [[1], [1], [2]], True)
        self.compare("MATCH (p:Person)-[:KNOWS]->(q:Person) WHERE NOT " + path +
                     " RETURN p.id ORDER BY p.id", [[3]], True)

    def test_two_correlated_endpoints_use_derived_relation(self):
        for statement in [
            "CREATE REL TABLE LINKS(FROM Person TO Person)",
            "CREATE REL TABLE MENTION(FROM Message TO Person)",
            "CREATE REL TABLE CREATOR_MENTION(FROM Person TO Person, n INT64)",
            "MATCH (a:Person{id:1}),(b:Person{id:2}) CREATE (a)-[:LINKS]->(b)",
            "MATCH (a:Person{id:1}),(b:Person{id:3}) CREATE (a)-[:LINKS]->(b)",
            "MATCH (a:Person{id:2}),(b:Person{id:1}) CREATE (a)-[:LINKS]->(b)",
            "MATCH (m:Message{id:1}),(p:Person{id:2}) CREATE (m)-[:MENTION]->(p)",
            "MATCH (a:Person{id:1}),(b:Person{id:2}) "
            "CREATE (a)-[:CREATOR_MENTION]->(b)",
            "FILL CREATOR_MENTION(n) FROM (MATCH (a:Person)"
            "<-[:HAS_CREATOR]-(m:Message)-[:MENTION]->(b:Person) "
            "RETURN a.id,b.id,count(*))",
        ]:
            self.execute(statement, False)
        path = ("EXISTS { MATCH (a)<-[:HAS_CREATOR]-(m:Message)"
                "-[:MENTION]->(b) }")
        query = ("MATCH (a:Person)-[:LINKS]->(b:Person) WHERE " + path +
                 " RETURN a.id,b.id ORDER BY a.id,b.id")
        self.compare(query, [[1, 2]], True)
        self.compare(query.replace("WHERE EXISTS", "WHERE NOT EXISTS"),
                     [[1, 3], [2, 1]], True)
        disconnected = ("MATCH (a:Person),(b:Person) WHERE " + path +
                        " RETURN a.id,b.id ORDER BY a.id,b.id")
        self.compare(disconnected, [[1, 2]], True)
        self.compare(query.replace("->(b) }", "->(b) WHERE m.id=1 }"),
                     [[1, 2]], False)

        self.execute("CREATE REL TABLE CREATOR_MENTION_ID1(FROM Person TO Person, n INT64)", False)
        self.execute("MATCH (a:Person{id:1}),(b:Person{id:2}) "
                     "CREATE (a)-[:CREATOR_MENTION_ID1]->(b)", False)
        self.execute("FILL CREATOR_MENTION_ID1(n) FROM (MATCH (a:Person)"
                     "<-[:HAS_CREATOR]-(m:Message)-[:MENTION]->(b:Person) "
                     "WHERE m.id = 1 RETURN a.id,b.id,count(*))", False)
        filtered = query.replace("->(b) }", "->(b) WHERE m.id = 1 }")
        self.compare(filtered, [[1, 2]], True)
        self.compare(filtered.replace("WHERE EXISTS", "WHERE NOT EXISTS"),
                     [[1, 3], [2, 1]], True)
        self.compare(filtered.replace("m.id = 1", "m.id = 2"), [], False)


if __name__ == "__main__":
    unittest.main()
