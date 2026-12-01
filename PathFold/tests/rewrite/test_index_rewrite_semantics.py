"""Semantic regressions for generic rewrites using registered FILL definitions."""
import contextlib
import datetime
import gc
import os
import tempfile
import unittest
from unittest.mock import patch
import sys
from neug.database import Database


# The LDBC SNB cardinalities the partitioned-count and walk-count rewrites
# need, as a dataset declaration (subset of tools/schema_facts/ldbc-snb-bi.yaml).
LDBC_FACTS = """schema_facts_version: 1
dataset: ldbc-snb-bi
functional:
  - {relation: REPLYOF, from: source}
  - {relation: HASCREATOR, from: source}
  - {relation: CONTAINEROF, from: destination}
"""


class ExistingIndexRewrites(unittest.TestCase):
    def setUp(self):
        self.db_directory = tempfile.TemporaryDirectory(prefix="rewrite-db-")
        self.db = Database(db_path=self.db_directory.name, mode="w", max_thread_num=1, checkpoint_on_close=False)
        self.c = self.db.connect()
        self.serial = 0

    def tearDown(self):
        self.c.close()
        self.db._connections.clear()
        self.c = None
        gc.collect()
        self.db.close()
        self.db_directory.cleanup()

    def declare_schema_facts(self, text, checkpoint_on_close=False):
        # The dataset declaration is read when the database opens: reopen the
        # database with <db>/schema_facts.yaml in place.
        self.c.close()
        self.db._connections.clear()
        self.c = None
        gc.collect()
        self.db.close()
        with open(os.path.join(self.db_directory.name, "schema_facts.yaml"), "w") as f:
            f.write(text)
        self.db = Database(db_path=self.db_directory.name, mode="w", max_thread_num=1, checkpoint_on_close=checkpoint_on_close)
        self.c = self.db.connect()

    def test_grouped_edge_average_tracks_its_source_after_updates(self):
        for command in (
            "CREATE NODE TABLE M(id INT64 PRIMARY KEY)",
            "CREATE NODE TABLE T(id INT64 PRIMARY KEY,v DOUBLE)",
            "CREATE NODE TABLE C(id INT64 PRIMARY KEY)",
            "CREATE REL TABLE MT(FROM M TO T)",
            "CREATE REL TABLE TC(FROM T TO C)",
            "CREATE REL TABLE MC(FROM M TO C,v DOUBLE)",
            "CREATE (:M{id:1}),(:T{id:1,v:1.5}),(:T{id:2,v:4.5}),(:C{id:1})",
            "MATCH(m:M),(t:T) CREATE(m)-[:MT]->(t)",
            "MATCH(t:T{id:1}),(c:C) CREATE(t)-[:TC]->(c)",
            "FILL MC() FROM (MATCH(m:M)-[:MT]->(t:T)-[:TC]->(c:C) RETURN m.id,c.id,avg(t.v))",
        ):
            self.execute(command)
        source = "MATCH(m:M)-[:MT]->(t:T)-[:TC]->(c:C) WITH m,c,avg(t.v) AS v RETURN v"
        for update, expected in (
            (None, [[1.5]]),
            ("MATCH(t:T{id:2}),(c:C) CREATE(t)-[:TC]->(c)", [[3.0]]),
            ("MATCH(t:T{id:1})-[r:TC]->(c:C) DELETE r", [[4.5]]),
            ("MATCH(t:T{id:2})-[r:TC]->(c:C) DELETE r", []),
        ):
            if update:
                self.execute(update)
            self.assertEqual(self.execute(source), expected)
            self.assertEqual(self.execute("MATCH(:M)-[r:MC]->(:C) RETURN r.v"), expected)

    def test_computation_prefix_public_true_default_does_not_create_groups(self):
        for command in (
            "CREATE NODE TABLE Person(id INT64,v INT64,present BOOL DEFAULT true,PRIMARY KEY(id))",
            "CREATE NODE TABLE Tag(id INT64 PRIMARY KEY)",
            "CREATE REL TABLE HAS(FROM Person TO Tag)",
            "CREATE REL TABLE KNOWS(FROM Person TO Person)",
            "CREATE (:Person {id:1}),(:Person {id:2}),(:Person {id:3}),(:Tag {id:1})",
            "MATCH(p:Person {id:1}),(t:Tag) CREATE(p)-[:HAS]->(t)",
            "MATCH(p:Person {id:1}),(q:Person {id:2}) CREATE(p)-[:KNOWS]->(q)",
            "MATCH(p:Person {id:2}),(q:Person {id:3}) CREATE(p)-[:KNOWS]->(q)",
        ):
            self.execute(command)
        source = ("MATCH(p:Person)-[:HAS]->(t:Tag) WITH p,count(t) AS n "
                  "MATCH(x:Person)-[:KNOWS]-(y:Person)-[:KNOWS]-(p) "
                  "WHERE id(x)<>id(p) WITH p,sum(n) AS score RETURN p.id,score,true")
        self.execute("FILL Person(v,present) FROM (" + source + ")")
        self.compare(source, [[1, 1, True]], True)
        self.assertEqual(self.execute("MATCH(p:Person {id:2}) RETURN p.present"), [[True]])
        self.execute("MATCH(p:Person {id:3}),(t:Tag) CREATE(p)-[:HAS]->(t)")
        self.assertEqual(sorted(self.execute(source, True)), [[1, 1, True], [3, 1, True]])
        self.assertEqual(sorted(self.execute(source)), [[1, 1, True], [3, 1, True]])

    def execute(self, query, rewrite=False, params=None):
        self.serial += 1
        previous = os.environ.get("NEUG_DISABLE_INDEX_REWRITE")
        os.environ["NEUG_DISABLE_INDEX_REWRITE"] = "0" if rewrite else "1"
        try:
            return list(self.c.execute(f"// regression {self.serial} {rewrite}\n" + query,
                                       parameters=params))
        finally:
            if previous is None:
                os.environ.pop("NEUG_DISABLE_INDEX_REWRITE", None)
            else:
                os.environ["NEUG_DISABLE_INDEX_REWRITE"] = previous

    def compare(self, query, expected, hit, params=None):
        self.assertEqual(self.execute(query, params=params), expected)
        with tempfile.TemporaryFile() as log:
            saved = os.dup(2)
            failure = None
            try:
                os.dup2(log.fileno(), 2)
                rows = self.execute(query, True, params)
            except Exception as exc:
                failure = exc
            finally:
                os.dup2(saved, 2)
                os.close(saved)
            log.seek(0)
            evidence = log.read().decode(errors="replace")
        if failure is not None:
            print(evidence, file=sys.stderr)
            raise failure
        self.assertEqual(rows, expected, evidence[-3000:])
        self.assertEqual("Successfully applied" in evidence, hit, evidence[-3000:])
        return evidence

    def test_relationship_sum_of_projected_count_tracks_updates(self):
        self.execute("CREATE NODE TABLE P(id INT64 PRIMARY KEY)")
        self.execute("CREATE REL TABLE R(FROM P TO P)")
        self.execute("CREATE REL TABLE K(FROM P TO P,value INT64 DEFAULT 0,present BOOL DEFAULT false)")
        self.execute("CREATE (:P{id:1}),(:P{id:2}),(:P{id:3})")
        self.execute("MATCH(a:P{id:1}),(b:P{id:2}) CREATE (a)-[:K]->(b),(a)-[:K]->(b)")
        stages = ("MATCH(a:P) OPTIONAL MATCH(a)-[:R]->(m:P) WITH a,COUNT(m) AS n "
                  "MATCH(a)-[:K]->(b:P) ")
        self.execute("FILL K(value,present) FROM (" + stages +
                     "WITH a,b,SUM(n) AS value RETURN a.id,b.id,value,true)")
        def check(expected):
            self.assertEqual(self.execute(stages + "RETURN a.id,b.id,SUM(n) ORDER BY a.id,b.id"), expected)
            stored = self.execute("MATCH(a:P)-[k:K]->(b:P) WHERE k.present "
                                  "RETURN DISTINCT a.id,b.id,k.value ORDER BY a.id,b.id")
            self.assertEqual(stored, expected)
        check([[1,2,0]])
        self.execute("MATCH(a:P{id:1}),(b:P{id:3}) CREATE (a)-[:R]->(b)")
        check([[1,2,2]])
        self.execute("MATCH(a:P{id:1}),(b:P{id:2}) CREATE (a)-[:K]->(b)")
        check([[1,2,3]])
        self.execute("MATCH(a:P{id:1})-[r:R]->(b:P{id:3}) DELETE r")
        check([[1,2,0]])
        self.execute("MATCH(a:P{id:1})-[k:K]->(b:P{id:2}) DELETE k")
        check([])

    def test_projection_path_preserves_extrema_and_suffix_filter(self):
        self.execute("CREATE NODE TABLE A(id INT64, value INT64, name STRING, region STRING, PRIMARY KEY(id))")
        self.execute("CREATE NODE TABLE B(id INT64, name STRING, PRIMARY KEY(id))")
        self.execute("CREATE NODE TABLE C(id INT64, PRIMARY KEY(id))")
        self.execute("CREATE REL TABLE R(FROM A TO B, MANY_ONE)")
        self.execute("CREATE REL TABLE K(FROM C TO A)")
        self.execute("CREATE (:A{id:1,value:4,name:'x-end'}),(:A{id:2,value:7,name:'y-end'}),"
                     "(:A{id:3,value:9,name:'other'}),(:B{id:1,name:'east'}),(:C{id:1})")
        self.execute("MATCH(a:A),(b:B),(c:C) CREATE (c)-[:K]->(a),(a)-[:R]->(b)")
        self.execute("MATCH(a:A{id:1}),(c:C) CREATE (c)-[:K]->(a)")
        self.execute("FILL A(region) FROM (MATCH(a:A)-[:R]->(b:B) RETURN a.id,b.name)")
        for fn, expected in [("min", 4), ("max", 7)]:
            q = ("MATCH(c:C)-[:K]->(a:A)-[:R]->(b:B) "
                 "WHERE a.name ENDS WITH 'end' AND b.name='east' "
                 f"RETURN c.id,{fn}(a.value)")
            self.compare(q, [[1, expected]], True)

    def test_parallel_bindings_try_each_semantically_eligible_occurrence(self):
        for command in (
            "CREATE NODE TABLE A(id INT64 PRIMARY KEY)",
            "CREATE NODE TABLE B(id INT64 PRIMARY KEY)",
            "CREATE REL TABLE E(FROM A TO B,w INT64)",
            "CREATE REL TABLE M(FROM A TO B)",
            "CREATE (:A{id:1}),(:A{id:2}),(:B{id:3}),(:B{id:4})",
            "MATCH(a:A{id:1}),(b:B{id:3}) CREATE (a)-[:E{w:1}]->(b),(a)-[:E{w:3}]->(b)",
            "MATCH(a:A{id:2}),(b:B{id:4}) CREATE (a)-[:E{w:2}]->(b)",
            "FILL M() FROM (MATCH(a:A)-[:E]->(b:B) RETURN a.id,b.id)",
        ):
            self.execute(command)
        for first, second in (("r", "s"), ("s", "r")):
            pattern = f"MATCH (a:A)-[{first}:E]->(b:B),(a)-[{second}:E]->(b) "
            with self.subTest(first=first):
                self.compare(pattern + "WHERE r.w>1 RETURN count(*)", [[3]], True)
                # Both edge properties are observable, so neither occurrence is replaceable.
                self.compare(pattern + "WHERE r.w>1 AND s.w<3 RETURN count(*)", [[2]], False)

    def test_shared_endpoint_rechecks_functional_declarations_after_reopen(self):
        header = "schema_facts_version: 1\ndataset: local\n"
        self.declare_schema_facts(header + "functional:\n  - {relation: HOME, from: source}\n"
                                 "  - {relation: PART, from: source}\n", checkpoint_on_close=True)
        for name in ("Resident", "City", "Country"):
            self.execute(f"CREATE NODE TABLE {name}(id INT64, PRIMARY KEY(id))")
        self.execute("CREATE REL TABLE HOME(FROM Resident TO City)")
        self.execute("CREATE REL TABLE PART(FROM City TO Country)")
        self.execute("CREATE (:Resident{id:1}),(:Resident{id:2}),(:City{id:1}),(:Country{id:3})")
        self.execute("MATCH (r:Resident),(c:City) CREATE (r)-[:HOME]->(c)")
        self.execute("MATCH (c:City),(k:Country) CREATE (c)-[:PART]->(k)")
        self.execute("ALTER TABLE Resident ADD keyId INT64 DEFAULT 0")
        path = "-[:HOME]->(:City)-[:PART]->"
        self.execute(f"FILL Resident(keyId) FROM (MATCH (r:Resident){path}(k:Country) RETURN r.id,k.id)")
        query = f"MATCH (r:Resident){path}(k:Country), (s:Resident){path}(k) RETURN r.id,count(*) ORDER BY r.id"
        expected = [[1, 2], [2, 2]]
        self.assertIn("shared endpoint key index", self.compare(query, expected, True))
        self.declare_schema_facts(header + "functional: []\n")
        self.compare(query, expected, False)

    def test_filtered_intersection_seed_fallback_preserves_parallel_edges(self):
        for name in ['A', 'B', 'C', 'T']:
            self.execute(f"CREATE NODE TABLE {name}(id INT64,name STRING,PRIMARY KEY(id))")
        for name, ends in [('R','FROM A TO B,FROM A TO C'),
                           ('S','FROM A TO T'),('U','FROM B TO T,FROM C TO T')]:
            self.execute(f"CREATE REL TABLE {name}({ends})")
        self.execute("CREATE (:A {id:1}),(:A {id:2}),(:B {id:1}),(:B {id:2}),"
                     "(:C {id:1}),(:T {id:1,name:'yes'}),(:T {id:2,name:'no'}),(:T {id:3,name:'yes'})")
        for a, ai, rel, z, zi, n in [('A',1,'R','B',1,2),('A',1,'R','C',1,1),
                ('A',2,'R','B',2,1),('A',1,'S','T',1,2),('A',1,'S','T',3,1),
                ('A',2,'S','T',2,1),('B',1,'U','T',1,3),('B',1,'U','T',3,1),
                ('C',1,'U','T',1,1),('B',2,'U','T',2,1)]:
            for _ in range(n):
                self.execute(f"MATCH(a:{a} {{id:{ai}}}),(z:{z} {{id:{zi}}}) CREATE(a)-[:{rel}]->(z)")
        query = ("MATCH(t:T {name:'yes'}) WITH DISTINCT t "
                 "MATCH(a:A)-[:R]->(b:B:C) MATCH(a)-[:S]->(t) MATCH(b)-[:U]->(t) "
                 "RETURN a.id,b.id,t.id,count(*) ORDER BY a.id,b.id,t.id")
        # B:1 and C:1 share external IDs, so their rows group together.
        expected = [[1,1,1,14],[1,1,3,2]]
        previous = os.environ.get('NEUG_DISABLE_FILTERED_INTERSECT_SEED')
        try:
            os.environ['NEUG_DISABLE_FILTERED_INTERSECT_SEED'] = '1'
            self.assertEqual(self.execute(query), expected)
            os.environ['NEUG_DISABLE_FILTERED_INTERSECT_SEED'] = '0'
            evidence = self.compare(query, expected, False)
            self.assertNotIn('Seeded triangle scan from filtered common neighbors', evidence)
            self.assertEqual(self.execute(query.replace("name:'yes'", "name:'missing'")), [])
            self.execute("MATCH(t:T {id:3}) SET t.name='no'")
            self.assertEqual(self.execute(query), [[1,1,1,14]])
            self.execute("MATCH(a:A {id:1})-[s:S]->(t:T {id:1}) DELETE s")
            self.assertEqual(self.execute(query), [])
        finally:
            if previous is None:
                os.environ.pop('NEUG_DISABLE_FILTERED_INTERSECT_SEED', None)
            else:
                os.environ['NEUG_DISABLE_FILTERED_INTERSECT_SEED'] = previous

    def conditional_count_fixture(self):
        for name, fields in [('P',''),('G',''),('M','stamp TIMESTAMP,'),('X','stamp TIMESTAMP,')]:
            self.execute(f"CREATE NODE TABLE {name}(id INT64,{fields}PRIMARY KEY(id))")
        self.execute("CREATE REL TABLE A(FROM M TO P,FROM X TO P)")
        self.execute("CREATE REL TABLE K(FROM G TO P)")
        self.execute("CREATE (:P {id:1}),(:P {id:2}),(:P {id:3}),(:G {id:1}),"
                     "(:M {id:1,stamp:TIMESTAMP('2019-01-01')}),"
                     "(:M {id:2,stamp:TIMESTAMP('2020-01-01')}),"
                     "(:M {id:3,stamp:TIMESTAMP('2019-02-01')}),"
                     "(:X {id:1,stamp:TIMESTAMP('2019-03-01')})")
        for a, ai, rel, z, zi in [('M',1,'A','P',1),('M',2,'A','P',1),
                ('M',3,'A','P',3),('X',1,'A','P',1),('G',1,'K','P',1),
                ('G',1,'K','P',1),('G',1,'K','P',2),('G',1,'K','P',3)]:
            self.execute(f"MATCH(a:{a} {{id:{ai}}}),(z:{z} {{id:{zi}}}) CREATE(a)-[:{rel}]->(z)")
        self.execute("ALTER TABLE P ADD beforeCount INT64 DEFAULT 0")
        self.execute("FILL P(beforeCount) FROM (MATCH(p:P)<-[:A]-(m:M:X) "
                     "WHERE m.stamp<TIMESTAMP('2020-01-01') RETURN p.id,count(m))")
        return ("MATCH(g:G)-[:K]->(p:P) WITH p OPTIONAL MATCH(p)<-[:A]-(m:M:X) "
                "WITH p,sum(CASE WHEN m IS NOT NULL AND m.stamp<TIMESTAMP('2020-01-01') "
                "THEN 1 ELSE 0 END) AS n RETURN p.id,n ORDER BY p.id")

    def parameterized_fill_fixture(self):
        self.execute("CREATE NODE TABLE P(id INT64, n INT64 DEFAULT 0, PRIMARY KEY(id))")
        self.execute("CREATE NODE TABLE M(id INT64, len INT64, stamp TIMESTAMP, lang STRING, PRIMARY KEY(id))")
        self.execute("CREATE REL TABLE A(FROM M TO P)")
        self.execute("CREATE (:P {id:1}),(:P {id:2}),(:P {id:3})")
        for mid, length, stamp, lang, pid, edges in [(1,5,'2020-05-01','en',1,2), (2,20,'2020-05-01','en',1,1),
                (3,5,'2019-01-01','en',2,1), (4,3,'2020-07-01','zh',2,1), (5,3,'2020-07-01','fr',3,1)]:
            self.execute(f"CREATE (:M {{id:{mid},len:{length},stamp:TIMESTAMP('{stamp}'),lang:'{lang}'}})")
            for _ in range(edges):
                self.execute(f"MATCH(m:M {{id:{mid}}}),(p:P {{id:{pid}}}) CREATE(m)-[:A]->(p)")
        where = "m.len < $len AND m.stamp > $start AND m.lang <> $lang"
        params = {"len": 10, "start": datetime.datetime(2020, 1, 1), "lang": "fr"}
        self.execute(f"FILL P(n) FROM (MATCH(p:P)<-[:A]-(m:M) WHERE {where} RETURN p.id,count(m))", params=params)
        return (f"MATCH(p:P) OPTIONAL MATCH(p)<-[:A]-(m:M) WHERE {where} "
                "WITH p,count(m) AS n RETURN p.id,n ORDER BY p.id"), params

    def test_parameterized_fill_definition_matches_parameterized_read(self):
        # The FILL definition stores the typed values it materialized, so a
        # read with the same parameter values (parallel edges included) uses
        # it, and a read with another value keeps the online expansion.
        query, params = self.parameterized_fill_fixture()
        self.compare(query, [[1,2],[2,1],[3,0]], True, params)
        self.compare(query, [[1,0],[2,1],[3,0]], False, {**params, "len": 4})
        self.compare(query, [[1,2],[2,0],[3,1]], False, {**params, "lang": "zh"})

    def test_cached_specialized_read_replans_after_index_drop(self):
        query, params = self.parameterized_fill_fixture()
        sql = "// repeated specialized read\n" + query
        previous = os.environ.get("NEUG_DISABLE_INDEX_REWRITE")
        os.environ["NEUG_DISABLE_INDEX_REWRITE"] = "0"
        try:
            for _ in range(2):
                self.assertEqual(list(self.c.execute(sql, parameters=params)),
                                 [[1, 2], [2, 1], [3, 0]])
            self.assertEqual(list(self.c.execute(
                sql, parameters={**params, "len": 4})),
                [[1, 0], [2, 1], [3, 0]])
            self.assertEqual(list(self.c.execute(sql, parameters=params)),
                             [[1, 2], [2, 1], [3, 0]])
            indexes = list(self.c.execute("CALL show_indexes() RETURN *"))
            self.assertEqual(len(indexes), 1)
            table_name, index_name = indexes[0][:2]
            self.execute(f"CALL drop_index('{table_name}', '{index_name}')")
            self.execute("CREATE (:M {id:6,len:5,stamp:TIMESTAMP('2020-06-01'),lang:'en'})")
            self.execute("MATCH(m:M {id:6}),(p:P {id:1}) CREATE(m)-[:A]->(p)")
            self.assertEqual(list(self.c.execute(sql, parameters=params)),
                             [[1, 3], [2, 1], [3, 0]])
        finally:
            if previous is None:
                os.environ.pop("NEUG_DISABLE_INDEX_REWRITE", None)
            else:
                os.environ["NEUG_DISABLE_INDEX_REWRITE"] = previous

    def joined_optional_count_fixture(self):
        self.execute("CREATE NODE TABLE T(id INT64, w INT64 DEFAULT 0, PRIMARY KEY(id))")
        self.execute("CREATE NODE TABLE C(id INT64, name STRING, PRIMARY KEY(id))")
        self.execute("CREATE NODE TABLE M(id INT64, stamp TIMESTAMP, PRIMARY KEY(id))")
        self.execute("CREATE REL TABLE TY(FROM T TO C)")
        self.execute("CREATE REL TABLE H(FROM M TO T)")
        self.execute("CREATE (:T {id:1}),(:T {id:2}),(:T {id:3}),"
                     "(:C {id:1,name:'x'}),(:C {id:2,name:'x'}),(:C {id:3,name:'y'})")
        for mid, stamp in [(1,'2020-03-01'),(2,'2020-06-01'),(3,'2019-01-01'),(4,'2020-02-01')]:
            self.execute(f"CREATE (:M {{id:{mid},stamp:TIMESTAMP('{stamp}')}})")
        for a, ai, rel, z, zi in [('T',1,'TY','C',1),('T',1,'TY','C',2),('T',2,'TY','C',1),('T',3,'TY','C',3),
                ('M',1,'H','T',1),('M',1,'H','T',1),('M',2,'H','T',1),('M',3,'H','T',1),('M',4,'H','T',3)]:
            self.execute(f"MATCH(a:{a} {{id:{ai}}}),(z:{z} {{id:{zi}}}) CREATE(a)-[:{rel}]->(z)")
        window = "m.stamp >= TIMESTAMP('2020-01-01') AND m.stamp < TIMESTAMP('2021-01-01')"
        self.execute(f"FILL T(w) FROM (MATCH(m:M)-[:H]->(t:T) WHERE {window} RETURN t.id,count(m))")
        return (f"MATCH(t:T)-[:TY]->(:C {{name:'x'}}) OPTIONAL MATCH(m:M)-[:H]->(t) WHERE {window} "
                "WITH t,count(m) AS w RETURN t.id,w ORDER BY t.id")

    def test_joined_optional_count_sums_stored_count_per_input_row(self):
        # T1 reaches two 'x' classes: each joined row contributes its count.
        query = self.joined_optional_count_fixture()
        self.compare(query, [[1,6],[2,0]], True)
        distinct = query.replace("count(m)", "count(DISTINCT m)")
        self.compare(distinct, [[1,2],[2,0]], False)
        mandatory = query.replace("OPTIONAL MATCH(m:M)", "MATCH(m:M)")
        self.assertEqual(self.execute(mandatory), [[1,6]])
        self.assertEqual(self.execute(mandatory, True), [[1,6]])

    def pair_edge_count_fixture(self):
        self.execute("CREATE NODE TABLE C(id INT64, PRIMARY KEY(id))")
        self.execute("CREATE NODE TABLE Y(id INT64, PRIMARY KEY(id))")
        self.execute("CREATE NODE TABLE P(id INT64, PRIMARY KEY(id))")
        self.execute("CREATE NODE TABLE F(id INT64, d INT64, PRIMARY KEY(id))")
        for t in ["PO(FROM Y TO C)", "LI(FROM P TO Y)", "HM(FROM F TO P)", "FC(FROM F TO C, n INT64)"]:
            self.execute(f"CREATE REL TABLE {t}")
        self.execute("CREATE (:C {id:1}),(:C {id:2}),(:Y {id:1}),(:Y {id:2}),"
                     "(:P {id:1}),(:P {id:2}),(:P {id:3}),(:P {id:4}),"
                     "(:F {id:1,d:5}),(:F {id:2,d:5}),(:F {id:3,d:0})")
        # F2 reaches P3 over two parallel HM edges: count(m) counts both.
        for a, ai, rel, z, zi in [("Y",1,"PO","C",1),("Y",2,"PO","C",2),("P",1,"LI","Y",1),("P",2,"LI","Y",1),
                ("P",3,"LI","Y",2),("P",4,"LI","Y",1),("F",1,"HM","P",1),("F",1,"HM","P",2),("F",1,"HM","P",3),
                ("F",2,"HM","P",3),("F",2,"HM","P",3),("F",2,"HM","P",4),("F",3,"HM","P",1)]:
            self.execute(f"MATCH(a:{a} {{id:{ai}}}),(z:{z} {{id:{zi}}}) CREATE(a)-[:{rel}]->(z)")
        path = "MATCH (c:C)<-[:PO]-(y:Y)<-[:LI]-(m:P)<-[:HM]-(f:F)"
        self.execute(f"FILL FC() FROM ({path} RETURN f.id, c.id, count(m))")
        return path

    def test_pair_edge_fill_group_by_both_endpoints_is_projected(self):
        # One FC edge per (forum, country): grouping by both endpoints is
        # singleton, so the stored count is projected without a SUM.
        path = self.pair_edge_count_fixture()
        query = (f"{path} WHERE f.d > 1 WITH c, f, count(m) AS n "
                 "WITH f, max(n) AS n RETURN f.id, n ORDER BY f.id")
        evidence = self.compare(query, [[1,2],[2,2]], True)
        self.assertIn("unique aggregate pair edges", evidence)

    def test_pair_edge_fill_group_by_one_endpoint_keeps_sum(self):
        # Grouping by the country alone merges several forums' edges.
        path = self.pair_edge_count_fixture()
        query = f"{path} WHERE f.d > 1 WITH c, count(m) AS n RETURN c.id, n ORDER BY c.id"
        self.assertEqual(self.execute(query), [[1,3],[2,3]])
        self.assertEqual(self.execute(query, True), [[1,3],[2,3]])

    def same_attribute_edge_fixture(self, parallel=False):
        self.execute("CREATE NODE TABLE P(id INT64, PRIMARY KEY(id))")
        self.execute("CREATE NODE TABLE Pl(id INT64, name STRING, PRIMARY KEY(id))")
        for t in ["L(FROM P TO Pl)", "O(FROM Pl TO Pl)", "K(FROM P TO P, d INT64)", "S(FROM P TO P, d INT64)"]:
            self.execute(f"CREATE REL TABLE {t}")
        # Countries 1 and 2 are different nodes with the same name 'X'.
        self.execute("CREATE (:Pl {id:1,name:'X'}),(:Pl {id:2,name:'X'}),(:Pl {id:3,name:'Y'}),"
                     "(:Pl {id:11,name:'t1'}),(:Pl {id:12,name:'t2'}),(:Pl {id:13,name:'t3'})")
        self.execute("CREATE (:P {id:1}),(:P {id:2}),(:P {id:3}),(:P {id:4}),(:P {id:5})")
        edges = [("Pl",11,"O","Pl",1,""),("Pl",12,"O","Pl",2,""),("Pl",13,"O","Pl",3,""),
                 ("P",1,"L","Pl",11,""),("P",2,"L","Pl",12,""),("P",3,"L","Pl",11,""),
                 ("P",4,"L","Pl",13,""),("P",5,"L","Pl",11,"")]
        # Optionally P1-P3 also has a parallel friendship outside the window.
        for a, b, d in [(1,2,5),(1,3,5),(3,2,5),(1,4,5),(3,5,5),(1,5,5)] + ([(1,3,50)] if parallel else []):
            edges.append(("P",a,"K","P",b,f" {{d:{d}}}"))
        for a, ai, rel, z, zi, props in edges:
            self.execute(f"MATCH(a:{a} {{id:{ai}}}),(z:{z} {{id:{zi}}}) CREATE(a)-[:{rel}{props}]->(z)")
        self.execute("FILL S() FROM (MATCH (a:P)-[:L]->(:Pl)-[:O]->(ca:Pl), (b:P)-[:L]->(:Pl)-[:O]->(cb:Pl), "
                     "(a)-[k:K]->(b) WHERE ca.name = cb.name RETURN a.id, b.id, k.d)")

    def test_same_attribute_edge_subset_reads_name_matched_friendships(self):
        # P2 lives in a different node named 'X'; the subset matches names,
        # so the triangle through P2 is kept, as in the original query.
        self.same_attribute_edge_fixture()
        query = self.same_attribute_triangle_query()
        evidence = self.compare(query, [[1,2,3],[1,3,5]], True)
        self.assertIn("same-attribute edge subset index", evidence)

    def test_same_attribute_edge_subset_declines_parallel_source_rows(self):
        # Maintenance marks a pair with several source rows unready, so the
        # rewrite is refused and the original expansion keeps both edges.
        self.same_attribute_edge_fixture(parallel=True)
        self.compare(self.same_attribute_triangle_query(), [[1,2,3],[1,3,5]], False)

    def same_attribute_triangle_query(self):
        window = "{0}.d >= 1 AND {0}.d <= 10"
        return ("MATCH (a:P)-[:L]->(:Pl)-[:O]->(c1:Pl {name:'X'}), (a)-[k1:K]-(b:P) "
                 f"WHERE a.id < b.id AND {window.format('k1')} WITH DISTINCT a, b "
                 "MATCH (b)-[:L]->(:Pl)-[:O]->(c2:Pl {name:'X'}) WITH DISTINCT a, b "
                 "MATCH (b)-[k2:K]-(c:P), (c)-[:L]->(:Pl)-[:O]->(c3:Pl {name:'X'}) "
                 f"WHERE b.id < c.id AND {window.format('k2')} WITH DISTINCT a, b, c "
                 f"MATCH (c)-[k3:K]-(a) WHERE {window.format('k3')} WITH DISTINCT a, b, c "
                 "RETURN a.id, b.id, c.id ORDER BY a.id, b.id, c.id")

    def test_same_attribute_edge_subset_needs_distinct_and_constraints(self):
        # Without DISTINCT the subset's witness duplicates would be counted;
        # without a constraint on b the subset would drop real friendships.
        self.same_attribute_edge_fixture()
        counted = ("MATCH (a:P)-[:L]->(:Pl)-[:O]->(c1:Pl {name:'X'}), (a)-[k:K]-(b:P), "
                   "(b)-[:L]->(:Pl)-[:O]->(c2:Pl {name:'X'}) RETURN count(*)")
        self.compare(counted, self.execute(counted), False)
        unconstrained = ("MATCH (a:P)-[:L]->(:Pl)-[:O]->(c1:Pl {name:'X'}), (a)-[k:K]-(b:P) "
                         "WITH DISTINCT a, b RETURN a.id, b.id ORDER BY a.id, b.id")
        self.compare(unconstrained, self.execute(unconstrained), False)

    def distinct_endpoint_path_fixture(self):
        self.execute("CREATE NODE TABLE Fo(id INT64, PRIMARY KEY(id))")
        self.execute("CREATE NODE TABLE Ps(id INT64, PRIMARY KEY(id))")
        self.execute("CREATE NODE TABLE Cm(id INT64, PRIMARY KEY(id))")
        for t in ["Ct(FROM Fo TO Ps)", "Rp(FROM Cm TO Ps, FROM Cm TO Cm)", "RF(FROM Cm TO Fo, FROM Ps TO Fo)"]:
            self.execute(f"CREATE REL TABLE {t}")
        self.execute("CREATE (:Fo {id:1}),(:Fo {id:2}),(:Ps {id:101}),(:Ps {id:102}),"
                     "(:Cm {id:1}),(:Cm {id:2}),(:Cm {id:3}),(:Cm {id:4})")
        # Cm3 reaches both forums; Cm4 reaches forum 1 over two paths.
        for a, ai, rel, z, zi in [("Fo",1,"Ct","Ps",101),("Fo",2,"Ct","Ps",102),("Cm",1,"Rp","Ps",101),
                ("Cm",2,"Rp","Cm",1),("Cm",3,"Rp","Ps",102),("Cm",3,"Rp","Cm",1),
                ("Cm",4,"Rp","Cm",1),("Cm",4,"Rp","Ps",101)]:
            self.execute(f"MATCH(a:{a} {{id:{ai}}}),(z:{z} {{id:{zi}}}) CREATE(a)-[:{rel}]->(z)")
        self.execute("FILL RF() FROM (MATCH (f:Fo)-[:Ct]->(p:Ps)<-[e:Rp*0..4294967295]-(m:Cm:Ps) "
                     "RETURN DISTINCT m.id, f.id)")
        return "MATCH (m:Cm:Ps)-[:Rp*0..]->(p:Ps)<-[:Ct]-(f:Fo)"

    def test_distinct_endpoint_path_reads_root_forum_edge(self):
        path = self.distinct_endpoint_path_fixture()
        query = f"{path} WITH DISTINCT m, f RETURN m.id, f.id ORDER BY m.id, f.id"
        evidence = self.compare(query, [[1,1],[2,1],[3,1],[3,2],[4,1],[101,1],[102,2]], True)
        self.assertIn("distinct endpoint path index", evidence)

    def test_distinct_endpoint_path_needs_private_chain_and_distinct(self):
        # The post is read, or witness paths are counted: keep the chain.
        path = self.distinct_endpoint_path_fixture()
        for query in [f"{path} WITH DISTINCT m, f, p RETURN m.id, f.id, p.id ORDER BY m.id, f.id, p.id",
                      f"{path} RETURN m.id, count(*) ORDER BY m.id"]:
            self.compare(query, self.execute(query), False)

    def partitioned_count_fixture(self):
        # The derived ROOT_POST carrier is single-valued per message; the
        # remaining functional hops are declared in the physical schema.
        for t in ["FORUM(id INT64, d INT64, PRIMARY KEY(id))", "POST(id INT64, PRIMARY KEY(id))",
                  "COMMENT(id INT64, PRIMARY KEY(id))", "PERSON(id INT64, PRIMARY KEY(id))"]:
            self.execute(f"CREATE NODE TABLE {t}")
        for t in ["CONTAINEROF(FROM FORUM TO POST, ONE_MANY)", "REPLYOF(FROM COMMENT TO POST, FROM COMMENT TO COMMENT)",
                  "HASCREATOR(FROM COMMENT TO PERSON, FROM POST TO PERSON, MANY_ONE)", "HASMEMBER(FROM FORUM TO PERSON)",
                  "RP(FROM COMMENT TO POST, FROM POST TO POST, MANY_ONE)", "MC(FROM FORUM TO PERSON, n INT64)"]:
            self.execute(f"CREATE REL TABLE {t}")
        self.execute("CREATE (:FORUM {id:1,d:5}),(:FORUM {id:2,d:5}),(:FORUM {id:3,d:0}),"
                     "(:POST {id:101}),(:POST {id:102}),(:POST {id:103}),"
                     "(:COMMENT {id:1}),(:COMMENT {id:2}),(:COMMENT {id:3}),(:COMMENT {id:4}),"
                     "(:PERSON {id:1}),(:PERSON {id:2}),(:PERSON {id:3})")
        for a, ai, rel, z, zi in [("FORUM",1,"CONTAINEROF","POST",101),("FORUM",2,"CONTAINEROF","POST",102),
                ("FORUM",3,"CONTAINEROF","POST",103),("COMMENT",1,"REPLYOF","POST",101),
                ("COMMENT",2,"REPLYOF","COMMENT",1),("COMMENT",3,"REPLYOF","POST",102),
                ("COMMENT",4,"REPLYOF","POST",103),("POST",101,"HASCREATOR","PERSON",1),
                ("POST",102,"HASCREATOR","PERSON",2),("POST",103,"HASCREATOR","PERSON",1),
                ("COMMENT",1,"HASCREATOR","PERSON",1),("COMMENT",2,"HASCREATOR","PERSON",2),
                ("COMMENT",3,"HASCREATOR","PERSON",1),("COMMENT",4,"HASCREATOR","PERSON",1),
                ("FORUM",1,"HASMEMBER","PERSON",1),("FORUM",1,"HASMEMBER","PERSON",2),
                ("FORUM",1,"HASMEMBER","PERSON",3),("FORUM",2,"HASMEMBER","PERSON",1),
                ("FORUM",3,"HASMEMBER","PERSON",2)]:
            self.execute(f"MATCH(a:{a} {{id:{ai}}}),(z:{z} {{id:{zi}}}) CREATE(a)-[:{rel}]->(z)")
        self.execute("FILL RP() FROM (MATCH (post:POST)<-[e:REPLYOF*0..4294967295]-(message:COMMENT:POST) "
                     "RETURN DISTINCT message.id, post.id)")
        self.execute("FILL MC() FROM (MATCH (forum:FORUM)-[:CONTAINEROF]->(:POST)<-[:RP]-"
                     "(message:COMMENT:POST)-[:HASCREATOR]->(person:PERSON) RETURN forum.id, person.id, count(*))")
        return ("MATCH (forum:FORUM) WHERE forum.d > 1 WITH forum, count(*) AS c "
                "ORDER BY c DESC, forum.id ASC LIMIT 10 WITH collect(forum) AS top "
                "UNWIND top AS mf MATCH (person:PERSON)<-[:HASMEMBER]-(mf) WITH DISTINCT top, person "
                "UNWIND top AS rf OPTIONAL MATCH (person)<-[:HASCREATOR]-(m:COMMENT:POST)-[:REPLYOF*0..]->"
                "(p:POST)<-[:CONTAINEROF]-(rf) WITH person, count(DISTINCT m) AS n "
                "RETURN person.id, n ORDER BY person.id")

    def test_partitioned_distinct_count_sums_per_forum_counts(self):
        # Forum 3 is not a top forum: its post and comment are not counted.
        # Person 3 has no message and keeps COUNT's 0.
        self.declare_schema_facts(LDBC_FACTS)
        query = self.partitioned_count_fixture()
        evidence = self.compare(query, [[1,3],[2,2],[3,0]], True)
        self.assertIn("partitioned distinct count index", evidence)

    def test_partitioned_distinct_count_uses_schema_with_legacy_switch_off(self):
        query = self.partitioned_count_fixture()
        with patch.dict(os.environ, {"NEUG_ASSUME_LDBC_CARDINALITY": "0"}):
            evidence = self.compare(query, [[1,3],[2,2],[3,0]], True)
        self.assertIn("partitioned distinct count index", evidence)

    def root_post_walk_count_fixture(self, multiplicity=""):
        # The group declaration covers both tables. Physical multiplicity alone
        # only limits outgoing edges within each individual table.
        for t in ["PERSON(id INT64, PRIMARY KEY(id))", "COMMENT(id INT64, PRIMARY KEY(id))",
                  "POST(id INT64, lang STRING, PRIMARY KEY(id))"]:
            self.execute(f"CREATE NODE TABLE {t}")
        for t in [f"REPLYOF(FROM COMMENT TO POST, FROM COMMENT TO COMMENT{multiplicity})",
                  "HASCREATOR(FROM COMMENT TO PERSON, FROM POST TO PERSON)",
                  "RP(FROM COMMENT TO POST, FROM POST TO POST, MANY_ONE)"]:
            self.execute(f"CREATE REL TABLE {t}")
        self.execute("CREATE (:POST {id:101,lang:'en'}),(:POST {id:102,lang:'fr'}),"
                     "(:COMMENT {id:1}),(:COMMENT {id:2}),(:COMMENT {id:3}),"
                     "(:PERSON {id:1}),(:PERSON {id:2}),(:PERSON {id:3})")
        for a, ai, rel, z, zi in [("COMMENT",1,"REPLYOF","POST",101),("COMMENT",2,"REPLYOF","COMMENT",1),
                ("COMMENT",3,"REPLYOF","POST",102),("POST",101,"HASCREATOR","PERSON",1),
                ("COMMENT",1,"HASCREATOR","PERSON",1),("COMMENT",2,"HASCREATOR","PERSON",2),
                ("COMMENT",3,"HASCREATOR","PERSON",2),("POST",102,"HASCREATOR","PERSON",2)]:
            self.execute(f"MATCH(a:{a} {{id:{ai}}}),(z:{z} {{id:{zi}}}) CREATE(a)-[:{rel}]->(z)")
        self.execute("FILL RP() FROM (MATCH (post:POST)<-[e:REPLYOF*0..4294967295]-(message:COMMENT:POST) "
                     "RETURN DISTINCT message.id, post.id)")
        return ("MATCH (person:PERSON) OPTIONAL MATCH (person)<-[:HASCREATOR]-(m:COMMENT:POST)-[:REPLYOF*0..]->"
                "(p:POST) WHERE p.lang = 'en' WITH person, count(m) AS n RETURN person.id, n ORDER BY person.id")

    def test_root_post_replaces_functional_reply_walk_under_count(self):
        # One walk per (message, root post): count(m) keeps its multiplicity.
        self.declare_schema_facts(LDBC_FACTS)
        query = self.root_post_walk_count_fixture()
        evidence = self.compare(query, [[1,2],[2,1],[3,0]], True)
        self.assertIn("keeps walk multiplicity under functional schema facts", evidence)

    def test_root_post_walk_count_requires_union_wide_multiplicity(self):
        # Each physical table is MANY_ONE; one comment may still have two parents.
        query = self.root_post_walk_count_fixture(", MANY_ONE")
        evidence = self.compare(query, [[1,2],[2,1],[3,0]], True)
        self.assertNotIn("keeps walk multiplicity", evidence)

    def test_root_post_walk_count_needs_declared_cardinality(self):
        # Without a declaration nothing proves the LDBC names functional.
        query = self.root_post_walk_count_fixture()
        with patch.dict(os.environ, {"NEUG_ASSUME_LDBC_CARDINALITY": "1"}):
            evidence = self.compare(query, [[1,2],[2,1],[3,0]], True)
        self.assertNotIn("keeps walk multiplicity", evidence)

    def test_conditional_optional_count_uses_exact_parameter_index(self):
        query = self.conditional_count_fixture()
        log = self.compare(query, [[1,4],[2,0],[3,1]], True)
        self.assertIn('Committed conditional optional count through matching FILL index', log)
        self.assertIn('beforeCount', log)
        self.execute("MATCH(m:M {id:1}),(p:P {id:1}) CREATE(m)-[:A]->(p)")
        self.compare(query, [[1,6],[2,0],[3,1]], True)
        self.execute("MATCH(m:M {id:1}) SET m.stamp=TIMESTAMP('2021-01-01')")
        self.compare(query, [[1,2],[2,0],[3,1]], True)
        self.compare(query.replace('MATCH(g:G)-[:K]->(p:P)', 'MATCH(g:G {id:99})-[:K]->(p:P)'), [], True)

    def test_conditional_optional_count_keeps_nullable_anchor_group(self):
        query = self.conditional_count_fixture()
        query = query.replace('MATCH(g:G)-[:K]->(p:P) WITH p',
            'MATCH(g:G) OPTIONAL MATCH(g)-[:K]->(p:P) WHERE p.id=99 WITH p')
        self.compare(query, [[None,0]], True)

    def test_conditional_optional_count_rejects_different_bound_or_weight(self):
        query = self.conditional_count_fixture()
        log = self.compare(query.replace("2020-01-01", "2021-01-01"), [[1,6],[2,0],[3,1]], False)
        self.assertNotIn('Committed conditional optional count', log)
        self.compare(query.replace('WITH p,sum(', 'WITH p,p.id+0 AS bucket,sum('), [[1,4],[2,0],[3,1]], False)
        self.compare(query.replace('m.stamp<TIMESTAMP', 'm.stamp<=TIMESTAMP'), [[1,6],[2,0],[3,1]], False)
        self.compare(query.replace('THEN 1 ELSE 0', 'THEN 2 ELSE 0'), [[1,8],[2,0],[3,2]], False)
        self.compare(query.replace('THEN 1 ELSE 0', 'THEN 1 ELSE 1'), [[1,6],[2,1],[3,1]], False)
        self.compare(query.replace('sum(CASE', 'sum(DISTINCT CASE'), self.execute(query.replace('sum(CASE', 'sum(DISTINCT CASE')), False)

    def test_conditional_optional_count_follows_parameter_index_refresh(self):
        query = self.conditional_count_fixture()
        self.compare(query, [[1,4],[2,0],[3,1]], True)
        for table, name, kind, properties in self.execute('CALL SHOW_INDEXES() RETURN *'):
            if table.upper() == 'P' and 'beforeCount' in properties:
                self.execute("CALL DROP_INDEX('P','" + name + "') RETURN *")
        self.execute("MATCH(p:P) SET p.beforeCount=0")
        self.execute("FILL P(beforeCount) FROM (MATCH(p:P)<-[:A]-(m:M:X) "
                     "WHERE m.stamp<TIMESTAMP('2021-01-01') RETURN p.id,count(m))")
        self.compare(query, [[1,4],[2,0],[3,1]], False)
        self.compare(query.replace('2020-01-01', '2021-01-01'), [[1,6],[2,0],[3,1]], True)

    def location_projection_fixture(self):
        for name, fields in [("P", ""), ("L", "name STRING,"), ("M", ""), ("X", "")]:
            self.execute(f"CREATE NODE TABLE {name}(id INT64,{fields} PRIMARY KEY(id))")
        for name, ends in [("LOC", "FROM P TO L"), ("PART", "FROM L TO L"),
                           ("K", "FROM P TO P"), ("AUTHOR", "FROM M TO P,FROM X TO P")]:
            self.execute(f"CREATE REL TABLE {name}({ends})")
        self.execute("CREATE (:P {id:1}),(:P {id:2}),(:P {id:3}),(:P {id:4}),"
                     "(:L {id:1,name:'city'}),(:L {id:2,name:'yes'}),"
                     "(:L {id:3,name:'othercity'}),(:L {id:4,name:'no'}),(:M {id:1}),(:X {id:1})")
        for a, ai, rel, z, zi in [("L",1,"PART","L",2),("L",3,"PART","L",4),
                ("P",1,"LOC","L",1),("P",2,"LOC","L",3),
                ("P",4,"K","P",1),("P",1,"K","P",2),("P",2,"K","P",3),
                ("M",1,"AUTHOR","P",1),("X",1,"AUTHOR","P",1)]:
            self.execute(f"MATCH(a:{a} {{id:{ai}}}),(z:{z} {{id:{zi}}}) CREATE(a)-[:{rel}]->(z)")
        self.execute("ALTER TABLE P ADD country STRING DEFAULT ''")
        self.execute("FILL P(country) FROM (MATCH(p:P)-[:LOC]->(:L)-[:PART]->(l:L) RETURN p.id,l.name)")

    def test_carried_projection_index_keeps_value_and_presence_filter(self):
        self.location_projection_fixture()
        prefix = "MATCH(s:P {id:4})-[path:K* SHORTEST 1..3]-(p:P) WITH DISTINCT p "
        self.compare(prefix + "MATCH(p)-[:LOC]->(:L)-[:PART]->(l:L) WHERE l.name='yes' RETURN p.id", [[1]], True)
        self.compare(prefix + "MATCH(p)-[:LOC]->(:L)-[:PART]->(l:L) WHERE l.name='' RETURN p.id ORDER BY p.id", [], True)

    def test_country_filter_keeps_shortest_paths_through_other_countries(self):
        self.location_projection_fixture()
        self.execute("MATCH(p:P {id:3}),(l:L {id:1}) CREATE(p)-[:LOC]->(l)")
        query = ("MATCH(s:P {id:4})-[path:K* SHORTEST 1..3]-(p:P) "
                 "WITH DISTINCT p MATCH(p)-[:LOC]->(:L)-[:PART]->(l:L) "
                 "WHERE l.name='yes' RETURN p.id ORDER BY p.id")
        self.compare(query, [[1], [3]], True)

    def assert_presence_guard(self, evidence, dropped):
        # The VLOG line exists only at GLOG_v>=1, as the README asks for.
        if int(os.environ.get("GLOG_v", "0")) >= 1:
            self.assertEqual("implies FILL row presence" in evidence, dropped, evidence[-3000:])

    def test_projection_literal_discharges_row_presence(self):
        # Keys without a source row store '' (P3, P4). A non-empty literal can
        # only match a key with a row, so the row-count guard is redundant.
        self.location_projection_fixture()
        query = "MATCH(p:P)-[:LOC]->(:L)-[:PART]->(l:L {name:'yes'}) RETURN p.id ORDER BY p.id"
        self.assert_presence_guard(self.compare(query, [[1]], True), True)
        where = "MATCH(p:P)-[:LOC]->(:L)-[:PART]->(l:L) WHERE l.name='yes' RETURN p.id ORDER BY p.id"
        self.assert_presence_guard(self.compare(where, [[1]], True), True)

    def test_projection_zero_literal_keeps_row_presence(self):
        self.location_projection_fixture()
        query = "MATCH(p:P)-[:LOC]->(:L)-[:PART]->(l:L {name:''}) RETURN p.id ORDER BY p.id"
        self.assert_presence_guard(self.compare(query, [], True), False)
        self.execute("ALTER TABLE P ADD countryId INT64 DEFAULT 0")
        self.execute("FILL P(countryId) FROM (MATCH(p:P)-[:LOC]->(:L)-[:PART]->(l:L) RETURN p.id,l.id)")
        ids = "MATCH(p:P)-[:LOC]->(:L)-[:PART]->(l:L) WHERE l.id={} RETURN p.id ORDER BY p.id"
        self.assert_presence_guard(self.compare(ids.format(0), [], True), False)
        self.assert_presence_guard(self.compare(ids.format(2), [[1]], True), True)

    def test_projection_parameter_keeps_row_presence(self):
        self.location_projection_fixture()
        query = "MATCH(p:P)-[:LOC]->(:L)-[:PART]->(l:L) WHERE l.name=$n RETURN p.id ORDER BY p.id"
        previous = os.environ.get("NEUG_DISABLE_INDEX_REWRITE")
        try:
            for rewrite in ("1", "0"):
                os.environ["NEUG_DISABLE_INDEX_REWRITE"] = rewrite
                # Same text twice: a plan cached for 'yes' must not serve ''.
                self.assertEqual(list(self.c.execute(query, parameters={"n": "yes"})), [[1]])
                self.assertEqual(list(self.c.execute(query, parameters={"n": ""})), [])
        finally:
            if previous is None:
                os.environ.pop("NEUG_DISABLE_INDEX_REWRITE", None)
            else:
                os.environ["NEUG_DISABLE_INDEX_REWRITE"] = previous

    def test_projection_disjunction_keeps_row_presence(self):
        self.location_projection_fixture()
        query = ("MATCH(p:P)-[:LOC]->(:L)-[:PART]->(l:L) WHERE l.name='yes' OR l.name='' "
                 "RETURN p.id ORDER BY p.id")
        self.assertEqual(self.execute(query), [[1]])
        self.assertEqual(self.execute(query, True), [[1]])

    def test_projection_literal_after_source_deletion_and_new_vertex(self):
        self.location_projection_fixture()
        query = "MATCH(p:P)-[:LOC]->(:L)-[:PART]->(l:L {name:'yes'}) RETURN p.id ORDER BY p.id"
        empty = "MATCH(p:P)-[:LOC]->(:L)-[:PART]->(l:L {name:''}) RETURN p.id ORDER BY p.id"
        self.execute("MATCH(p:P {id:1})-[e:LOC]->(:L) DELETE e")
        self.compare(query, [], True)
        self.compare(empty, [], True)
        self.execute("MATCH(:L {id:3})-[e:PART]->(:L {id:4}) DELETE e")
        self.compare("MATCH(p:P)-[:LOC]->(:L)-[:PART]->(l:L {name:'no'}) RETURN p.id", [], True)
        self.execute("MATCH(p:P {id:2}),(l:L {id:1}) CREATE(p)-[:LOC]->(l)")
        self.compare(query, [[2]], True)
        self.execute("CREATE (:P {id:9})")
        self.compare(empty, [], True)

    def test_property_filter_does_not_cross_limit(self):
        self.location_projection_fixture()
        query = ("MATCH(p:P) WITH p ORDER BY p.id LIMIT 1 "
                 "WITH DISTINCT p WHERE p.country='no' RETURN p.id")
        self.compare(query, [], False)

    def test_property_filter_after_optional_keeps_where_semantics(self):
        self.location_projection_fixture()
        query = ("MATCH(p:P) OPTIONAL MATCH(p)-[:K]->(q:P) "
                 "WITH DISTINCT p,q WHERE q.country='yes' "
                 "RETURN p.id,q.id ORDER BY p.id,q.id")
        self.compare(query, [[4, 1]], False)

    def test_projection_index_preserves_residual_distinct_union_count(self):
        self.location_projection_fixture()
        query = "MATCH(p:P)-[:LOC]->(:L)-[:PART]->(l:L),(p)<-[:AUTHOR]-(m:M:X) WHERE l.name='yes' RETURN p.id,count(DISTINCT m) ORDER BY p.id"
        self.compare(query, [[1,2]], True)
        self.execute("MATCH(m:M {id:1}),(p:P {id:1}) CREATE(m)-[:AUTHOR]->(p)")
        self.compare(query, [[1,2]], True)
        self.compare(query.replace("count(DISTINCT m)", "count(m)"), [[1,3]], False)
        # Hidden location identities cannot survive in a scalar point index.
        hidden = "MATCH(p:P)-[:LOC]->(city:L)-[:PART]->(l:L) WHERE l.name='yes' RETURN p.id,count(DISTINCT city) ORDER BY p.id"
        self.compare(hidden, [[1,1]], False)
        self.execute("MATCH(l:L {id:2}) SET l.name='renamed'")
        self.compare(query, [], True)

    def test_repeated_optional_aggregate_regions_keep_local_predicates(self):
        self.execute("CREATE NODE TABLE P(id INT64, cnt INT64 DEFAULT 0, PRIMARY KEY(id))")
        self.execute("CREATE NODE TABLE M(id INT64, value INT64, PRIMARY KEY(id))")
        self.execute("CREATE REL TABLE A(FROM M TO P)")
        self.execute("CREATE REL TABLE K(FROM P TO P)")
        self.execute("CREATE (:P {id:1}),(:P {id:2}),(:P {id:3})")
        for mid, value, pid in [(1,2,1),(2,0,1),(3,3,2),(4,4,2)]:
            self.execute(f"MATCH(p:P {{id:{pid}}}) CREATE(m:M {{id:{mid},value:{value}}})-[:A]->(p)")
        for src, dst in [(1,2),(1,2),(2,3)]:
            self.execute(f"MATCH(p:P {{id:{src}}}),(f:P {{id:{dst}}}) CREATE(p)-[:K]->(f)")
        self.execute("FILL P(cnt) FROM (MATCH(p:P)<-[:A]-(m:M) WHERE m.value>1 RETURN p.id,count(m))")
        query = ("MATCH(p:P) OPTIONAL MATCH(p)<-[:A]-(m:M) WHERE m.value>1 "
                 "WITH p,count(m) AS mc OPTIONAL MATCH(p)-[:K]->(f:P) "
                 "WITH p,mc,f OPTIONAL MATCH(f)<-[:A]-(fm:M) WHERE fm.value>1 "
                 "WITH p,mc,f,count(fm) AS fc RETURN p.id,mc,f.id,fc ORDER BY p.id,f.id")
        evidence = self.compare(query, [[1,1,2,4],[2,2,3,0],[3,0,None,0]], True)
        self.assertGreaterEqual(evidence.count("Successfully applied"), 2)
        self.compare(query.replace("m.value>1", "m.value>2", 1),
                     [[1,0,2,4],[2,2,3,0],[3,0,None,0]], True)

    def optional_fixture(self):
        for label in ["A", "B", "P"]:
            self.execute(f"CREATE NODE TABLE {label}(id INT64, PRIMARY KEY(id))")
        for rel in ["L", "R"]:
            self.execute(f"CREATE REL TABLE GROUP {rel}(FROM P TO A, FROM P TO B)")
        self.execute("CREATE (:A {id:1}), (:A {id:2}), (:B {id:1}), (:P {id:1}), (:P {id:2})")
        for label, rel, count in [("A", "L", 2), ("A", "R", 3), ("B", "L", 1)]:
            for _ in range(count):
                self.execute(f"MATCH (p:P {{id:1}}), (a:{label} {{id:1}}) CREATE (p)-[:{rel}]->(a)")
        for label in ["A", "B"]:
            for rel, col in [("L", "likes"), ("R", "replies")]:
                self.execute(f"ALTER TABLE {label} ADD {col} INT64 DEFAULT 0")
                self.execute(f"FILL {label}({col}) FROM (MATCH (a:{label})<-[:{rel}]-(p:P) RETURN a.id, count(p))")

    def test_optional_product_keeps_parallel_edges_and_union_identities(self):
        self.optional_fixture()
        self.compare("MATCH (a:A:B) OPTIONAL MATCH (a)<-[:L]-(p:P) OPTIONAL MATCH (a)<-[:R]-(q:P) RETURN count(*)", [[8]], True)

    def test_optional_shared_leaf_declines_independence(self):
        self.optional_fixture()
        query = "MATCH (a:A:B) OPTIONAL MATCH (a)<-[:L]-(p:P) OPTIONAL MATCH (a)<-[:R]-(p) RETURN count(*)"
        self.compare(query, self.execute(query), False)

    def test_optional_empty_carrier_returns_zero(self):
        self.optional_fixture()
        self.compare("MATCH (a:A:B) WHERE a.id = 999 OPTIONAL MATCH (a)<-[:L]-(p:P) OPTIONAL MATCH (a)<-[:R]-(q:P) RETURN count(*)", [[0]], True)

    def test_optional_paired_sum_keeps_null_on_empty_input(self):
        # FinBench TCR7 stores COUNT and SUM together. A missing optional
        # match has COUNT=0 and SUM=NULL, even when the stored SUM defaults to 0.
        self.execute("CREATE NODE TABLE Account(id INT64, PRIMARY KEY(id))")
        self.execute("CREATE REL TABLE Transfer(FROM Account TO Account, amount DOUBLE)")
        self.execute("CREATE (:Account {id:1}),(:Account {id:2}),(:Account {id:3}),"
                     "(:Account {id:4}),(:Account {id:5})")
        self.execute("MATCH (a:Account {id:1}),(b:Account {id:3}),"
                     "(c:Account {id:4}),(d:Account {id:5}) "
                     "CREATE (b)-[:Transfer {amount:4.0}]->(a),"
                     "(a)-[:Transfer {amount:2.0}]->(b),"
                     "(b)-[:Transfer {amount:3.0}]->(c),"
                     "(d)-[:Transfer {amount:6.0}]->(b)")
        for column, kind in [("tcr7InCount", "INT64"), ("tcr7OutCount", "INT64"),
                             ("tcr7InAmount", "DOUBLE"), ("tcr7OutAmount", "DOUBLE")]:
            self.execute(f"ALTER TABLE Account ADD {column} {kind} DEFAULT 0")
        self.execute("FILL Account(tcr7InCount,tcr7InAmount) FROM ("
                     "MATCH (:Account)-[edge:Transfer]->(account:Account) "
                     "WHERE edge.amount > 0.0 "
                     "RETURN account.id,count(edge),sum(edge.amount))")
        self.execute("FILL Account(tcr7OutCount,tcr7OutAmount) FROM ("
                     "MATCH (account:Account)-[edge:Transfer]->(:Account) "
                     "WHERE edge.amount > 0.0 "
                     "RETURN account.id,count(edge),sum(edge.amount))")
        def query(key):
            return (f"MATCH (mid:Account {{id:{key}}}) "
                    "OPTIONAL MATCH (src:Account)-[edge1:Transfer]->(mid) "
                    "WHERE edge1.amount > 0.0 "
                    "WITH mid,count(edge1) AS inCount,sum(edge1.amount) AS inAmount "
                    "OPTIONAL MATCH (mid)-[edge2:Transfer]->(dst:Account) "
                    "WHERE edge2.amount > 0.0 "
                    "WITH inCount,inAmount,count(edge2) AS outCount,sum(edge2.amount) AS outAmount "
                    "RETURN inCount*outCount AS numSrc,inCount*outCount AS numDst,"
                    "round(1.0*inAmount*outCount/(outAmount*inCount),3) AS ratio")
        self.compare(query(1), [[1,1,2.0]], True)
        self.compare(query(2), [[0,0,None]], True)
        self.compare(query(4), [[0,0,None]], True)  # incoming only
        self.compare(query(5), [[0,0,None]], True)  # outgoing only

    def pipeline_fixture(self):
        self.execute("CREATE NODE TABLE N(id INT64, PRIMARY KEY(id))")
        self.execute("CREATE NODE TABLE L(id INT64, amount DOUBLE, PRIMARY KEY(id))")
        self.execute("CREATE REL TABLE R(FROM N TO N)")
        self.execute("CREATE REL TABLE A(FROM N TO L)")
        self.execute("CREATE (:N {id:1}), (:N {id:2}), (:N {id:3}), (:N {id:4}), (:L {id:1, amount:10.125}), (:L {id:2, amount:2.5})")
        for target in [2, 2, 3]:
            self.execute(f"MATCH (a:N {{id:1}}), (b:N {{id:{target}}}) CREATE (a)-[:R]->(b)")
        for target in [2, 3]:
            self.execute(f"MATCH (b:N {{id:{target}}}), (l:L) CREATE (b)-[:A]->(l)")
        self.execute("ALTER TABLE N ADD total DOUBLE DEFAULT 0.0")
        self.execute("ALTER TABLE N ADD cnt INT64 DEFAULT 0")
        self.execute("FILL N(total,cnt) FROM (MATCH (s:N)-[:R]->(b:N) WITH DISTINCT s,b MATCH (b)-[:A]->(l:L) WITH DISTINCT s,l RETURN s.id,sum(l.amount),count(l))")

    def test_fixed_anchor_complete_pipeline_and_missing_groups(self):
        self.pipeline_fixture()
        for key, expected in [(1, [[12.625, 2]]), (4, [[0.0, 0]]), (999, [[0.0, 0]])]:
            query = f"MATCH (s:N {{id:{key}}})-[:R]->(b:N) WITH DISTINCT b MATCH (b)-[:A]->(l:L) WITH DISTINCT l RETURN round(sum(l.amount),3),count(l)"
            self.compare(query, expected, True)

    def test_fixed_anchor_conjunctive_filters(self):
        self.pipeline_fixture()
        tail = (" WITH DISTINCT b MATCH (b)-[:A]->(l:L) WITH DISTINCT l"
                " RETURN round(sum(l.amount),3),count(l)")
        for predicates in ("s.id < b.id AND b.id < 3 AND s.id > 0",
                           "s.id = 1 AND b.id < 3 AND b.id > 0"):
            query = "MATCH (s:N)-[:R]->(b:N) WHERE " + predicates + tail
            self.compare(query, [[12.625, 2]], False)

    def test_pipeline_changed_distinct_boundary_declines(self):
        self.pipeline_fixture()
        query = "MATCH (s:N {id:1})-[:R]->(b:N) WITH b MATCH (b)-[:A]->(l:L) WITH l RETURN round(sum(l.amount),3),count(l)"
        self.compare(query, [[37.875, 6]], False)

    def test_directional_pair_count_parallel_and_self_loop(self):
        self.execute("CREATE NODE TABLE N(id INT64, PRIMARY KEY(id))")
        self.execute("CREATE REL TABLE K(FROM N TO N, fwd INT64 DEFAULT 0, rev INT64 DEFAULT 0)")
        self.execute("CREATE REL TABLE E(FROM N TO N)")
        self.execute("CREATE (:N {id:1}), (:N {id:2})")
        for label, a, b, count in [("K",1,2,2),("K",2,1,1),("K",1,1,1),("E",1,2,3),("E",2,1,2),("E",1,1,4)]:
            for _ in range(count):
                self.execute(f"MATCH (a:N {{id:{a}}}), (b:N {{id:{b}}}) CREATE (a)-[:{label}]->(b)")
        self.execute("FILL K(fwd) FROM (MATCH (a:N)-[:K]->(b:N) WITH a,b MATCH (a)-[e:E]->(b) RETURN a.id,b.id,count(e))")
        self.execute("FILL K(rev) FROM (MATCH (a:N)-[:K]->(b:N) WITH a,b MATCH (b)-[e:E]->(a) RETURN a.id,b.id,count(e))")
        query = "MATCH (a:N)-[:K]-(b:N), (a)-[e:E]->(b) RETURN count(*)"
        self.compare(query, [[23]], True)
        presence = "MATCH (a:N)-[k:K]-(b:N) OPTIONAL MATCH (a)-[e:E]->(b) WITH a,b,k,count(e) AS c WITH a,b,k,CASE WHEN c=0 THEN 0 ELSE 7 END AS score RETURN a.id,b.id,score ORDER BY a.id,b.id,score"
        self.compare(presence, self.execute(presence), True)
        exact = "MATCH (a:N)-[k:K]-(b:N) OPTIONAL MATCH (a)-[e:E]->(b) WITH a,b,k,count(e) AS c RETURN a.id,b.id,c ORDER BY a.id,b.id,c"
        self.compare(exact, self.execute(exact), False)


    def excluded_endpoint_fixture(self):
        self.execute("CREATE NODE TABLE N(id INT64, total INT64 DEFAULT 0, PRIMARY KEY(id))")
        self.execute("CREATE NODE TABLE T(id INT64, PRIMARY KEY(id))")
        self.execute("CREATE REL TABLE K(FROM N TO N)")
        self.execute("CREATE REL TABLE I(FROM N TO T)")
        self.execute("CREATE (:N {id:1}), (:N {id:2}), (:N {id:3}), (:T {id:1}), (:T {id:2})")
        for a,b in [(1,1),(1,2),(1,2),(2,3)]:
            self.execute(f"MATCH (a:N {{id:{a}}}), (b:N {{id:{b}}}) CREATE (a)-[:K]->(b)")
        for a,t in [(1,1),(1,2),(2,1)]:
            self.execute(f"MATCH (a:N {{id:{a}}}), (t:T {{id:{t}}}) CREATE (a)-[:I]->(t)")
        self.execute("FILL N(total) FROM (MATCH (b:N)-[:K]-(c:N)-[:I]->(t:T) RETURN b.id,count(t))")
        return ("MATCH (c:N)-[:I]->(t:T) WITH c,count(t) AS interests "
                "MATCH (a:N)-[:K]-(b:N)-[:K]-(c) WHERE id(a) <> id(c) RETURN ")

    def test_excluded_endpoint_count_parallel_edges_and_self_loop(self):
        query = self.excluded_endpoint_fixture() + "sum(interests)"
        self.compare(query, self.execute(query), True)

    def test_excluded_endpoint_count_zero_guard(self):
        # LSQB Q6 form. Walks back to the origin go through the parallel 1-2
        # edges and the self-loop, so the correction uses pair multiplicity.
        prefix = self.excluded_endpoint_fixture()
        guarded = prefix + "CASE WHEN count(*) = 0 THEN 0 ELSE sum(interests) END AS total"
        self.compare(guarded, [[16]], True)
        other = prefix + "CASE WHEN count(*) = 0 THEN 1 ELSE sum(interests) END AS total"
        self.compare(other, [[16]], False)
        self.execute("MATCH (:N)-[i:I]->(:T) DELETE i")
        self.compare(guarded, [[0]], True)
        self.compare(other, [[1]], False)

    def test_distinct_presence_filter_keeps_overlapping_witnesses(self):
        self.execute("CREATE NODE TABLE P(id INT64, likes INT64, PRIMARY KEY(id))")
        self.execute("CREATE NODE TABLE M(id INT64, PRIMARY KEY(id))")
        self.execute("CREATE REL TABLE A(FROM M TO P)")
        self.execute("CREATE REL TABLE L(FROM P TO M)")
        self.execute("CREATE (:P {id:1}), (:P {id:2}), (:P {id:3}), (:M {id:1})")
        for author in [1,1,2]:
            self.execute(f"MATCH (m:M), (p:P {{id:{author}}}) CREATE (m)-[:A]->(p)")
        for _ in range(2):
            self.execute("MATCH (m:M), (p:P {id:3}) CREATE (p)-[:L]->(m)")
        self.execute("FILL P(likes) FROM (MATCH (p:P)<-[:A]-(m:M)<-[:L]-(q:P) RETURN p.id,count(q))")
        self.compare("MATCH (p:P) OPTIONAL MATCH (p)<-[:A]-(m:M)<-[like:L]-(q:P) RETURN count(DISTINCT like)", [[2]], True)

    def test_distinct_suffix_prefix_dedup_keeps_shared_witnesses(self):
        self.execute('CREATE NODE TABLE G(id INT64, PRIMARY KEY(id))')
        self.execute('CREATE NODE TABLE P(id INT64, likes INT64, PRIMARY KEY(id))')
        self.execute('CREATE NODE TABLE M(id INT64, PRIMARY KEY(id))')
        self.execute('CREATE REL TABLE K(FROM G TO P)')
        self.execute('CREATE REL TABLE A(FROM M TO P)')
        self.execute('CREATE REL TABLE L(FROM P TO M)')
        self.execute('CREATE (:G {id:1}),(:G {id:2}),(:G {id:3}),(:P {id:1}),(:P {id:2}),(:P {id:3}),(:M {id:1}),(:M {id:2})')
        for group, person in [(1,1),(1,1),(1,2),(3,2)]:
            self.execute(f'MATCH(g:G {{id:{group}}}),(p:P {{id:{person}}}) CREATE(g)-[:K]->(p)')
        for message, person in [(1,1),(1,1),(1,2),(2,1)]:
            self.execute(f'MATCH(m:M {{id:{message}}}),(p:P {{id:{person}}}) CREATE(m)-[:A]->(p)')
        for message in [1,1,2]:
            self.execute(f'MATCH(p:P {{id:3}}),(m:M {{id:{message}}}) CREATE(p)-[:L]->(m)')
        self.execute('FILL P(likes) FROM (MATCH(p:P)<-[:A]-(m:M)<-[:L]-(q:P) RETURN p.id,count(q))')
        query = 'MATCH(g:G) OPTIONAL MATCH(g)-[:K]->(p:P) OPTIONAL MATCH(p)<-[:A]-(m:M)<-[edge:L]-(q:P) RETURN g.id,count(DISTINCT edge) AS c ORDER BY g.id'
        evidence = self.compare(query, [[1,3],[2,0],[3,2]], True)
        self.assertIn('Deduplicated group/anchor prefix', evidence)
        self.assertIn('OptionalSuffixDistinctCountOpr', evidence)
        ordinary = query.replace('count(DISTINCT edge)', 'count(edge)')
        self.compare(ordinary, self.execute(ordinary), False)
        empty = query.replace('MATCH(g:G)', 'MATCH(g:G {id:99})').replace('g.id,count(DISTINCT edge) AS c ORDER BY g.id', 'count(DISTINCT edge) AS c')
        self.compare(empty, [[0]], True)
        self.execute('MATCH(q:P {id:3})-[edge:L]->(m:M {id:1}) DELETE edge')
        self.compare(query, [[1,1],[2,0],[3,0]], True)

    def test_distinct_index_rollup_checks_disjointness_each_execution(self):
        self.execute('CREATE NODE TABLE G(id INT64, PRIMARY KEY(id))')
        self.execute('CREATE NODE TABLE P(id INT64, likes INT64, PRIMARY KEY(id))')
        for label in ['M','X']:
            self.execute(f'CREATE NODE TABLE {label}(id INT64, PRIMARY KEY(id))')
        self.execute('CREATE REL TABLE K(FROM G TO P)')
        self.execute('CREATE REL TABLE A(FROM M TO P, FROM X TO P)')
        self.execute('CREATE REL TABLE L(FROM P TO M, FROM P TO X)')
        self.execute('CREATE (:G {id:1}),(:P {id:1}),(:P {id:2}),(:P {id:3}),(:M {id:1}),(:M {id:2}),(:X {id:1})')
        for person in [1,2]:
            self.execute(f'MATCH(g:G),(p:P {{id:{person}}}) CREATE(g)-[:K]->(p)')
        for label,message,person in [('M',1,1),('M',2,2),('X',1,2)]:
            self.execute(f'MATCH(m:{label} {{id:{message}}}),(p:P {{id:{person}}}) CREATE(m)-[:A]->(p)')
        for label,message in [('M',1),('M',1),('M',2),('X',1)]:
            self.execute(f'MATCH(p:P {{id:3}}),(m:{label} {{id:{message}}}) CREATE(p)-[:L]->(m)')
        self.execute('FILL P(likes) FROM (MATCH(p:P)<-[:A]-(m:M:X)<-[:L]-(q:P) RETURN p.id,count(q))')
        query = 'MATCH(g:G) OPTIONAL MATCH(g)-[:K]->(p:P) OPTIONAL MATCH(p)<-[:A]-(m:M:X)<-[edge:L]-(q:P) RETURN g.id,count(DISTINCT edge) AS c ORDER BY g.id'
        evidence = self.compare(query, [[1,4]], True)
        self.assertIn('Verified disjoint suffix index count rollup', evidence)
        # A narrower label set cannot use the full stored count.
        self.assertEqual(self.execute(query.replace('(m:M:X)', '(m:M)'), True), [[1,3]])
        self.execute('MATCH(m:M {id:1}),(p:P {id:2}) CREATE(m)-[:A]->(p)')
        evidence = self.compare(query, [[1,4]], True)
        self.assertNotIn('Verified disjoint suffix index count rollup', evidence)
        self.execute('MATCH(m:M {id:1}),(p:P {id:1}) CREATE(m)-[:A]->(p)')
        evidence = self.compare(query, [[1,4]], True)
        self.assertNotIn('Verified disjoint suffix index count rollup', evidence)

    def test_reused_optional_scan_retains_shared_node_on_filter(self):
        self.execute('CREATE NODE TABLE N(id INT64, value INT64, PRIMARY KEY(id))')
        self.execute('CREATE REL TABLE E(FROM N TO N)')
        self.execute('CREATE (:N {id:1,value:1}),(:N {id:2,value:0}),(:N {id:3}),(:N {id:4,value:2})')
        for a,b in [(1,2),(1,2),(2,3),(3,4)]:
            self.execute(f'MATCH(a:N {{id:{a}}}),(b:N {{id:{b}}}) CREATE(a)-[:E]->(b)')
        prefix = 'MATCH(a:N) WITH DISTINCT a OPTIONAL MATCH(a)-[:E]->(b:N) WHERE '
        self.compare(prefix+'a.value>0 RETURN a.id,count(b) AS c ORDER BY a.id', [[1,2],[2,0],[3,0],[4,0]], False)
        # Omitted INT64 values use the storage default 0, verified against the
        # pre-change runtime; nullable anchors are covered by the suffix test.
        self.assertEqual(self.execute('MATCH(n:N {id:3}) RETURN n.value'), [[0]])
        self.compare(prefix+'a.value IS NULL RETURN a.id,count(b) AS c ORDER BY a.id', [[1,0],[2,0],[3,0],[4,0]], False)
        self.compare(prefix+'a.value=0 OR b.id=4 RETURN a.id,count(b) AS c ORDER BY a.id', [[1,0],[2,1],[3,1],[4,0]], False)

    def test_pair_rollup_fuses_parenthesized_null_property(self):
        self.execute('CREATE NODE TABLE P(id INT64, PRIMARY KEY(id))')
        self.execute('CREATE NODE TABLE M(id INT64, likes INT64, replies INT64, PRIMARY KEY(id))')
        self.execute('CREATE REL TABLE A(FROM M TO P)')
        self.execute('CREATE REL TABLE L(FROM P TO M)')
        self.execute('CREATE REL TABLE R(FROM M TO M)')
        self.execute('CREATE (:P {id:1}),(:P {id:2}),(:M {id:1}),(:M {id:2}),(:M {id:3})')
        for message, person in [(1,1),(1,1),(2,1),(3,2)]:
            self.execute(f'MATCH(m:M {{id:{message}}}),(p:P {{id:{person}}}) CREATE(m)-[:A]->(p)')
        for _ in range(2):
            self.execute('MATCH(p:P {id:2}),(m:M {id:1}) CREATE(p)-[:L]->(m)')
            self.execute('MATCH(m:M {id:2}),(n:M {id:1}) CREATE(m)-[:R]->(n)')
        self.execute('FILL M(likes) FROM (MATCH(m:M)<-[:L]-(p:P) RETURN m.id,count(p))')
        self.execute('FILL M(replies) FROM (MATCH(m:M)<-[:R]-(n:M) RETURN m.id,count(n))')
        query = 'MATCH(m:M)-[:A]->(p:P) OPTIONAL MATCH(m)<-[:L]-(q:P) WITH p,m,count(q) AS likes OPTIONAL MATCH(m)<-[:R]-(n:M) WITH p,m,likes,count(n) AS replies WITH p,count(m) AS messages,sum(likes) AS likes,sum(replies) AS replies RETURN p.id,messages,likes,replies ORDER BY p.id'
        evidence = self.compare(query, [[1,2,4,2],[2,1,0,0]], True)
        self.assertIn('VertexPairRollupOpr', evidence)

    def test_filtered_neighbor_weight_sum_preserves_parallel_edges(self):
        self.execute("CREATE NODE TABLE M(id INT64, PRIMARY KEY(id))")
        self.execute("CREATE NODE TABLE C(id INT64, PRIMARY KEY(id))")
        self.execute("CREATE NODE TABLE T(id INT64, PRIMARY KEY(id))")
        self.execute("CREATE REL TABLE H(FROM M TO T, FROM C TO T)")
        self.execute("CREATE REL TABLE R(FROM C TO M, FROM C TO C)")
        self.execute("CREATE (:M {id:1}),(:C {id:1}),(:C {id:2}),(:T {id:1}),(:T {id:2}),(:T {id:3})")
        for label, source, target, count in [('M',1,1,2),('M',1,2,1),('C',1,1,1),('C',1,3,2),('C',2,2,1)]:
            for _ in range(count):
                self.execute(f"MATCH(a:{label} {{id:{source}}}),(b:T {{id:{target}}}) CREATE(a)-[:H]->(b)")
        for label, source, target, count in [('M',1,1,2),('M',2,1,1),('C',2,1,1)]:
            for _ in range(count):
                self.execute(f"MATCH(a:C {{id:{source}}}),(b:{label} {{id:{target}}}) CREATE(a)-[:R]->(b)")
        self.execute("CREATE REL TABLE W(FROM M TO T, FROM C TO T, total INT64)")
        for label in ['M','C']:
            self.execute(f"FILL W_{label}_T() FROM (MATCH(m:{label})<-[:R]-(c:C)-[:H]->(t:T) RETURN m.id,t.id,count(*) AS total)")
        query = "MATCH(t1:T)<-[:H]-(m:M:C)<-[:R]-(c:C)-[:H]->(t2:T) WHERE id(t1)<>id(t2) RETURN count(*)"
        expected = self.execute(query)
        evidence = self.compare(query, expected, True)
        self.assertIn('Fused filtered neighbor expansion and edge-weight SUM', evidence)
        # Changing stored materialization multiplicities must not deduplicate.
        self.execute("MATCH(c:C {id:2}),(m:M {id:1}) CREATE(c)-[:R]->(m)")
        self.compare(query, self.execute(query), True)
        empty = query.replace('WHERE id(t1)', 'WHERE m.id=999 AND id(t1)')
        self.compare(empty, [[0]], True)

    def test_neighbor_predicate_memo_is_per_execution(self):
        self.execute("CREATE NODE TABLE A(id INT64, PRIMARY KEY(id))")
        self.execute("CREATE NODE TABLE N(id INT64, score INT64, name STRING, PRIMARY KEY(id))")
        self.execute("CREATE REL TABLE E(FROM A TO N)")
        self.execute("CREATE NODE TABLE T(id INT64, PRIMARY KEY(id))")
        self.execute("CREATE REL TABLE R(FROM T TO A)")
        self.execute("CREATE(:T {id:1})")
        self.execute("CREATE (:N {id:1,score:1,name:'keep'}),(:N {id:2,score:0,name:'keep'}),(:N {id:3,score:1,name:'drop'})")
        self.execute("CREATE " + ",".join(f"(:A {{id:{i}}})" for i in range(1,601)))
        self.execute("CREATE " + ",".join(f"(:N {{id:{i}}})" for i in range(4,1001)))
        self.execute("MATCH(t:T),(a:A) CREATE(t)-[:R]->(a)")
        self.execute("CREATE " + ",".join(f"(:T {{id:{i}}})" for i in range(2,1001)))
        for i in range(1,601):
            self.execute(f"MATCH(a:A {{id:{i}}}),(n:N {{id:{1+i%3}}}) CREATE(a)-[:E]->(n)")
        self.execute("MATCH(a:A {id:1}),(n:N {id:1}) CREATE(a)-[:E]->(n)")
        self.execute("MATCH(a:A {id:1}),(n:N {id:4}) CREATE(a)-[:E]->(n)")
        query = "MATCH(t:T {id:1})-[:R]->(a:A)-[:E]->(n:N) WHERE n.score>0 AND n.name='keep' RETURN count(*)"
        self.assertEqual(self.execute("MATCH(a:A)-[:E]->(n:N) RETURN n.id,count(*) ORDER BY n.id"), [[1,201],[2,200],[3,200],[4,1]])
        evidence=self.compare(query, [[201]], False)
        self.assertIn('Memoized deterministic neighbor predicate',evidence)
        self.execute("MATCH(n:N {id:2}) SET n.score=2")
        self.assertEqual(self.execute("MATCH(n:N {id:2}) RETURN n.score,n.name"), [[2,"keep"]])
        self.compare(query, [[401]], False)
        self.execute("MATCH(n:N {id:1}) SET n.name='drop'")
        self.compare(query, [[200]], False)
        self.compare(query.replace('n.score>0','n.score>9'), [[0]], False)
        old=os.environ.get('NEUG_DISABLE_VERTEX_PREDICATE_MEMO')
        try:
            os.environ['NEUG_DISABLE_VERTEX_PREDICATE_MEMO']='1'
            self.assertEqual(self.execute(query), [[200]])
        finally:
            if old is None:os.environ.pop('NEUG_DISABLE_VERTEX_PREDICATE_MEMO',None)
            else:os.environ['NEUG_DISABLE_VERTEX_PREDICATE_MEMO']=old

    def test_recursive_endpoint_inner_join_filter(self):
        self.execute("CREATE NODE TABLE N(id INT64, category STRING, PRIMARY KEY(id))")
        self.execute("CREATE REL TABLE E(FROM N TO N)")
        self.execute("CREATE REL TABLE F(FROM N TO N)")
        self.execute("CREATE (:N {id:1}),(:N {id:2,category:'keep'}),(:N {id:3,category:'drop'}),(:N {id:4}),(:N {id:5,category:'keep'})")
        for a,b in [(1,2),(2,3),(3,4),(2,5)]:
            self.execute(f"MATCH(a:N {{id:{a}}}),(b:N {{id:{b}}}) CREATE(a)-[:E]->(b)")
        for a,b in [(2,1),(2,1),(3,1),(4,1),(5,1)]:
            self.execute(f"MATCH(a:N {{id:{a}}}),(b:N {{id:{b}}}) CREATE(a)-[:F]->(b)")
        query = "MATCH(s:N {id:1}) WITH s MATCH(s)-[p:E* SHORTEST 1..3]->(a:N) WITH DISTINCT a MATCH(a)-[:F]->(b:N) WHERE a.category='keep' RETURN a.id,b.id ORDER BY a.id,b.id"
        self.compare(query, [[2,1],[2,1],[5,1]], False)
        self.compare(query.replace("'keep'", "'missing'"), [], False)

    def test_relation_property_sum_uses_typed_argument(self):
        self.execute("CREATE NODE TABLE N(id INT64, PRIMARY KEY(id))")
        self.execute("CREATE REL TABLE E(FROM N TO N, amount DOUBLE)")
        self.execute("CREATE (:N {id:1}), (:N {id:2}), (:N {id:3})")
        for amount in [1.25, 2.5]:
            self.execute(f"MATCH (a:N {{id:1}}), (b:N {{id:2}}) CREATE (a)-[:E {{amount:{amount}}}]->(b)")
        self.execute("CREATE REL TABLE S(FROM N TO N, total DOUBLE)")
        self.execute("FILL S() FROM (MATCH (source:N)-[edge:E]->(destination:N) RETURN source.id,destination.id,sum(edge.amount) AS total)")
        self.compare("MATCH (u:N)-[renamed:E]->(v:N) RETURN v.id,round(sum(renamed.amount),3) ORDER BY v.id", [[2,3.75]], True)
        query = "MATCH (u:N)-[renamed:E]->(v:N) WHERE renamed.amount > 2.0 RETURN v.id,round(sum(renamed.amount),3) ORDER BY v.id"
        self.compare(query, [[2,2.5]], False)

    def test_join_key_filter_preserves_duplicates_and_nulls(self):
        self.execute('CREATE NODE TABLE N(id INT64, category STRING, PRIMARY KEY(id))')
        self.execute('CREATE REL TABLE E(FROM N TO N)')
        self.execute("CREATE (:N {id:1,category:'keep'}),(:N {id:2,category:'drop'}),(:N {id:3}),(:N {id:4,category:'keep'})")
        for left, right in [(1,2),(1,2),(2,3),(4,3)]:
            self.execute(f'MATCH (a:N {{id:{left}}}),(b:N {{id:{right}}}) CREATE (a)-[:E]->(b)')
        self.compare("MATCH (a:N {category:'keep'}) WITH DISTINCT a MATCH (a)-[:E]->(b:N) RETURN a.id,b.id ORDER BY a.id,b.id", [[1,2],[1,2],[4,3]], False)
        self.compare("MATCH (a:N {category:'keep'}) WITH DISTINCT a OPTIONAL MATCH (a)<-[:E]-(b:N) RETURN a.id,count(b) ORDER BY a.id", [[1,0],[4,0]], False)
        self.compare("MATCH (a:N {category:'absent'}) WITH DISTINCT a MATCH (a)-[:E]->(b:N) RETURN count(b)", [[0]], False)

    def test_filtered_distinct_node_count_having(self):
        self.execute('CREATE NODE TABLE N(id INT64, PRIMARY KEY(id))')
        for label in ['M', 'X']:
            self.execute(f'CREATE NODE TABLE {label}(id INT64, day INT64, PRIMARY KEY(id))')
        self.execute('CREATE REL TABLE E(FROM M TO N, FROM X TO N)')
        self.execute('CREATE (:N {id:1}),(:N {id:2}),(:N {id:3}),(:M {id:1,day:1}),(:X {id:1,day:1}),(:M {id:2,day:2})')
        for label, message, person in [('M',1,1),('M',1,1),('X',1,1),('M',2,2)]:
            self.execute(f'MATCH(m:{label} {{id:{message}}}),(n:N {{id:{person}}}) CREATE(m)-[:E]->(n)')
        self.execute('ALTER TABLE N ADD messageCount INT64 DEFAULT 0')
        self.execute('FILL N(messageCount) FROM (MATCH(n:N)<-[:E]-(m:M:X) WHERE m.day=1 RETURN n.id,count(DISTINCT m))')
        prefix = 'MATCH(n:N) OPTIONAL MATCH(n)<-[:E]-(m:M:X) WHERE m.day=1 WITH n,count(DISTINCT m) AS c '
        evidence = self.compare(prefix+'WHERE c>1 RETURN n.id,c ORDER BY n.id', [[1,2]], True)
        self.assertIn('Projected proven-singleton FILL aggregation', evidence)
        self.compare(prefix+'WHERE c=0 RETURN n.id,c ORDER BY n.id', [[2,0],[3,0]], True)
        self.compare(prefix+'WHERE 0<c RETURN n.id,c ORDER BY n.id', [[1,2]], True)
        self.compare(prefix+'WHERE c<>0 RETURN n.id,c ORDER BY n.id', [[1,2]], True)
        self.compare(prefix+'WHERE c>=0 RETURN n.id,c ORDER BY n.id', [[1,2],[2,0],[3,0]], True)
        self.compare(prefix+'WHERE NOT(c>0) RETURN n.id,c ORDER BY n.id', [[2,0],[3,0]], True)
        self.compare(prefix+'WHERE (c>0) IS NULL RETURN n.id,c ORDER BY n.id', [], True)
        self.compare(prefix.replace('m.day=1','m.day=2')+'WHERE c>0 RETURN n.id,c ORDER BY n.id', [[2,1]], False)
        unsupported = 'MATCH(n:N) OPTIONAL MATCH(n)<-[:E]-(m:M:X) WHERE m.day=1 WITH n,count(DISTINCT m) AS c,max(m.day) AS last WHERE c>1 AND last=1 RETURN n.id,c,last ORDER BY n.id'
        self.compare(unsupported, [[1,2,1]], False)
        self.execute('MATCH(m:M {id:1}) DETACH DELETE m')
        self.compare(prefix+'WHERE c>0 RETURN n.id,c ORDER BY n.id', [[1,1]], True)

    def recursive_guard_fixture(self, populated=True, lower=0):
        self.execute('CREATE NODE TABLE U(id INT64, PRIMARY KEY(id))')
        self.execute('CREATE NODE TABLE M(id INT64, PRIMARY KEY(id))')
        self.execute('CREATE NODE TABLE P(id INT64, language STRING, PRIMARY KEY(id))')
        self.execute('CREATE REL TABLE A(FROM M TO U, FROM P TO U)')
        self.execute('CREATE REL TABLE R(FROM M TO M, FROM M TO P)')
        self.execute('CREATE (:U {id:1}), (:U {id:2})')
        if populated:
            self.execute("CREATE (:M {id:1}),(:M {id:2}),(:M {id:3}),(:P {id:1,language:'ar'})")
            for tail in [2,2,3]:
                self.execute(f'MATCH (a:M {{id:1}}),(b:M {{id:{tail}}}) CREATE (a)-[:R]->(b)')
            for tail in [2,3]:
                self.execute(f'MATCH (a:M {{id:{tail}}}),(b:P {{id:1}}) CREATE (a)-[:R]->(b)')
            for label in ['M','P']:
                self.execute(f'MATCH (m:{label} {{id:1}}),(u:U {{id:1}}) CREATE (m)-[:A]->(u)')
        self.execute('CREATE REL TABLE REACH(FROM M TO P, FROM P TO P)')
        self.execute(f'FILL REACH() FROM (MATCH (m:M:P)-[:R*{lower}..]->(p:P) RETURN DISTINCT m.id,p.id)')
        return "MATCH (u:U) OPTIONAL MATCH (u)<-[:A]-(m:M:P)-[:R*0..]->(p:P) WHERE p.language='ar' WITH u,count(m) AS c RETURN u.id,c ORDER BY u.id"

    def test_recursive_guard_keeps_parallel_and_diamond_path_counts(self):
        query = self.recursive_guard_fixture()
        self.compare(query, [[1,4],[2,0]], True)
        self.compare(query.replace("'ar'", "'hu'"), [[1,0],[2,0]], True)

    def test_recursive_guard_after_removing_one_branch(self):
        query = self.recursive_guard_fixture()
        self.execute("MATCH (:M{id:3})-[r:R]->(:P{id:1}) DELETE r")
        self.compare(query, [[1,3],[2,0]], True)

    def test_recursive_guard_preserves_empty_optional_rows(self):
        query = self.recursive_guard_fixture(populated=False)
        self.compare(query, [[1,0],[2,0]], True)

    def test_recursive_guard_rejects_different_path_bounds(self):
        query = self.recursive_guard_fixture(lower=1)
        self.compare(query, [[1,4],[2,0]], False)


if __name__ == "__main__":
    unittest.main()
