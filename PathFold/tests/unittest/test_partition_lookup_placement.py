"""Only proved unique summary reads may move after partition deduplication."""
import unittest

from myscripts.index_rewrite_group_uniqueness import partition_read_after_distinct
from myscripts.index_native_materialization import native_realizations
from myscripts.rewrite_index_query import render_query
from tests.unittest import test_index_distinct_partitions as simple
from tests.unittest import test_partition_enumeration_execution as bound


class PartitionLookupProofTests(unittest.TestCase):
    def fixture(self):
        query, use, accesses, candidates, commands = simple.fixture()
        candidate = candidates[use['candidate_ids'][0]]
        candidate['storage']['unique_key'] = True
        use['query_part']['clauses'][-1]['bound_before'] = ['_g', '_k']
        return query, use, accesses, candidates

    def test_unique_prebound_vertex_count_is_read_after_key_distinct(self):
        query, use, accesses, candidates = self.fixture()
        cid = use['candidate_ids'][0]
        self.assertTrue(partition_read_after_distinct(use, candidates[cid], accesses[cid]))
        rendered = render_query(query, [use], accesses, candidates)
        self.assertEqual(rendered['status'], 'rewritten', rendered)
        self.assertIn('WITH DISTINCT `g`, `k`\nRETURN', rendered['cypher'])
        self.assertNotIn('_partition_count', rendered['cypher'])
        self.assertNotIn('WHEN SUM(', rendered['cypher'])
        self.assertIn('SUM(CASE WHEN `k` IS NULL THEN 0 ELSE', rendered['cypher'])
        self.assertTrue(rendered['evidence']['stages'][0]['partition_lookup_after_distinct'])

    def test_lookup_placement_requires_unique_bound_final_optional_region(self):
        for case in ('nonunique', 'existing_edge', 'unbound_key', 'dropped_key',
                     'mandatory', 'read_filter', 'clause_filter', 'following_clause'):
            with self.subTest(case=case):
                _, use, accesses, candidates = self.fixture()
                cid = use['candidate_ids'][0]
                candidate, access = candidates[cid], accesses[cid]
                if case == 'nonunique': candidate['storage']['unique_key'] = False
                elif case == 'existing_edge': candidate['storage']['kind'] = access['native_kind'] = 'edge'
                elif case == 'unbound_key': use['query_part']['clauses'][-1]['bound_before'] = ['_g']
                elif case == 'dropped_key': use['recoveries'][0]['deduplicate_bindings'] = ['_g']
                elif case == 'mandatory': use['reads'][0]['optional'] = False
                elif case == 'read_filter': use['reads'][0]['match_predicates'] = [{'cypher': 'k.active'}]
                elif case == 'clause_filter': use['query_part']['clauses'][-1]['predicates'] = [{'cypher': 'k.active'}]
                else: use['query_part']['clauses'].append({'optional': False, 'relationships': []})
                self.assertFalse(partition_read_after_distinct(use, candidate, access))

    def test_count_default_simplification_requires_exact_presence_proof(self):
        query, use, accesses, candidates = self.fixture()
        cid = use['candidate_ids'][0]
        accesses[cid]['presence_proof']['source_sha256'] = 'stale'
        rendered = render_query(query, [use], accesses, candidates)
        self.assertEqual(rendered['status'], 'rewritten', rendered)
        self.assertNotIn('SUM(CASE WHEN `k` IS NULL', rendered['cypher'])


@unittest.skipUnless(bound.ENGINE.is_file(), 'Build enumerate_bi_history')
class BoundPartitionLookupTests(unittest.TestCase):
    def test_generic_two_key_summary_lookup_follows_distinct(self):
        query = ('MATCH(f:FORUM)-[:HASMEMBER]->(p:PERSON) OPTIONAL MATCH '
                 '(f)-[:CONTAINEROF]->(:POST)<-[:REPLYOF*0..]-(m:COMMENT:POST)'
                 '-[:HASCREATOR]->(p) RETURN p.id AS id,count(DISTINCT m) AS n')
        enumeration = bound.BoundPartitionTests().enumerate(query, {})
        native, accesses, _, failures = native_realizations(enumeration,
            {label: 'id' for label in ('PERSON', 'PLACE', 'FORUM', 'COMMENT', 'POST', 'TAG', 'TAGCLASS')})
        self.assertFalse(failures)
        candidates = {c['id']: c for c in native['candidates']}
        use = next(u for u in native['uses'] if any(r['rule'] == 'R2partition' for r in u['recoveries']))
        rendered = render_query(query, [use], accesses, candidates)
        self.assertEqual(rendered['status'], 'rewritten', rendered)
        self.assertLess(rendered['cypher'].index('WITH DISTINCT'), rendered['cypher'].index('OPTIONAL MATCH'))
        self.assertNotIn('REPLYOF', rendered['cypher'])
        self.assertIn('SUM(CASE WHEN', rendered['cypher'])
        self.assertTrue(rendered['evidence']['stages'][0]['partition_lookup_after_distinct'])


if __name__ == '__main__':
    unittest.main()
