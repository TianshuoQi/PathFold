import unittest
from selection.sample_source_cardinality import prepare, summarize


class SourceSamplingTest(unittest.TestCase):
    def test_complete_aggregate_groups_and_zero_keys(self):
        job = prepare('MATCH (p:PERSON)-[:HASCREATOR]-(m:POST) RETURN p AS key_0, count(m) AS value_0',
                      [['PERSON']], {'PERSON': 100}, lambda _, n: [1, 2], 2)
        self.assertIn('WITH * WHERE `p`.id IN [1,2]\nWITH p AS __sample_0, count(m) AS __sample_1', job['query'])
        result = summarize(job, [[1, 1]])
        self.assertEqual(result['estimated_rows'], 50)
        self.assertEqual(result['sample_size'], 2)
        self.assertGreater(result['standard_error_rows'], 0)

    def test_distinct_keeps_all_original_projection_items(self):
        job = prepare('MATCH (p:PERSON)-[:KNOWS]-(q:PERSON) RETURN DISTINCT p.id, q.id',
                      [['PERSON'], ['PERSON']], {'PERSON': 100}, lambda _, n: [1], 1)
        self.assertIn('WITH DISTINCT p.id AS __sample_0, q.id AS __sample_1', job['query'])
        self.assertNotIn('__sample_1.id', job['query'])

    def test_failures_are_unknown_not_empty(self):
        with self.assertRaisesRegex(ValueError, 'Zero sample hits'):
            summarize({'sample_ids': [1], 'population': 100}, [])
        with self.assertRaisesRegex(ValueError, 'row-removing tail'):
            prepare('MATCH (p:PERSON) RETURN p LIMIT 2', [['PERSON']], {'PERSON': 100}, lambda _, n: [1])
        with self.assertRaisesRegex(ValueError, 'single-label'):
            prepare('MATCH (m:COMMENT:POST) RETURN m', [['COMMENT', 'POST']], {}, lambda _, n: [1])

    def test_full_sample_exact(self):
        result = summarize({'sample_ids': [1, 2], 'population': 2, 'label': 'PERSON'}, [[1, 5], [2, 10]])
        self.assertEqual(result['estimated_rows'], 15)
        self.assertEqual(result['standard_error_rows'], 0)


if __name__ == '__main__':
    unittest.main()
