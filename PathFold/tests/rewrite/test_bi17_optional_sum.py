"""BI17 membership SUM must preserve zero witnesses and duplicate input rows."""
import unittest

from bi_fixture import BIIndexFixture
from checks import selected_plan

MARKER = 'Successfully restricted OPTIONAL SUM witnesses'


class BI17OptionalSum(unittest.TestCase):
    def setUp(self):
        self.f = BIIndexFixture(methodName='runTest')
        self.f.setUp()
        self.addCleanup(self.f.doCleanups)
        for query in [
            'CREATE NODE TABLE P(id INT64,other INT64,mark INT64 DEFAULT 0,PRIMARY KEY(id))',
            'CREATE NODE TABLE F(id INT64,PRIMARY KEY(id))',
            'CREATE REL TABLE Chose(FROM P TO F)',
            'CREATE REL TABLE Member(FROM F TO P)',
            'CREATE(:P {id:1,other:1}),(:P {id:2,other:2})',
            'CREATE(:F {id:1}),(:F {id:2}),(:F {id:3})',
            'MATCH(p:P {id:1}),(f:F {id:1}) CREATE(p)-[:Chose]->(f),(p)-[:Chose]->(f)',
            'MATCH(p:P {id:1}),(f:F {id:2}) CREATE(p)-[:Chose]->(f)',
            'MATCH(p:P {id:2}),(f:F {id:3}) CREATE(p)-[:Chose]->(f)',
            'MATCH(f:F {id:1}),(p:P {id:1}) CREATE(f)-[:Member]->(p),(f)-[:Member]->(p)',
            'MATCH(f:F {id:1}),(p:P {id:2}) CREATE(f)-[:Member]->(p)',
            'MATCH(f:F {id:3}),(p:P {id:1}) CREATE(f)-[:Member]->(p)',
            # Enable the V4 entry point without a materialization of Member.
            'FILL P(mark) FROM (MATCH(p:P)-[:Chose]->(f:F) RETURN p.id,count(f))',
        ]:
            self.f.execute(query)
        self.prefix = ('MATCH(p:P)-[:Chose]->(f:F) WITH p,f '
                       'OPTIONAL MATCH(f)-[:Member]->(m:P) ')
        self.aggregate = 'WITH p,f,sum(CASE WHEN m.id=p.id THEN 1 ELSE 0 END) AS members '
        self.tail = 'RETURN p.id,f.id,members ORDER BY p.id,f.id'

    def compare(self, query, hit, expected=None):
        baseline, _ = self.f.execute(query)
        actual, log = self.f.execute(query, rewrite=True)
        self.assertEqual(actual, baseline)
        if expected is not None:
            self.assertEqual(actual, expected)
        self.assertEqual(MARKER in log, hit, log[-5000:])
        return selected_plan(log)

    def test_empty_nonmember_matching_and_duplicate_prefix_rows(self):
        plan = self.compare(self.prefix + self.aggregate + self.tail, True,
                            [[1, 1, 4], [1, 2, 0], [2, 3, 0]])
        self.assertIn('AGGREGATE', plan)
        self.assertIn('LEFT', plan.upper())
        self.compare(self.prefix + self.aggregate + 'WHERE members=0 ' + self.tail,
                     True, [[1, 2, 0], [2, 3, 0]])

    def test_nonunit_or_nonzero_case_branches_are_not_pushed(self):
        for before, after in [('THEN 1', 'THEN 2'), ('ELSE 0', 'ELSE 1')]:
            self.compare(self.prefix + self.aggregate.replace(before, after) + self.tail, False)

    def test_additional_aggregate_or_optional_consumer_is_not_pushed(self):
        aggregate = self.aggregate.replace(' AS members ', ' AS members,count(m) AS witnesses ')
        self.compare(self.prefix + aggregate + self.tail.replace('members ORDER', 'members,witnesses ORDER'), False)
        aggregate = self.aggregate.replace('WITH p,f,', 'WITH p,f,m,')
        self.compare(self.prefix + aggregate + self.tail.replace('members ORDER', 'members,m.id ORDER'), False)

    def test_non_primary_key_equality_and_optional_predicate_are_not_pushed(self):
        self.compare(self.prefix + self.aggregate.replace('m.id=p.id', 'm.other=p.other') + self.tail, False)
        self.compare(self.prefix + 'WHERE m.id>0 ' + self.aggregate + self.tail, False)


if __name__ == '__main__':
    unittest.main()
