"""Selective carrier count keeps both orientations and physical edge multiplicity."""
import unittest

import bi_fixture as gaps


class CarrierPairSelective(unittest.TestCase):
    def test_empty_interaction_returns_count_zero(self):
        fixture = gaps.BIIndexFixture(methodName='runTest')
        fixture.setUp()
        self.addCleanup(fixture.doCleanups)
        for sql in [
            'CREATE NODE TABLE P(id INT64,PRIMARY KEY(id))',
            'CREATE NODE TABLE C(id INT64,PRIMARY KEY(id))',
            'CREATE NODE TABLE M(id INT64,PRIMARY KEY(id))',
            'CREATE REL TABLE K(FROM P TO P,fw INT64 DEFAULT 0,rv INT64 DEFAULT 0)',
            'CREATE REL TABLE OwnC(FROM C TO P)',
            'CREATE REL TABLE Reply(FROM C TO M)',
            'CREATE REL TABLE OwnM(FROM M TO P)',
            'CREATE(:P {id:1}),(:P {id:2})',
            'MATCH(a:P {id:1}),(b:P {id:2}) CREATE(a)-[:K]->(b)',
            'FILL K(fw) FROM (MATCH(a:P)-[:K]->(b:P) WITH DISTINCT a,b '
            'MATCH(a)<-[:OwnC]-(c:C)-[:Reply]->(:M)-[:OwnM]->(b) '
            'RETURN a.id,b.id,count(c))',
            'FILL K(rv) FROM (MATCH(a:P)-[:K]->(b:P) WITH DISTINCT a,b '
            'MATCH(b)<-[:OwnC]-(c:C)-[:Reply]->(:M)-[:OwnM]->(a) '
            'RETURN a.id,b.id,count(c))',
        ]:
            fixture.execute(sql)
        query = ('MATCH(a:P)-[k:K]-(b:P), '
                 '(a)<-[:OwnC]-(c:C)-[:Reply]->(:M)-[:OwnM]->(b) '
                 'RETURN count(k) AS count')
        evidence = fixture.compare(query, [[0]], hit=True)
        self.assertIn('(selective)', evidence)

    def test_parallel_edges_and_self_loop(self):
        fixture = gaps.BIIndexFixture(methodName='runTest')
        fixture.setUp()
        self.addCleanup(fixture.doCleanups)
        statements = [
            'CREATE NODE TABLE P(id INT64,PRIMARY KEY(id))',
            'CREATE NODE TABLE C(id INT64,PRIMARY KEY(id))',
            'CREATE NODE TABLE M(id INT64,PRIMARY KEY(id))',
            'CREATE REL TABLE K(FROM P TO P,fw INT64 DEFAULT 0,rv INT64 DEFAULT 0)',
            'CREATE REL TABLE OwnC(FROM C TO P)',
            'CREATE REL TABLE Reply(FROM C TO M)',
            'CREATE REL TABLE OwnM(FROM M TO P)',
            'CREATE(:P {id:1}),(:P {id:2}),(:P {id:3})',
            'CREATE(:C {id:1}),(:C {id:2}),(:C {id:3})',
            'CREATE(:M {id:1}),(:M {id:2}),(:M {id:3})',
            'MATCH(a:P {id:1}),(b:P {id:2}) CREATE(a)-[:K]->(b)',
            'MATCH(a:P {id:1}),(b:P {id:2}) CREATE(a)-[:K]->(b)',
            'MATCH(a:P {id:2}),(b:P {id:1}) CREATE(a)-[:K]->(b)',
            'MATCH(a:P {id:3}) CREATE(a)-[:K]->(a)',
        ]
        for identifier, source, target in [(1, 1, 2), (2, 2, 1), (3, 3, 3)]:
            statements.extend([
                f'MATCH(c:C {{id:{identifier}}}),(p:P {{id:{source}}}) CREATE(c)-[:OwnC]->(p)',
                f'MATCH(c:C {{id:{identifier}}}),(m:M {{id:{identifier}}}) CREATE(c)-[:Reply]->(m)',
                f'MATCH(m:M {{id:{identifier}}}),(p:P {{id:{target}}}) CREATE(m)-[:OwnM]->(p)',
            ])
        statements.extend([
            'FILL K(fw) FROM (MATCH(a:P)-[:K]->(b:P) WITH DISTINCT a,b '
            'MATCH(a)<-[:OwnC]-(c:C)-[:Reply]->(:M)-[:OwnM]->(b) '
            'RETURN a.id,b.id,count(c))',
            'FILL K(rv) FROM (MATCH(a:P)-[:K]->(b:P) WITH DISTINCT a,b '
            'MATCH(b)<-[:OwnC]-(c:C)-[:Reply]->(:M)-[:OwnM]->(a) '
            'RETURN a.id,b.id,count(c))',
        ])
        for sql in statements:
            fixture.execute(sql)
        query = ('MATCH(a:P)-[k:K]-(b:P), '
                 '(a)<-[:OwnC]-(c:C)-[:Reply]->(:M)-[:OwnM]->(b) '
                 'RETURN count(k) AS count')
        evidence = fixture.compare(query, [[8]], hit=True)
        self.assertIn('directional pair count indexes', evidence)
        self.assertIn('(selective)', evidence)


if __name__ == '__main__':
    unittest.main()
