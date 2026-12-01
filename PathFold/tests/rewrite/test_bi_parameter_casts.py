"""Native BI12 parameters must match typed constants without weakening guards."""
import datetime
import os
import unittest

import bi_fixture as gaps


class BIParameterCasts(unittest.TestCase):
    def setUp(self):
        self.fixture = gaps.BIIndexFixture(methodName='runTest')
        self.fixture.setUp()
        self.addCleanup(self.fixture.doCleanups)
        for sql in [
            'CREATE NODE TABLE Person(id INT64,n INT64 DEFAULT 0,PRIMARY KEY(id))',
            'CREATE NODE TABLE Post(id INT64,length INT32,created TIMESTAMP,language STRING,PRIMARY KEY(id))',
            'CREATE NODE TABLE Comment(id INT64,length INT32,created TIMESTAMP,PRIMARY KEY(id))',
            'CREATE REL TABLE Creator(FROM Post TO Person,FROM Comment TO Person)',
            'CREATE REL TABLE Reply(FROM Comment TO Comment,FROM Comment TO Post)',
            'CREATE(:Person {id:1}),(:Person {id:2})',
            "CREATE(:Post {id:1,length:10,created:TIMESTAMP('2020-01-01'),language:'en'}),"
            "(:Post {id:2,length:30,created:TIMESTAMP('2020-01-01'),language:'fr'})",
            "CREATE(:Comment {id:1,length:5,created:TIMESTAMP('2020-01-01')})",
            'MATCH(m:Post {id:1}),(p:Person {id:1}) CREATE(m)-[:Creator]->(p)',
            'MATCH(m:Post {id:2}),(p:Person {id:2}) CREATE(m)-[:Creator]->(p)',
            'MATCH(m:Comment),(p:Person {id:1}) CREATE(m)-[:Creator]->(p)',
            'MATCH(m:Comment),(p:Post {id:1}) CREATE(m)-[:Reply]->(p)',
            "FILL Person(n) FROM (MATCH(p:Person)<-[:Creator]-(m:Post:Comment)-[:Reply*0..]->(post:Post) "
            "WHERE m.length<20 AND m.created>TIMESTAMP('2019-01-01 00:00:00.000') "
            "AND post.language IN CAST(['en'] AS STRING[]) RETURN p.id,count(m))",
        ]:
            self.fixture.execute(sql)
        self.query = (
            'MATCH(p:Person) OPTIONAL MATCH(p)<-[:Creator]-(m:Post:Comment)-[:Reply*0..]->(post:Post) '
            'WHERE m.length<$length AND m.created>$start '
            'AND post.language IN CAST($languages AS STRING[]) '
            'WITH p,count(m) AS n RETURN p.id,n ORDER BY p.id')

    def check(self, parameters, expected, hit):
        for enabled in (False, True):
            self.fixture.serial += 1
            tag = f'parameters-{self.fixture.serial}-{enabled}'
            os.environ['NEUG_DISABLE_INDEX_REWRITE'] = '0' if enabled else '1'
            with self.fixture.capture_output(tag) as path:
                rows = list(self.fixture.connection.execute(
                    '// ' + tag + '\n' + self.query, parameters=parameters))
            self.assertEqual(rows, expected)
            if enabled:
                evidence = path.read_text()
                self.assertEqual('Successfully applied index rewrite' in evidence, hit, evidence[-6000:])

    def test_native_casts_lists_and_parameter_isolation(self):
        parameters = dict(length=20, start=datetime.datetime(2019, 1, 1), languages=['en'])
        self.check(parameters, [[1, 2], [2, 0]], True)
        self.check(dict(parameters, length=40, languages=['en', 'fr']), [[1, 2], [2, 1]], False)
        self.check(dict(parameters, start=datetime.datetime(2021, 1, 1)), [[1, 0], [2, 0]], False)
        self.check(dict(parameters, languages=['fr']), [[1, 0], [2, 0]], False)
        self.check(parameters, [[1, 2], [2, 0]], True)


if __name__ == '__main__':
    unittest.main()
