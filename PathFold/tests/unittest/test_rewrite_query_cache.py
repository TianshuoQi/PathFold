"""Repeated render preparation must retain independent syntax/proof objects."""
import unittest

from myscripts import rewrite_index_query as rewrite


class RewriteQueryCacheTests(unittest.TestCase):
    def test_token_mutation_cannot_change_later_names_literals_or_offsets(self):
        query = "MATCH (a:`UNION`) WHERE a.x = 'MATCH' RETURN a.x AS `RETURN`"
        expected = rewrite.tokens(query)
        altered = rewrite.tokens(query)
        altered[0].update(text='DELETE', begin=999, normalized=('keyword', 'DELETE'))
        altered.pop()
        self.assertEqual(rewrite.tokens(query), expected)
        self.assertNotEqual(rewrite.tokens(query.replace("'MATCH'", "'RETURN'")), expected)

    def test_nested_stage_edits_are_not_retained(self):
        query = 'MATCH (a:A) WITH a AS x RETURN x.id AS id ORDER BY id'
        expected = rewrite.query_stages(query)
        altered = rewrite.query_stages(query)
        altered[0]['items'][0]['alias'] = 'different'
        altered[-1]['items'].clear()
        altered.pop()
        self.assertEqual(rewrite.query_stages(query), expected)

    def test_union_separator_and_nested_domain_evidence_are_private(self):
        query = 'MATCH (a:A) RETURN a.id UNION ALL MATCH (b:B) RETURN b.id'
        expected_spans = rewrite.union_branches(query)
        spans = rewrite.union_branches(query)
        spans[0][0]['end'] = 0
        spans[1][0]['all'] = False
        self.assertEqual(rewrite.union_branches(query), expected_spans)
        expected = rewrite.ensure_catalog_isolation(query)
        altered = rewrite.ensure_catalog_isolation(query)
        altered['union_branches'][0]['safe'] = False
        altered['union_all'].clear()
        self.assertEqual(rewrite.ensure_catalog_isolation(query), expected)

    def test_repeated_invalid_syntax_remains_rejected(self):
        for _ in range(2):
            with self.assertRaisesRegex(ValueError, 'Unbalanced'):
                rewrite.tokens('MATCH (a:A RETURN a')
            with self.assertRaisesRegex(ValueError, 'Catalog isolation'):
                rewrite.ensure_catalog_isolation('MATCH (a) RETURN a')
            with self.assertRaisesRegex(ValueError, 'UNION and CALL'):
                rewrite.query_stages('RETURN 1 UNION RETURN 2')


if __name__ == '__main__':
    unittest.main()
