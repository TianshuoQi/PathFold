"""Windowed aggregate reads used by SET retain physical carrier identities."""
import unittest
import re
from pathlib import Path
from string import Template
import bi_fixture as gaps


class IndexedAggregateSet(unittest.TestCase):
    def setUp(self):
        self.f = gaps.BIIndexFixture(methodName='runTest')
        self.f.setUp()
        self.addCleanup(self.f.doCleanups)
        for sql in [
            'CREATE NODE TABLE Person(id INT64,PRIMARY KEY(id))',
            'CREATE NODE TABLE Message(id INT64,v DOUBLE,PRIMARY KEY(id))',
            'CREATE NODE TABLE Window(id INT64,day INT64,PRIMARY KEY(id))',
            'CREATE REL TABLE Carrier(FROM Person TO Person,w DOUBLE DEFAULT 7.0)',
            'CREATE REL TABLE Author(FROM Message TO Person)',
            'CREATE REL TABLE Reply(FROM Message TO Message)',
            'CREATE REL TABLE InWindow(FROM Message TO Window)',
            'CREATE REL TABLE Summary(FROM Person TO Person,total DOUBLE)',
            'CREATE(:Person {id:1}),(:Person {id:2}),(:Person {id:3})',
            'CREATE(:Message {id:1,v:0.5}),(:Message {id:2,v:1.0})',
            'CREATE(:Window {id:1,day:10})',
            'MATCH(a:Person {id:1}),(b:Person {id:2}) CREATE(a)-[:Carrier]->(b),(a)-[:Carrier]->(b)',
            'MATCH(a:Person {id:2}),(b:Person {id:3}) CREATE(a)-[:Carrier]->(b)',
            'MATCH(m:Message {id:1}),(p:Person {id:1}) CREATE(m)-[:Author]->(p)',
            'MATCH(m:Message {id:2}),(p:Person {id:2}) CREATE(m)-[:Author]->(p)',
            'MATCH(a:Message {id:1}),(b:Message {id:2}) CREATE(a)-[:Reply]->(b),(a)-[:Reply]->(b)',
            'MATCH(m:Message {id:1}),(w:Window {id:1}) CREATE(m)-[:InWindow]->(w)',
        ]: self.f.execute(sql)

    def prefix(self, carrier=False):
        return ('MATCH ' + ('(a:Person)-[k:Carrier]->(b:Person),' if carrier else '') +
                '(a:Person)<-[:Author]-(m:Message)-[:Reply]->(n:Message)-[:Author]->(b:Person) '
                'WITH ' + ('k,m,n ' if carrier else 'a,b,m,n ') +
                'MATCH(m)-[:InWindow]->(w:Window) WHERE w.day>=10 AND w.day<=20 ')

    def setup_index(self):
        self.f.execute('FILL Summary() FROM (' + self.prefix() + 'RETURN a.id,b.id,sum(m.v))')
        rows, _ = self.f.execute('MATCH(a)-[r:Summary]->(b) RETURN a.id,b.id,r.total ORDER BY a.id,b.id')
        self.assertEqual(rows, [[1,2,1.0]])

    def query(self):
        return self.prefix(True) + 'WITH k,sum(m.v) AS total SET k.w=1.0/(total+1.0)'

    def values(self):
        return self.f.execute('MATCH(a)-[k:Carrier]->(b) RETURN a.id,b.id,k.w ORDER BY a.id,b.id,k.w')[0]

    def test_pair_rows_preserve_parallel_carriers_and_absent_groups(self):
        self.setup_index()
        self.f.execute(self.query())
        expected=self.values()
        self.assertEqual(expected, [[1,2,0.5],[1,2,0.5],[2,3,7.0]])
        self.f.execute('MATCH()-[k:Carrier]->() SET k.w=7.0')
        _,log=self.f.execute(self.query(),rewrite=True)
        self.assertEqual(self.values(),expected)
        self.assertIn('Successfully applied indexed aggregate SET',log)

    def test_different_window_declines(self):
        self.setup_index()
        _,log=self.f.execute(self.query().replace('w.day>=10','w.day>=11'),rewrite=True)
        self.assertNotIn('Successfully applied indexed aggregate SET',log)
        self.assertEqual(self.values(),[[1,2,7.0],[1,2,7.0],[2,3,7.0]])

    def test_no_index_declines(self):
        _,log=self.f.execute(self.query(),rewrite=True)
        self.assertNotIn('Successfully applied indexed aggregate SET',log)
        self.assertEqual(self.values(),[[1,2,0.5],[1,2,0.5],[2,3,7.0]])

    def test_different_aggregate_declines(self):
        self.setup_index()
        _,log=self.f.execute(self.query().replace('sum(m.v)', 'sum(n.v)'), rewrite=True)
        self.assertNotIn('Successfully applied indexed aggregate SET',log)

    def test_variable_names_are_not_the_proof(self):
        self.setup_index()
        query=re.sub(r'\b(a|b|m|n|w|k)\b',lambda m: 'renamed_'+m[0],self.query())
        # Property w is the SET destination, not a graph binding.
        query=query.replace('.renamed_w=', '.w=')
        _,log=self.f.execute(query,rewrite=True)
        self.assertIn('Successfully applied indexed aggregate SET',log)
        self.assertEqual(self.values(),[[1,2,0.5],[1,2,0.5],[2,3,7.0]])

    def test_additional_carrier_predicate_declines(self):
        self.setup_index()
        query=self.query().replace(' WITH k,m,n ', ' WHERE k.w>10 WITH k,m,n ')
        _,log=self.f.execute(query,rewrite=True)
        self.assertNotIn('Successfully applied indexed aggregate SET',log)
        self.assertEqual(self.values(),[[1,2,7.0],[1,2,7.0],[2,3,7.0]])

    def test_written_index_dependency_declines(self):
        self.setup_index()
        self.f.execute('ALTER TABLE Person ADD total DOUBLE DEFAULT 0.0')
        self.f.execute('FILL Person(total) FROM (MATCH(a:Person)-[k:Carrier]->() RETURN a.id,sum(k.w))')
        _,log=self.f.execute(self.query(),rewrite=True)
        self.assertNotIn('Successfully applied indexed aggregate SET',log)

    def test_written_property_in_recursive_index_weight_declines(self):
        self.setup_index()
        self.f.execute('CREATE REL TABLE Route(FROM Person TO Person,cost DOUBLE)')
        self.f.execute('FILL Route() FROM (MATCH(a:Person)-[p:Carrier* WSHORTEST(w) 1..2]->(b:Person) '
                       'RETURN a.id,b.id,cost(p))')
        _, log = self.f.execute(self.query(), rewrite=True)
        self.assertNotIn('Successfully applied indexed aggregate SET', log)
        self.assertEqual(self.values(), [[1,2,0.5],[1,2,0.5],[2,3,7.0]])

    def test_noop_schema_keeps_index_registration(self):
        self.setup_index()
        self.f.execute('ALTER TABLE Carrier ADD IF NOT EXISTS fresh DOUBLE DEFAULT 3.0')
        _,log=self.f.execute('ALTER TABLE Carrier ADD IF NOT EXISTS fresh DOUBLE DEFAULT 99.0')
        self.assertNotIn('RegisterFillIndexMaintainers: new=',log)
        rows,_=self.f.execute('MATCH()-[k:Carrier]->() RETURN DISTINCT k.fresh')
        self.assertEqual(rows,[[3.0]])
        _,log=self.f.execute(self.query(),rewrite=True)
        self.assertIn('Successfully applied indexed aggregate SET',log)

    def test_window_rebuild_changes_match(self):
        self.setup_index()
        for owner,name,kind,properties in self.f.execute('CALL SHOW_INDEXES() RETURN *')[0]:
            if owner=='Summary': self.f.execute(f"CALL DROP_INDEX('{owner}','{name}') RETURN *")
        self.f.execute('DROP TABLE Summary')
        self.f.execute('CREATE REL TABLE Summary(FROM Person TO Person,total DOUBLE)')
        self.f.execute('FILL Summary() FROM ('+self.prefix().replace('w.day>=10','w.day>=11')+'RETURN a.id,b.id,sum(m.v))')
        _,log=self.f.execute(self.query(),rewrite=True)
        self.assertNotIn('Successfully applied indexed aggregate SET',log)
        self.f.execute('MATCH()-[k:Carrier]->() SET k.w=7.0')
        _,log=self.f.execute(self.query().replace('w.day>=10','w.day>=11'),rewrite=True)
        self.assertIn('Successfully applied indexed aggregate SET',log)
        self.assertEqual(self.values(),[[1,2,7.0],[1,2,7.0],[2,3,7.0]])

    def test_bi15_recursive_case_and_reverse_window(self):
        f=gaps.BIIndexFixture(methodName='runTest'); f.setUp()
        self.addCleanup(f.doCleanups)
        for sql in [
            'CREATE NODE TABLE PERSON(id INT64,PRIMARY KEY(id))',
            'CREATE NODE TABLE COMMENT(id INT64,PRIMARY KEY(id))',
            'CREATE NODE TABLE POST(id INT64,PRIMARY KEY(id))',
            'CREATE NODE TABLE FORUM(id INT64,creationDate TIMESTAMP,PRIMARY KEY(id))',
            'CREATE REL TABLE KNOWS(FROM PERSON TO PERSON,w DOUBLE DEFAULT 7.0)',
            'CREATE REL TABLE HASCREATOR(FROM COMMENT TO PERSON,FROM POST TO PERSON)',
            'CREATE REL TABLE REPLYOF(FROM COMMENT TO POST,FROM COMMENT TO COMMENT)',
            'CREATE REL TABLE CONTAINEROF(FROM FORUM TO POST)',
            'CREATE(:PERSON {id:1}),(:PERSON {id:2}),(:PERSON {id:3})',
            'CREATE(:COMMENT {id:1}),(:POST {id:2})',
            "CREATE(:FORUM {id:1,creationDate:TIMESTAMP('2020-01-10')})",
            'MATCH(a:PERSON {id:1}),(b:PERSON {id:2}),(c:PERSON {id:3}) CREATE(a)-[:KNOWS]->(b),(b)-[:KNOWS]->(a),(a)-[:KNOWS]->(c)',
            'MATCH(c:COMMENT {id:1}),(a:PERSON {id:1}) CREATE(c)-[:HASCREATOR]->(a)',
            'MATCH(p:POST {id:2}),(b:PERSON {id:2}) CREATE(p)-[:HASCREATOR]->(b)',
            'MATCH(c:COMMENT {id:1}),(p:POST {id:2}) CREATE(c)-[:REPLYOF]->(p)',
            'MATCH(f:FORUM {id:1}),(p:POST {id:2}) CREATE(f)-[:CONTAINEROF]->(p)',
        ]: f.execute(sql)
        source=(Path(__file__).parent/'inputs/bi15-window-sum.cypher').read_text()
        setup=Template(source).substitute(startDate="TIMESTAMP('2020-01-10')",endDate="TIMESTAMP('2020-01-10')")
        for statement in setup.split(';'):
            if statement.strip(): f.execute(statement)
        query=("MATCH(pA:PERSON)-[knows:KNOWS]->(pB:PERSON),"
               "(pA)<-[:HASCREATOR]-(m1:COMMENT:POST)-[:REPLYOF]-(m2:COMMENT:POST)-[:HASCREATOR]->(pB) "
               "WITH knows,m1,m2 MATCH(m1)-[:REPLYOF*0..]->(:POST)<-[:CONTAINEROF]-(forum:FORUM) "
               "WHERE forum.creationDate>=TIMESTAMP('2020-01-10') AND forum.creationDate<=TIMESTAMP('2020-01-10') "
               "WITH knows,sum(CASE WHEN label(m1)='POST' OR label(m2)='POST' THEN 1.0 ELSE 0.5 END) AS interactionWeight "
               "SET knows.w=1.0/(interactionWeight+1.0)")
        read='MATCH(a)-[k:KNOWS]->(b) RETURN a.id,b.id,k.w ORDER BY a.id,b.id'
        f.execute(query); expected=f.execute(read)[0]
        self.assertEqual(expected,[[1,2,0.5],[1,3,7.0],[2,1,0.5]])
        f.execute('MATCH()-[k:KNOWS]->() SET k.w=7.0')
        _,log=f.execute(query,rewrite=True)
        self.assertEqual(f.execute(read)[0],expected)
        self.assertIn('Successfully applied indexed aggregate SET',log)


if __name__ == '__main__': unittest.main()
