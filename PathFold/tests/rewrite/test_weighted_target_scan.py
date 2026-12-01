"""The weighted-path target scan preserves empty/default names and updates."""
import unittest

import bi_fixture as gaps


class WeightedTargetScan(unittest.TestCase):
    def test_company_name_filter_and_live_changes(self):
        fixture = gaps.BIIndexFixture(methodName='runTest')
        fixture.setUp()
        self.addCleanup(fixture.doCleanups)
        for sql in [
            'CREATE NODE TABLE PERSON(id INT64,PRIMARY KEY(id))',
            'CREATE NODE TABLE ORGANISATION(id INT64,name STRING,PRIMARY KEY(id))',
            'CREATE REL TABLE KNOWS(FROM PERSON TO PERSON,w DOUBLE DEFAULT 1.0)',
            'CREATE REL TABLE WORKAT(FROM PERSON TO ORGANISATION)',
            'CREATE(:PERSON {id:1}),(:PERSON {id:2}),(:PERSON {id:3})',
            "CREATE(:ORGANISATION {id:1,name:'Acme'}),(:ORGANISATION {id:2,name:''}),(:ORGANISATION {id:3})",
            'CREATE ' + ','.join(f"(:ORGANISATION {{id:{i},name:'unused'}})" for i in range(4, 104)),
            'MATCH(a:PERSON {id:1}),(b:PERSON {id:3}) CREATE(a)-[:KNOWS]->(b)',
            'MATCH(a:PERSON {id:2}),(b:PERSON {id:3}) CREATE(a)-[:KNOWS]->(b)',
            'MATCH(p:PERSON {id:1}),(o:ORGANISATION {id:1}) CREATE(p)-[:WORKAT]->(o)',
            'MATCH(p:PERSON {id:2}),(o:ORGANISATION {id:2}) CREATE(p)-[:WORKAT]->(o)',
            'MATCH(p:PERSON {id:1}),(o:ORGANISATION {id:3}) CREATE(p)-[:WORKAT]->(o)',
        ]:
            fixture.execute(sql)

        def check(name, expected, typed):
            literal = 'NULL' if name is None else f"'{name}'"
            query = (f"MATCH(company:ORGANISATION {{name:{literal}}})<-[:WORKAT]-(person1:PERSON),"
                     '(person2:PERSON {id:3}) WHERE person1.id<>3 '
                     'MATCH(person1)-[path:KNOWS* WSHORTEST(w)]-(person2) '
                     'WITH person1,min(cost(path)) AS totalWeight '
                     'RETURN person1.id,totalWeight ORDER BY person1.id')
            with fixture.capture_output('target-' + str(fixture.serial)) as path:
                rows = list(fixture.connection.execute(query))
            fixture.serial += 1
            self.assertEqual(rows, expected)
            log = path.read_text()
            if name is not None:
                self.assertIn('WeightedShortestTargetOpr', log)
            self.assertEqual('Weighted target scan uses typed string equality' in log, typed)

        check('Acme', [[1, 1.0]], True)
        # An omitted STRING property currently receives the empty default.
        check('', [[1, 1.0], [2, 1.0]], False)
        check(None, [], False)
        check('missing', [], True)
        fixture.execute("MATCH(o:ORGANISATION {id:1}) SET o.name='Renamed'")
        check('Acme', [], True)
        check('Renamed', [[1, 1.0]], True)
        fixture.execute('MATCH(p:PERSON {id:1})-[r:WORKAT]->(o:ORGANISATION {id:1}) DELETE r')
        check('Renamed', [], True)
        fixture.execute('MATCH(p:PERSON {id:2}),(o:ORGANISATION {id:1}) CREATE(p)-[:WORKAT]->(o)')
        check('Renamed', [[2, 1.0]], True)


if __name__ == '__main__':
    unittest.main()
