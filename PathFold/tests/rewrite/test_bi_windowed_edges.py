"""Timestamp-filtered row materializations preserve orientation and duplicates."""
import unittest

from checks import selected_plan
import bi_fixture as gaps


class BIWindowedEdges(unittest.TestCase):
    def test_ordinary_timestamp_range_matches_general_predicate(self):
        fixture = gaps.BIIndexFixture(methodName='runTest')
        fixture.setUp()
        self.addCleanup(fixture.doCleanups)
        for sql in [
            'CREATE NODE TABLE Person(id INT64,PRIMARY KEY(id))',
            'CREATE REL TABLE Knows(FROM Person TO Person,created TIMESTAMP)',
            'CREATE(:Person {id:1}),(:Person {id:2}),(:Person {id:3}),(:Person {id:4})',
        ]:
            fixture.execute(sql)
        for day in ('2020-01-01', '2020-06-01', '2020-06-01', '2020-12-31'):
            fixture.execute("MATCH(a:Person {id:1}),(b:Person {id:2}) "
                            f"CREATE(a)-[:Knows {{created:TIMESTAMP('{day}')}}]->(b)")
        fixture.execute("MATCH(a:Person {id:2}),(b:Person {id:3}) "
                        "CREATE(a)-[:Knows {created:TIMESTAMP('2021-01-01')}]->(b)")
        # Omitted timestamps may use the storage default. Both evaluators must
        # nevertheless agree and reject this edge from the 2020 window.
        fixture.execute('MATCH(a:Person {id:3}),(b:Person {id:4}) CREATE(a)-[:Knows]->(b)')
        lo, hi = "TIMESTAMP('2020-01-01')", "TIMESTAMP('2020-12-31')"
        for lower, upper, excluded_lower, excluded_upper, count in (
            ('<=', '<=', '<', '>', 4), ('<', '<', '<=', '>=', 2),
            ('<=', '<', '<', '>=', 3), ('<', '<=', '<=', '>', 3),
        ):
            fast = f'{lo}{lower}k.created AND k.created{upper}{hi}'
            general = f'NOT(k.created{excluded_lower}{lo} OR k.created{excluded_upper}{hi})'
            for pattern, pair in (('(a:Person)-[k:Knows]->(b:Person)', [1, 2]),
                                  ('(a:Person)<-[k:Knows]-(b:Person)', [2, 1])):
                tail = ' RETURN a.id,b.id ORDER BY a.id,b.id'
                expected = [pair] * count
                for predicate in (fast, general):
                    fixture.compare('MATCH ' + pattern + ' WHERE ' + predicate + tail,
                                    expected, hit=False)
            for predicate in (fast, general):
                fixture.compare('MATCH(a:Person)-[k:Knows]-(b:Person) WHERE ' + predicate +
                                ' RETURN a.id,b.id ORDER BY a.id,b.id',
                                [[1, 2]] * count + [[2, 1]] * count, hit=False)
        fast = f'{lo}<=k.created AND k.created<={hi}'
        general = f'NOT(k.created<{lo} OR k.created>{hi})'
        for predicate in (fast, general):
            fixture.compare('MATCH(a:Person) OPTIONAL MATCH(a)-[k:Knows]->(b:Person) WHERE ' +
                            predicate + ' RETURN a.id,b.id ORDER BY a.id,b.id',
                            [[1, 2]] * 4 + [[2, None], [3, None], [4, None]], hit=False)

    def test_window_rows_and_rejection_boundaries(self):
        fixture = gaps.BIIndexFixture(methodName='runTest')
        fixture.setUp()
        self.addCleanup(fixture.doCleanups)
        for sql in [
            'CREATE NODE TABLE Person(id INT64,PRIMARY KEY(id))',
            'CREATE REL TABLE Knows(FROM Person TO Person,created TIMESTAMP)',
            'CREATE REL TABLE WindowRows(FROM Person TO Person)',
            'CREATE(:Person {id:1}),(:Person {id:2}),(:Person {id:3})',
            "MATCH(a:Person {id:1}),(b:Person {id:2}) CREATE(a)-[:Knows {created:TIMESTAMP('2020-06-01')}]->(b)",
            "MATCH(a:Person {id:1}),(b:Person {id:2}) CREATE(a)-[:Knows {created:TIMESTAMP('2020-06-01')}]->(b)",
            "MATCH(a:Person {id:2}),(b:Person {id:3}) CREATE(a)-[:Knows {created:TIMESTAMP('2021-06-01')}]->(b)",
        ]:
            fixture.execute(sql)
        path = 'MATCH(a:Person)-[k:Knows]-(b:Person) '
        window = "TIMESTAMP('2020-01-01')<=k.created AND k.created<=TIMESTAMP('2020-12-31')"
        fixture.execute('FILL WindowRows() FROM (' + path + 'WHERE ' + window + ' RETURN a.id,b.id)')
        query = path + 'WHERE ' + window + ' RETURN a.id,b.id ORDER BY a.id,b.id'
        expected = [[1, 2], [1, 2], [2, 1], [2, 1]]
        evidence = fixture.compare(query, expected, hit=True)
        self.assertIn('WindowRows', selected_plan(evidence))
        fixture.compare(query.replace('2020-01-01', '2020-07-01'), [], hit=False)
        fixture.compare(query.replace(']-(b:', ']->(b:'), [[1, 2], [1, 2]], hit=False)
        for owner, name, kind, properties in fixture.execute('CALL SHOW_INDEXES() RETURN *')[0]:
            if owner == 'WindowRows':
                fixture.execute(f"CALL DROP_INDEX('{owner}','{name}') RETURN *")
        fixture.execute('DROP TABLE WindowRows')
        fixture.execute('CREATE REL TABLE WindowRows(FROM Person TO Person)')
        next_window = window.replace('2020-', '2021-')
        fixture.execute('FILL WindowRows() FROM (' + path + 'WHERE ' + next_window + ' RETURN a.id,b.id)')
        fixture.compare(query.replace('2020-', '2021-'), [[2, 3], [3, 2]], hit=True)
        fixture.compare(query, expected, hit=False)


if __name__ == '__main__':
    unittest.main()
