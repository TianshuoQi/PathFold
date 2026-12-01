"""Skip target scans only when every source has no admissible positive hop."""
import unittest

import bi_fixture as gaps


class WeightedFirstStep(unittest.TestCase):
    def setUp(self):
        self.fixture = gaps.BIIndexFixture(methodName='runTest')
        self.fixture.setUp()
        self.addCleanup(self.fixture.doCleanups)
        for sql in [
            'CREATE NODE TABLE PERSON(id INT64,PRIMARY KEY(id))',
            'CREATE NODE TABLE ORGANISATION(id INT64,name STRING,PRIMARY KEY(id))',
            'CREATE REL TABLE KNOWS(FROM PERSON TO PERSON,w DOUBLE DEFAULT 1.0,allowed INT64 DEFAULT 0)',
            'CREATE REL TABLE WORKAT(FROM PERSON TO ORGANISATION)',
            'CREATE REL TABLE STUDYAT(FROM PERSON TO ORGANISATION)',
            'CREATE(:PERSON {id:1}),(:PERSON {id:2}),(:PERSON {id:3}),(:PERSON {id:4})',
            "CREATE(:ORGANISATION {id:1,name:'Acme'}),(:ORGANISATION {id:2,name:''}),(:ORGANISATION {id:3})",
            'CREATE ' + ','.join(f"(:ORGANISATION {{id:{i},name:'unused'}})" for i in range(4, 104)),
            # Keep the relationship table nonempty while source 3 is isolated.
            'MATCH(p:PERSON {id:1}) CREATE(p)-[:KNOWS {allowed:0}]->(p)',
            'MATCH(p:PERSON {id:1}),(o:ORGANISATION {id:1}) CREATE(p)-[:WORKAT]->(o)',
            'MATCH(p:PERSON {id:2}),(o:ORGANISATION {id:1}) CREATE(p)-[:WORKAT]->(o)',
            'MATCH(p:PERSON {id:2}),(o:ORGANISATION {id:2}) CREATE(p)-[:WORKAT]->(o)',
        ]:
            self.fixture.execute(sql)

    def query(self, name='Acme', hops='1..4', predicate='r.allowed>0', multiple=False, weight='w'):
        literal = 'NULL' if name is None else "'" + name + "'"
        if multiple:
            return ('MATCH(person2:START) WITH person2 '
                    f'MATCH(person2)-[path:HOP* WSHORTEST({weight}) {hops}(r,n | WHERE {predicate})]-'
                    f'(person1:PERSON)-[:WORKAT]->(company:ORGANISATION {{name:{literal}}}) '
                    'WHERE person1.id<>999999 WITH person1,min(cost(path)) AS totalWeight '
                    'RETURN person1.id,totalWeight ORDER BY person1.id')
        start = '(person2:PERSON {id:3})'
        return (f'MATCH(company:ORGANISATION {{name:{literal}}})<-[:WORKAT]-(person1:PERSON),'
                f'{start} WHERE person1.id<>999999 '
                f'MATCH(person1)-[path:KNOWS* WSHORTEST({weight}) {hops}(r,n | WHERE {predicate})]-(person2) '
                'WITH person1,min(cost(path)) AS totalWeight '
                'RETURN person1.id,totalWeight ORDER BY person1.id')

    def check(self, expected, skipped, require_fused=True, **options):
        with self.fixture.capture_output(f'first-step-{self.fixture.serial}') as path:
            rows = list(self.fixture.connection.execute(self.query(**options)))
        self.fixture.serial += 1
        self.assertEqual(rows, expected)
        log = path.read_text()
        if require_fused:
            self.assertIn('WeightedShortestTargetOpr', log)
        self.assertEqual('Weighted target scan skipped: no admissible first step' in log, skipped, log[-5000:])

    def test_no_edges_blocked_edges_updates_and_multiple_sources(self):
        self.check([], True)
        self.fixture.execute('MATCH(a:PERSON {id:3}),(b:PERSON {id:2}) CREATE(a)-[:KNOWS {allowed:0}]->(b)')
        self.check([], True)
        self.check([], True, predicate='CASE WHEN r.allowed IS NULL THEN 0 ELSE r.allowed END>0')
        self.fixture.execute('MATCH(a:PERSON {id:3})-[r:KNOWS]->() SET r.allowed=1')
        self.check([[2, 1.0]], False)
        self.fixture.execute('MATCH(a:PERSON {id:3})-[r:KNOWS]->() SET r.allowed=0')
        self.check([], True)
        # A small, separately typed source set makes the bound side explicit;
        # the target PERSON table is deliberately larger to prevent reversal.
        for sql in [
            'CREATE NODE TABLE START(id INT64,PRIMARY KEY(id))',
            'CREATE REL TABLE HOP(FROM START TO PERSON,w DOUBLE DEFAULT 1.0,allowed INT64 DEFAULT 0)',
            'CREATE(:START {id:3}),(:START {id:4})',
            'CREATE ' + ','.join(f'(:PERSON {{id:{i}}})' for i in range(10, 110)),
            'MATCH(a:START {id:3}),(b:PERSON {id:2}) CREATE(a)-[:HOP {allowed:0}]->(b)',
            'MATCH(a:START {id:4}),(b:PERSON {id:2}) CREATE(a)-[:HOP {allowed:1}]->(b)',
        ]:
            self.fixture.execute(sql)
        # One blocked source cannot suppress a different source's valid path.
        self.assertEqual(self.fixture.execute('MATCH(s:START) RETURN s.id ORDER BY s.id')[0],
                         [[3], [4]])
        self.assertEqual(self.fixture.execute(
            'MATCH(s:START)-[r:HOP]->() RETURN s.id,r.allowed ORDER BY s.id')[0],
            [[3, 0], [4, 1]])
        self.check([[2, 1.0]], False, multiple=True)

    def test_zero_hops_and_unproved_predicates_keep_the_general_path(self):
        self.fixture.execute('MATCH(p:PERSON {id:3}),(o:ORGANISATION {id:1}) CREATE(p)-[:WORKAT]->(o)')
        self.check([[3, 0.0]], False, hops='0..0')
        self.check([], True, hops='1..1')
        self.fixture.execute('MATCH(a:PERSON {id:3}),(b:PERSON {id:2}) CREATE(a)-[:KNOWS {allowed:0}]->(b)')
        self.check([], False, name='')
        self.check([], False, name=None, require_fused=False)
        self.check([[2, 1.0]], False, predicate='true')
        self.check([], False, predicate='false', require_fused=False)
        self.check([], False, predicate="cast(r.allowed,'DOUBLE')>0.0")
        self.check([], False, predicate='r.allowed+1>1')
        online = "pattern_agg('count','($s)-[:STUDYAT]->(:ORGANISATION)<-[:STUDYAT]-($t)')>0"
        self.check([], False, predicate=online)

    def test_weight_binding_errors_are_not_hidden_by_an_empty_first_step(self):
        missing = "1.0+pattern_agg('count','($s)-[:MISSING_EDGE]->($t)')"
        with self.assertRaises(RuntimeError):
            self.fixture.execute(self.query(weight=missing))


if __name__ == '__main__':
    unittest.main()
