"""A schema-proven functional path may make a pre-aggregate DISTINCT redundant."""

import gc
import os
import tempfile
import unittest

from neug.database import Database


QUERY = (
    "MATCH (r:Region)<-[:N_REGION]-(n:Nation)<-[:C_NATION]-(:Customer)"
    "<-[:O_CUST]-(o:Orders) WHERE r.name = 'AFRICA' "
    "WITH DISTINCT o, n "
    "MATCH (o)<-[:L_ORDER]-(l:Lineitem)-[:L_SUPP]->(:Supplier)"
    "-[:S_NATION]->(n) "
    "RETURN n.name AS name, sum(l.extendedprice * (1.0 - l.discount)) AS revenue"
)


class FunctionalDistinctTest(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory(prefix="functional-distinct-")
        self.db = Database(db_path=self.directory.name, mode="w", max_thread_num=1,
                           checkpoint_on_close=False)
        self.conn = self.db.connect()
        self.serial = 0
        for statement in (
            "CREATE NODE TABLE Region(id INT64,name STRING,PRIMARY KEY(id))",
            "CREATE NODE TABLE Nation(id INT64,name STRING,PRIMARY KEY(id))",
            "CREATE NODE TABLE Customer(id INT64,PRIMARY KEY(id))",
            "CREATE NODE TABLE Orders(id INT64,PRIMARY KEY(id))",
            "CREATE NODE TABLE Supplier(id INT64,PRIMARY KEY(id))",
            "CREATE NODE TABLE Lineitem(id INT64,extendedprice DOUBLE,discount DOUBLE,PRIMARY KEY(id))",
            "CREATE REL TABLE N_REGION(FROM Nation TO Region,MANY_ONE)",
            "CREATE REL TABLE C_NATION(FROM Customer TO Nation,MANY_ONE)",
            "CREATE REL TABLE O_CUST(FROM Orders TO Customer)",
            "CREATE REL TABLE L_ORDER(FROM Lineitem TO Orders,MANY_ONE)",
            "CREATE REL TABLE L_SUPP(FROM Lineitem TO Supplier,MANY_ONE)",
            "CREATE REL TABLE S_NATION(FROM Supplier TO Nation,MANY_ONE)",
            "CREATE REL TABLE TPCH_Q5_LOCAL_REV(FROM Orders TO Nation,revenue DOUBLE DEFAULT 0.0)",
            "CREATE (:Region {id:1,name:'AFRICA'})",
            "CREATE (:Nation {id:1,name:'X'})",
            "CREATE (:Customer {id:1})",
            "CREATE (:Customer {id:2})",
            "CREATE (:Orders {id:1})",
            "CREATE (:Supplier {id:1})",
            "CREATE (:Lineitem {id:1,extendedprice:100.0,discount:0.25})",
            "MATCH (n:Nation {id:1}),(r:Region {id:1}) CREATE (n)-[:N_REGION]->(r)",
            "MATCH (c:Customer {id:1}),(n:Nation {id:1}) CREATE (c)-[:C_NATION]->(n)",
            "MATCH (c:Customer {id:2}),(n:Nation {id:1}) CREATE (c)-[:C_NATION]->(n)",
            "MATCH (o:Orders {id:1}),(c:Customer {id:1}) CREATE (o)-[:O_CUST]->(c)",
            "MATCH (l:Lineitem {id:1}),(o:Orders {id:1}) CREATE (l)-[:L_ORDER]->(o)",
            "MATCH (l:Lineitem {id:1}),(s:Supplier {id:1}) CREATE (l)-[:L_SUPP]->(s)",
            "MATCH (s:Supplier {id:1}),(n:Nation {id:1}) CREATE (s)-[:S_NATION]->(n)",
            "FILL TPCH_Q5_LOCAL_REV() FROM ("
            "MATCH (o:Orders)<-[:L_ORDER]-(l:Lineitem)-[:L_SUPP]->(:Supplier)"
            "-[:S_NATION]->(n:Nation) RETURN o.id,n.id,"
            "sum(l.extendedprice * (1.0 - l.discount)) AS revenue)",
        ):
            self.execute(statement, rewrite=False)

    def tearDown(self):
        self.conn.close()
        self.db._connections.clear()
        gc.collect()
        self.db.close()
        self.directory.cleanup()

    def execute(self, statement, rewrite=True):
        self.serial += 1
        previous = os.environ.get("NEUG_DISABLE_INDEX_REWRITE")
        os.environ["NEUG_DISABLE_INDEX_REWRITE"] = "0" if rewrite else "1"
        try:
            with tempfile.TemporaryFile() as log:
                saved = os.dup(2)
                try:
                    os.dup2(log.fileno(), 2)
                    rows = list(self.conn.execute(f"// functional-distinct {self.serial}\n" + statement))
                finally:
                    os.dup2(saved, 2)
                    os.close(saved)
                log.seek(0)
                return rows, log.read().decode(errors="replace")
        finally:
            if previous is None:
                os.environ.pop("NEUG_DISABLE_INDEX_REWRITE", None)
            else:
                os.environ["NEUG_DISABLE_INDEX_REWRITE"] = previous

    def test_many_to_many_keeps_distinct(self):
        for statement in (
            "MATCH (o:Orders {id:1}),(c:Customer {id:2}) CREATE (o)-[:O_CUST]->(c)",
        ):
            self.execute(statement, rewrite=False)
        baseline, _ = self.execute(QUERY, rewrite=False)
        optimized, log = self.execute(QUERY)
        self.assertEqual(optimized, baseline)
        self.assertEqual(optimized, [["X", 75.0]])
        self.assertIn("Successfully applied index rewrite", log)
        self.assertNotIn("Removed schema-proven functional DISTINCT", log)

    def test_functional_schema_drops_distinct(self):
        # A separate declared functional relation gives Orders one Customer.
        self.execute("CREATE REL TABLE O_CUST_ONE(FROM Orders TO Customer,MANY_ONE)", rewrite=False)
        self.execute("MATCH (o:Orders {id:1}),(c:Customer {id:1}) "
                     "CREATE (o)-[:O_CUST_ONE]->(c)", rewrite=False)
        query = QUERY.replace("[:O_CUST]", "[:O_CUST_ONE]")
        baseline, _ = self.execute(query, rewrite=False)
        optimized, log = self.execute(query)
        self.assertEqual(optimized, baseline)
        self.assertEqual(optimized, [["X", 75.0]])
        self.assertIn("Successfully applied index rewrite", log)
        if os.environ.get("GLOG_v") == "1":
            self.assertIn("Removed schema-proven functional DISTINCT", log)


if __name__ == "__main__":
    unittest.main()
