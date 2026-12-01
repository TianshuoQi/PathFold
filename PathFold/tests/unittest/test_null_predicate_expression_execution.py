"""Null checks retain their complete operand in executable intermediate queries."""
import unittest

from tests.unittest.test_sequential_count_index_rewrite import Harness, RUNNER


@unittest.skipUnless(RUNNER.is_file(), 'Build index_rewrite_fixture_runner')
class NullPredicateExpressionExecutionTests(Harness, unittest.TestCase):
    def test_arithmetic_operand_is_not_reassociated_or_truncated(self):
        setup = ['CREATE NODE TABLE A(id INT64 PRIMARY KEY,value INT64)',
                 'CREATE (:A {id:1,value:2}),(:A {id:2,value:-3})']
        nullable = "CASE WHEN a.id=1 THEN CAST(NULL,'INT64') ELSE a.value END"
        queries = {
            'arithmetic': 'MATCH(a:A) RETURN a.id AS id,'
                '(a.value*4+1) IS NULL AS absent,'
                '(a.value*4+1) IS NOT NULL AS present ORDER BY id',
            'nullable': 'MATCH(a:A) RETURN a.id AS id,(('
                + nullable + ')*4) IS NULL AS absent,(('
                + nullable + ')*4) IS NOT NULL AS present ORDER BY id',
            'count-intermediate': 'MATCH(a:A) RETURN SUM(CASE WHEN (('
                + nullable + ')*4) IS NULL THEN 0 ELSE 3 END) AS n',
            'negation': 'MATCH(a:A) RETURN a.id AS id,'
                'NOT ((a.value*4+1) IS NULL) AS present ORDER BY id',
            'filter': 'MATCH(a:A) WHERE ((' + nullable
                + ')*4) IS NOT NULL RETURN COUNT(*) AS n',
        }
        expected = {'arithmetic': [[1, False, True], [2, False, True]],
                    'nullable': [[1, True, False], [2, False, True]],
                    'count-intermediate': [[3]],
                    'negation': [[1, True], [2, True]], 'filter': [[1]]}
        for implicit in (False, True):
            for name, row in self.execute(setup, queries, implicit=implicit).items():
                self.assertEqual(row['rows'], expected[name], (name, row))


if __name__ == '__main__':
    unittest.main()
