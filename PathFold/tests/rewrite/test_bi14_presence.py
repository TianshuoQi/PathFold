"""Three-hop OPTIONAL presence must preserve orientation, duplicates and absence."""
import unittest
import bi_fixture as gaps


class BI14Presence(unittest.TestCase):
    def test_polymorphic_reply_presence(self):
        fixture = gaps.BIIndexFixture(methodName='runTest')
        fixture.setUp()
        self.addCleanup(fixture.doCleanups)
        for sql in [
            'CREATE NODE TABLE P(id INT64,PRIMARY KEY(id))',
            'CREATE NODE TABLE C(id INT64,PRIMARY KEY(id))',
            'CREATE NODE TABLE M(id INT64,PRIMARY KEY(id))',
            'CREATE REL TABLE K(FROM P TO P,tag INT64,fw INT64 DEFAULT 99,rv INT64 DEFAULT 99)',
            'CREATE REL TABLE Owner(FROM C TO P,FROM M TO P)',
            'CREATE REL TABLE Reply(FROM C TO C,FROM C TO M)',
            'CREATE(:P {id:1}),(:P {id:2}),(:P {id:3}),(:P {id:4})',
            'CREATE(:C {id:1}),(:C {id:2}),(:M {id:1}),(:M {id:2})',
            'MATCH(a:P {id:1}),(b:P {id:2}) CREATE(a)-[:K {tag:1}]->(b)',
            'MATCH(a:P {id:1}),(b:P {id:2}) CREATE(a)-[:K {tag:2}]->(b)',
            'MATCH(a:P {id:2}),(b:P {id:3}) CREATE(a)-[:K {tag:3}]->(b)',
            'MATCH(a:P {id:3}),(b:P {id:4}) CREATE(a)-[:K {tag:4}]->(b)',
            'MATCH(c:C {id:1}),(p:P {id:1}) CREATE(c)-[:Owner]->(p)',
            'MATCH(c:C {id:2}),(p:P {id:2}) CREATE(c)-[:Owner]->(p)',
            'MATCH(m:M {id:1}),(p:P {id:2}) CREATE(m)-[:Owner]->(p)',
            'MATCH(m:M {id:2}),(p:P {id:3}) CREATE(m)-[:Owner]->(p)',
            'MATCH(c:C {id:1}),(m:M {id:1}) CREATE(c)-[:Reply]->(m)',
            'MATCH(c:C {id:2}),(m:M {id:2}) CREATE(c)-[:Reply]->(m)',
            'FILL K(fw) FROM (MATCH(a:P)-[:K]->(b:P) WITH a,b '
            'MATCH(a)<-[:Owner]-(c:C)-[:Reply]->(:C:M)-[:Owner]->(b) RETURN a.id,b.id,count(c))',
            'FILL K(rv) FROM (MATCH(a:P)-[:K]->(b:P) WITH a,b '
            'MATCH(b)<-[:Owner]-(c:C)-[:Reply]->(:C:M)-[:Owner]->(a) RETURN a.id,b.id,count(c))',
        ]:
            fixture.execute(sql)
        prefix = ('MATCH(a:P)-[k:K]-(b:P) OPTIONAL MATCH '
                  '(a)<-[:Owner]-(c:C)-[:Reply]->(m:C:M)-[:Owner]->(b) ')
        # Keep a scalar edge discriminator too: the existing engine groups
        # relationship values by endpoints, so k alone merges parallel edges.
        tail = ('WITH a,b,k,k.tag AS edgeTag,count(c) AS n RETURN a.id,b.id,edgeTag,'
                'CASE WHEN n=0 THEN 0 ELSE 1 END AS hit ORDER BY a.id,b.id,edgeTag')
        expected = [[1,2,1,1],[1,2,2,1],[2,1,1,0],[2,1,2,0],
                    [2,3,3,1],[3,2,3,0],[3,4,4,0],[4,3,4,0]]
        evidence = fixture.compare(prefix + tail, expected, hit=True)
        self.assertIn('Successfully applied OPTIONAL count presence index:', evidence)
        self.assertNotIn('Reply', evidence.rsplit('Logical Plan:', 1)[-1].split('\nI20', 1)[0])
        restricted = [row[:3] + [0] for row in expected]
        evidence = fixture.compare(prefix + 'WHERE c.id=999 ' + tail, restricted, hit=None)
        self.assertNotIn('Successfully applied OPTIONAL count presence index:', evidence)
        numerical = prefix + 'WITH a,b,k,k.tag AS edgeTag,count(c) AS n RETURN a.id,b.id,edgeTag,n ORDER BY a.id,b.id,edgeTag'
        evidence = fixture.compare(numerical, expected, hit=None)
        self.assertNotIn('Successfully applied OPTIONAL count presence index:', evidence)

        # The fixed BI14a query combines several OPTIONAL counts in one WITH.
        # The other OPTIONAL still contributes rows while each zero test is
        # replaced, including for parallel K edges and reverse traversal.
        multiple = (
            'MATCH(a:P)-[k:K]-(b:P) '
            'OPTIONAL MATCH (a)<-[:Owner]-(c:C)-[:Reply]->(:C:M)-[:Owner]->(b) '
            'OPTIONAL MATCH (b)<-[:Owner]-(d:C)-[:Reply]->(:C:M)-[:Owner]->(a) '
            'WITH a,b,k,k.tag AS edgeTag, '
            'CASE WHEN count(c)=0 THEN 0 ELSE 4 END + '
            'CASE WHEN count(d)=0 THEN 0 ELSE 1 END AS score '
            'RETURN a.id,b.id,edgeTag,score ORDER BY a.id,b.id,edgeTag'
        )
        scored = [[1,2,1,4],[1,2,2,4],[2,1,1,1],[2,1,2,1],
                  [2,3,3,4],[3,2,3,1],[3,4,4,0],[4,3,4,0]]
        evidence = fixture.compare(multiple, scored, hit=True)
        self.assertIn('Successfully applied OPTIONAL count presence index:', evidence)


if __name__ == '__main__':
    unittest.main()
