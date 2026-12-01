"""Stored shortest-path weights may drop presence guards only under a proof."""
import unittest

import bi_fixture as gaps


class WeightedCountGuards(unittest.TestCase):
    def test_multiple_edge_types_and_binding_scope(self):
        fixture = gaps.BIIndexFixture(methodName='runTest')
        fixture.setUp()
        self.addCleanup(fixture.doCleanups)
        for sql in [
            'CREATE NODE TABLE P(id INT64,PRIMARY KEY(id))',
            'CREATE REL TABLE E(FROM P TO P,w DOUBLE)',
            'CREATE REL TABLE F(FROM P TO P,w DOUBLE)',
            'CREATE REL TABLE G(FROM P TO P,w DOUBLE)',
            'CREATE(:P {id:1}),(:P {id:2}),(:P {id:3})',
            'MATCH(a:P {id:1}),(b:P {id:2}) CREATE(a)-[:E {w:2.0}]->(b)',
            'MATCH(a:P {id:2}),(b:P {id:3}) CREATE(a)-[:F {w:3.0}]->(b)',
            'MATCH(a:P {id:1}),(b:P {id:3}) CREATE(a)-[:G {w:0.5}]->(b)',
        ]:
            fixture.execute(sql)
        query = 'MATCH(a:P {id:1})-[p:E|F* WSHORTEST(w)]->(b:P {id:3}) RETURN cost(p)'
        self.assertEqual(fixture.execute(query)[0], [[5.0]])
        self.assertEqual(fixture.execute(query.replace('E|F', 'G'))[0], [[0.5]])
        self.assertEqual(fixture.execute('MATCH(a:P)-[r:G]->(b:P) WHERE r.w<1.0 RETURN b.id')[0], [[3]])
        self.assertEqual(fixture.execute('MATCH(a:P)-[r:E]->(b:P) WHERE r.w<3.0 RETURN b.id')[0], [[2]])
        fixture.execute('MATCH()-[r:E]->() SET r.w=4.0')
        self.assertEqual(fixture.execute(query)[0], [[7.0]])

    def test_parallel_carriers_do_not_multiply_online_pattern_counts(self):
        for distinct in (False, True):
            with self.subTest(distinct=distinct):
                fixture = gaps.BIIndexFixture(methodName='runTest')
                fixture.setUp()
                self.addCleanup(fixture.doCleanups)
                for sql in [
                    'CREATE NODE TABLE P(id INT64,PRIMARY KEY(id))',
                    'CREATE NODE TABLE U(id INT64,PRIMARY KEY(id))',
                    'CREATE REL TABLE E(FROM P TO P,n INT64 DEFAULT 0)',
                    'CREATE REL TABLE Study(FROM P TO U)',
                    'CREATE(:P {id:1}),(:P {id:2}),(:U {id:1})',
                    'MATCH(a:P {id:1}),(b:P {id:2}) CREATE(a)-[:E]->(b),(a)-[:E]->(b)',
                    'MATCH(p:P {id:1}),(u:U) CREATE(p)-[:Study]->(u),(p)-[:Study]->(u)',
                    'MATCH(p:P {id:2}),(u:U) CREATE(p)-[:Study]->(u)',
                ]:
                    fixture.execute(sql)
                bridge = 'WITH DISTINCT a,b ' if distinct else 'WITH a,b '
                fixture.execute('FILL E(n) FROM (MATCH(a:P)-[:E]->(b:P) ' + bridge +
                                'MATCH(a)-[x:Study]->(u:U)<-[:Study]-(b) RETURN a.id,b.id,count(x))')
                count = "pattern_agg('count','($s)-[x:Study]->(:U)<-[:Study]-($t)')"
                # Both physical carrier edges must read the online count=2.
                # A doubled aggregate or an unfilled parallel edge is unsafe.
                fixture.compare(f'MATCH(a:P {{id:1}})-[p:E* WSHORTEST(1.0+{count})]->'
                                '(b:P {id:2}) RETURN cost(p)', [[3.0]], hit=None)
                fixture.compare(f'MATCH(a:P {{id:2}})<-[p:E* WSHORTEST(1.0+{count})]-'
                                '(b:P {id:1}) RETURN cost(p)', [[3.0]], hit=None)

    def test_positive_count_and_zero_witness_boundaries(self):
        fixture = gaps.BIIndexFixture(methodName='runTest')
        fixture.setUp()
        self.addCleanup(fixture.doCleanups)
        for sql in [
            'CREATE NODE TABLE P(id INT64,PRIMARY KEY(id))',
            'CREATE NODE TABLE U(id INT64,PRIMARY KEY(id))',
            'CREATE REL TABLE E(FROM P TO P,n INT64 DEFAULT 77,gap DOUBLE DEFAULT 99.0)',
            'CREATE REL TABLE Study(FROM P TO U,year INT32)',
            'CREATE(:P {id:1}),(:P {id:2}),(:P {id:3}),(:U {id:1})',
            'MATCH(a:P {id:1}),(b:P {id:2}) CREATE(a)-[:E]->(b)',
            'MATCH(a:P {id:2}),(b:P {id:3}) CREATE(a)-[:E]->(b)',
            'MATCH(p:P {id:1}),(u:U) CREATE(p)-[:Study {year:2000}]->(u)',
            'MATCH(p:P {id:1}),(u:U) CREATE(p)-[:Study {year:2000}]->(u)',
            'MATCH(p:P {id:2}),(u:U) CREATE(p)-[:Study {year:2004}]->(u)',
            "FILL E(n,gap) FROM (MATCH(a:P)-[:E]->(b:P) WITH a,b "
            "MATCH(a)-[x:Study]->(u:U)<-[y:Study]-(b) RETURN a.id,b.id,count(x),"
            "min(CASE WHEN cast(x.year,'DOUBLE')>=cast(y.year,'DOUBLE') "
            "THEN cast(x.year,'DOUBLE')-cast(y.year,'DOUBLE') "
            "ELSE cast(y.year,'DOUBLE')-cast(x.year,'DOUBLE') END))",
        ]:
            fixture.execute(sql)
        pattern = '($s)-[x:Study]->(:U)<-[y:Study]-($t)'
        count = f"pattern_agg('count','{pattern}')"
        minimum = f"pattern_agg('min(abs(x.year-y.year))','{pattern}')"

        def check(predicate, target, expected, simplified):
            condition = f'(r,n | WHERE {predicate})' if predicate else ''
            query = (f'MATCH(a:P {{id:1}})-[p:E* WSHORTEST(1.0+{minimum}){condition}]->'
                     f'(b:P {{id:{target}}}) RETURN cost(p)')
            evidence = fixture.compare(query, expected, hit=True)
            self.assertEqual('Positive pattern count proves stored minimum presence:' in evidence, simplified)

        check(count + '>0', 2, [[5.0]], True)
        check(count + '>0', 3, [], True)
        check('0<' + count, 2, [[5.0]], True)
        check(count + '>=0', 3, [[6.0]], False)
        check('(' + count + '>0 OR true)', 3, [[6.0]], False)
        check('', 3, [[6.0]], False)
        fixture.compare(f'MATCH(a:P {{id:1}})-[p:E* WSHORTEST(1.0+{count})]->'
                        '(b:P {id:3}) RETURN cost(p)', [[4.0]], hit=True)
        fixture.compare(f'MATCH(a:P {{id:2}})-[p:E* WSHORTEST(1.0+{minimum})'
                        f'(r,n | WHERE NOT ({count}>0))]->(b:P {{id:3}}) RETURN cost(p)',
                        [[1.0]], hit=True)
        fixture.compare(f'MATCH(a:P {{id:2}})-[p:E* WSHORTEST(1.0+{minimum})'
                        f'(r,n | WHERE CASE WHEN {count}>0 THEN false ELSE true END)]->'
                        '(b:P {id:3}) RETURN cost(p)', [[1.0]], hit=True)
        fixture.execute('MATCH(p:P {id:1})-[s:Study]->() DELETE s')
        fixture.compare(f'MATCH(a:P {{id:1}})-[p:E* WSHORTEST(1.0+{minimum})'
                        f'(r,n | WHERE {count}>0)]->(b:P {{id:2}}) RETURN cost(p)', [], hit=None)
        fixture.compare(f'MATCH(a:P {{id:1}})-[p:E* WSHORTEST(1.0+{count})]->'
                        '(b:P {id:3}) RETURN cost(p)', [[2.0]], hit=None)


if __name__ == '__main__':
    unittest.main()
