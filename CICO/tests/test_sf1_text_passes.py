"""Text passes applied after the rewrite (cico/queryparts.py): each keeps the
statement's result; the negative cases are the shapes where it would not."""
import sys
import unittest
from pathlib import Path

sys.path[:0] = [str(Path(__file__).resolve().parents[1])]
from cico import queryparts as q

Q5 = ('MATCH (message:Message)-[cico_r1:HAS_TAG]->(tag1:Tag), (message)-[q5_index:q5_index]->(tag2:Tag) '
      'WHERE (tag1 <> tag2) RETURN sum(q5_index.q5_count) AS `count`')

TCR7 = ('MATCH (mid:Account) WHERE (mid.id = $id) AND (mid.tcr7InCount > 0) WITH mid, mid.tcr7InCount AS cico_f_c0, '
        'CASE WHEN (mid.tcr7InCount = 0) THEN CAST(NULL AS DOUBLE) ELSE mid.tcr7InAmount END AS cico_f_v2 '
        'MATCH (mid) WHERE (mid.tcr7OutCount > 0) WITH cico_f_c0, cico_f_v2, mid.tcr7OutCount AS cico_f_c1, '
        'CASE WHEN (mid.tcr7OutCount = 0) THEN CAST(NULL AS DOUBLE) ELSE mid.tcr7OutAmount END AS cico_f_v3 '
        'WITH sum((cico_f_c0 * cico_f_c1)) AS cico_f_t, sum((cico_f_v2 * CAST(cico_f_c1 AS DOUBLE))) AS cico_f_o_cico_f_v2, '
        'sum((cico_f_v3 * CAST(cico_f_c0 AS DOUBLE))) AS cico_f_o_cico_f_v3 '
        'WITH CASE WHEN (cico_f_t IS NULL) THEN 0 ELSE cico_f_t END AS cico_f_n, '
        'CASE WHEN ((cico_f_t IS NULL) OR (cico_f_t = 0)) THEN CAST(NULL AS DOUBLE) ELSE cico_f_o_cico_f_v2 END AS cico_f_v2, '
        'CASE WHEN ((cico_f_t IS NULL) OR (cico_f_t = 0)) THEN CAST(NULL AS DOUBLE) ELSE cico_f_o_cico_f_v3 END AS cico_f_v3 '
        'UNWIND [cico_f_n] AS cico_k1 RETURN cico_f_n AS numSrc, cico_k1 AS numDst, '
        'ROUND((cico_f_v2 / cico_f_v3), 3) AS inOutRatio')

LOOKUP = ('OPTIONAL MATCH (p1)-[cico_k:KNOWS]->(p2) OPTIONAL MATCH (p2)-[cico_k_:KNOWS]->(p1) '
          'WITH p1, p2, c1, score, CASE WHEN cico_k IS NOT NULL THEN coalesce(cico_k.{a}, 0) > 0 '
          'WHEN cico_k_ IS NOT NULL THEN coalesce(cico_k_.{b}, 0) > 0 '
          'ELSE EXISTS {{ MATCH (p1)<-[:HASCREATOR]-(:COMMENT)-[:HASCREATOR]->(p2) }} END AS cico_exists '
          'WITH DISTINCT p1, p2, c1, score + (CASE WHEN (NOT cico_exists) THEN 0 ELSE {w} END) AS score ')
BI14 = ('MATCH (c1:PLACE)<-[:ISLOCATEDIN]-(p1:PERSON), (p1)-[:KNOWS]-(p2:PERSON) WITH p1, p2, c1, 0 AS score '
        + LOOKUP.format(a='fwd1', b='rev1', w=4) + LOOKUP.format(a='rev1', b='fwd1', w=1)
        + 'RETURN p1.id AS a, p2.id AS b, score')

TAIL = ('MATCH (c:City)<-[:IN]-(p:Person) WITH c, p, p.score AS score '
        'ORDER BY c.name ASC, score DESC, p.id ASC LIMIT 1000 '
        'WITH c, collect(p.id)[1] AS who, collect(score)[1] AS best RETURN c.name AS city, who, best')


class InequalityJoinList(unittest.TestCase):
    def test_lsqb_q5_shape(self):
        text, listed = q.factor_inequality_join(Q5)
        self.assertEqual(listed, 1)
        self.assertIn('USING SCAN message:Message', text)
        self.assertIn('EXISTS { (message)-[:q5_index]->() }', text)
        self.assertIn('[(message)-[cico_r1:HAS_TAG]->(tag1:Tag) | tag1] AS cico_l', text)
        self.assertIn('sum((q5_index.q5_count) * size([tag1 IN cico_l WHERE tag1 <> tag2]))', text)

    def test_same_relationship_type_is_kept(self):
        # relationship uniqueness relates the two arms
        self.assertIsNone(q.factor_inequality_join(Q5.replace('q5_index:q5_index', 'q5_index:HAS_TAG')))

    def test_filter_on_listed_side_with_sum_over_other_side_is_kept(self):
        self.assertIsNone(q.factor_inequality_join(
            Q5.replace('WHERE (tag1 <> tag2)', "WHERE (tag1 <> tag2) AND tag1.name = 'a'")))

    def test_distinct_and_multi_part_are_kept(self):
        self.assertIsNone(q.factor_inequality_join(Q5.replace('RETURN sum', 'RETURN DISTINCT sum')))
        self.assertIsNone(q.factor_inequality_join(Q5.replace('RETURN', 'WITH q5_index RETURN', 1)))


class DeadProjections(unittest.TestCase):
    def test_unread_columns_and_leading_constants(self):
        text = ("WITH TIMESTAMP('2010-06-09') AS s, TIMESTAMP('2010-09-17') AS m MATCH (t:TAG) "
                "WITH t, m, t.c1 AS c1 WITH t, c1, t.c2 AS c2 RETURN t.name AS name, c1, c2")
        self.assertEqual(q.drop_dead_projections(text),
                         'MATCH (t:TAG) WITH t, t.c1 AS c1 WITH t, c1, t.c2 AS c2 RETURN t.name AS name, c1, c2')

    def test_rebound_variable_is_read(self):
        self.assertEqual(q.drop_dead_projections('MATCH (a:X) WITH a, a.y AS b MATCH (a:X)-[:R]->(c) RETURN c'),
                         'MATCH (a:X) WITH a MATCH (a:X)-[:R]->(c) RETURN c')

    def test_star_distinct_and_aggregates_are_kept(self):
        self.assertIsNone(q.drop_dead_projections('MATCH (a:X) WITH a, a.y AS b MATCH (c:X) RETURN *'))
        self.assertIsNone(q.drop_dead_projections('MATCH (a:X) WITH DISTINCT a, a.y AS b RETURN a'))
        self.assertIsNone(q.drop_dead_projections('MATCH (a:X) WITH a, count(*) AS n RETURN a'))

    def test_constant_read_later_is_kept(self):
        self.assertIsNone(q.drop_dead_projections('WITH 1 AS one MATCH (a) WHERE a.v = one RETURN a'))


class MatchedEdgeLookups(unittest.TestCase):
    def test_lookups_read_the_matched_edge(self):
        text, premise = q.fold_matched_edge_lookups(BI14, lambda rel: f'unique_undirected_edge: {rel}')
        self.assertEqual(premise, 'unique_undirected_edge: KNOWS')
        self.assertIn('(p1)-[cico_e:KNOWS]-(p2)', text)
        self.assertEqual(text.count('OPTIONAL MATCH'), 1)
        self.assertIn('OPTIONAL MATCH (p1)-[cico_d:KNOWS]->(p2)', text)
        self.assertNotIn('EXISTS', text)
        self.assertIn('CASE WHEN cico_d IS NOT NULL THEN coalesce(cico_e.fwd1, 0) > 0 '
                      'ELSE coalesce(cico_e.rev1, 0) > 0 END', text)
        self.assertIn('CASE WHEN cico_fwd THEN coalesce(cico_e.rev1, 0) > 0 '
                      'ELSE coalesce(cico_e.fwd1, 0) > 0 END', text)

    def test_needs_the_one_edge_per_pair_constraint(self):
        self.assertIsNone(q.fold_matched_edge_lookups(BI14, lambda rel: None))

    def test_needs_the_edge_in_the_first_part(self):
        self.assertIsNone(q.fold_matched_edge_lookups(
            BI14.replace('(p1)-[:KNOWS]-(p2:PERSON)', '(p2:PERSON)'), lambda rel: 'premise'))


class OrderedFirstArgmin(unittest.TestCase):
    def test_first_row_per_group_by_keys(self):
        text = q.ordered_first_argmin(TAIL)
        self.assertIsNotNone(text)
        self.assertIn('ORDER BY c.name ASC, score DESC, p.id ASC LIMIT 1000', text)
        self.assertNotIn('collect(p.id)[1]', text)
        self.assertIn('max(cico_r.cico_o1)', text)              # score DESC
        self.assertIn('min(cico_r.cico_o2)', text)              # p.id ASC
        self.assertIn('cico_first.cico_o2 AS who', text)
        self.assertIn('cico_first.cico_o1 AS best', text)
        self.assertTrue(text.endswith('RETURN c.name AS city, who, best'))

    def test_picks_must_be_order_keys(self):
        self.assertIsNone(q.ordered_first_argmin(TAIL.replace('collect(p.id)[1]', 'collect(p.name)[1]')))

    def test_needs_a_limit(self):
        self.assertIsNone(q.ordered_first_argmin(TAIL.replace(' LIMIT 1000', '')))


class KeyedProduct(unittest.TestCase):
    def test_tcr7(self):
        text = q.collapse_keyed_product(TCR7, lambda label, prop: (label, prop) == ('Account', 'id'))
        self.assertEqual(text, (
            'OPTIONAL MATCH (mid:Account {id: $id}) WHERE (mid.tcr7InCount > 0) AND (mid.tcr7OutCount > 0) '
            'WITH coalesce((mid.tcr7InCount * mid.tcr7OutCount), 0) AS cico_f_n, '
            '(mid.tcr7InAmount * CAST(mid.tcr7OutCount AS DOUBLE)) AS cico_f_v2, '
            '(mid.tcr7OutAmount * CAST(mid.tcr7InCount AS DOUBLE)) AS cico_f_v3 '
            'UNWIND [cico_f_n] AS cico_k1 RETURN cico_f_n AS numSrc, cico_k1 AS numDst, '
            'ROUND((cico_f_v2 / cico_f_v3), 3) AS inOutRatio'))

    def test_needs_a_primary_key(self):
        self.assertIsNone(q.collapse_keyed_product(TCR7, lambda label, prop: False))

    def test_needs_positive_counts_for_the_empty_test(self):
        # without `> 0` facts the zero test is not decided: unchanged
        self.assertIsNone(q.collapse_keyed_product(
            TCR7.replace('(mid.tcr7InCount > 0)', '(mid.tcr7InCount >= 0)'),
            lambda label, prop: (label, prop) == ('Account', 'id')))


BI4 = ('MATCH (forum:Forum)-[e:BI4_FORUM_COUNTRY_MEMBERS]->(country:Place) WHERE (forum.creationDate > $date) '
       'WITH country, forum, max(e.memberCount) AS numberOfMembers '
       'WITH forum, max(numberOfMembers) AS numberOfMembers ORDER BY numberOfMembers DESC LIMIT 100 RETURN forum')


class PairGroups(unittest.TestCase):
    def test_one_edge_per_pair_group_is_the_edge(self):
        text, premise = q.collapse_pair_groups(BI4, lambda rel: 'premise')
        self.assertEqual(premise, 'premise')
        self.assertIn('WITH country, forum, e.memberCount AS numberOfMembers WITH forum, max(numberOfMembers)', text)

    def test_needs_the_premise_and_both_endpoints_as_keys(self):
        self.assertIsNone(q.collapse_pair_groups(BI4, lambda rel: None))
        self.assertIsNone(q.collapse_pair_groups(BI4.replace('WITH country, forum,', 'WITH forum,', 1),
                                                 lambda rel: 'premise'))
        self.assertIsNone(q.collapse_pair_groups(BI4.replace(']->(country', ']-(country'), lambda rel: 'premise'))
        self.assertIsNone(q.collapse_pair_groups(BI4.replace('max(e.memberCount)', 'sum(e.memberCount)'),
                                                 lambda rel: 'premise'))
        self.assertIsNone(q.collapse_pair_groups('UNWIND [1] AS x ' + BI4, lambda rel: 'premise'))

    def test_fill_grouped_by_both_endpoint_keys(self):
        self.assertTrue(q.fill_pair_keyed('MATCH (c)<-[:P]-(m)<-[:H]-(f) RETURN f.id, c.id, count(m)'))
        self.assertTrue(q.fill_pair_keyed('MATCH (a)-[:R]->(b) RETURN DISTINCT a.id, b.id'))
        self.assertFalse(q.fill_pair_keyed('MATCH (a)-[:R]->(b) RETURN a.id, b.id, a.x'))
        self.assertFalse(q.fill_pair_keyed('MATCH (a)-[:R]->(b) RETURN a.id, b.id'))
        self.assertFalse(q.fill_pair_keyed('MATCH (a)-[:R]->(b)-[:S]->(c) RETURN a.id, b.id, c.id, count(*)'))


Q2 = ('MATCH (p:Part)<-[:PS_PART]-(ps:PartSupp)-[:PS_SUPP]->(s:Supplier) USING SCAN p:Part '
      'WHERE p.size = $size WITH p, min(ps.supplycost) AS m MATCH (p)<-[:PS_PART]-(ps2) RETURN p.id')


class ScanHints(unittest.TestCase):
    def test_hint_goes_where_the_variable_is_first_bound(self):
        out = ('MATCH (ps:PartSupp)-[r:PS_PART]->(p:Part) WHERE (p.size = $size) WITH p, min(ps.supplycost) AS m '
               'MATCH (ps2:PartSupp)-[r2:PS_PART]->(p) RETURN p.id')
        text, hints = q.restore_scan_hints(Q2, out)
        self.assertEqual(hints, ['p:Part'])
        self.assertTrue(text.startswith('MATCH (ps:PartSupp)-[r:PS_PART]->(p:Part) USING SCAN p:Part WHERE'))
        self.assertEqual(text.count('USING'), 1)

    def test_bound_or_relabelled_variable_is_left(self):
        self.assertIsNone(q.restore_scan_hints(Q2, 'MATCH (x:Part) WITH x AS p MATCH (p:Part)-[:R]->() RETURN p'))
        self.assertIsNone(q.restore_scan_hints(Q2, 'MATCH (p:Supplier) RETURN p'))
        self.assertIsNone(q.restore_scan_hints(Q2, 'OPTIONAL MATCH (p:Part) RETURN p'))
        self.assertIsNone(q.restore_scan_hints(Q2.replace(' USING SCAN p:Part', ''), 'MATCH (p:Part) RETURN p'))


class NeverNullGuards(unittest.TestCase):
    def test_guard_on_a_never_null_column(self):
        text = ('MATCH (c:Customer) WITH CASE WHEN (c.cnt IS NULL) THEN 0 ELSE c.cnt END AS n, '
                'CASE WHEN c.other IS NULL THEN 0 ELSE c.other END AS o RETURN n, o')
        out, used = q.drop_never_null_guards(text, lambda label, p: (label, p) == ('Customer', 'cnt'))
        self.assertEqual(used, ['Customer.cnt'])
        self.assertEqual(out, 'MATCH (c:Customer) WITH c.cnt AS n, '
                              'CASE WHEN c.other IS NULL THEN 0 ELSE c.other END AS o RETURN n, o')

    def test_every_table_of_a_union_label(self):
        text = 'MATCH (m:COMMENT:POST) RETURN sum(CASE WHEN (m.likes IS NULL) THEN 0 ELSE m.likes END) AS n'
        self.assertIsNone(q.drop_never_null_guards(text, lambda label, p: label == 'COMMENT'))
        out, used = q.drop_never_null_guards(text, lambda label, p: True)
        self.assertEqual(out, 'MATCH (m:COMMENT:POST) RETURN sum(m.likes) AS n')
        self.assertEqual(used, ['COMMENT.likes', 'POST.likes'])
        self.assertIsNone(q.drop_never_null_guards(text.replace(':COMMENT:POST', ':COMMENT|POST'),
                                                   lambda label, p: True))

    def test_positive_guard_on_a_nonnegative_column(self):
        text = ('MATCH (t:Tag) WITH t, CASE WHEN (t.c1 > 0) THEN t.c1 ELSE 0 END AS a, '
                'CASE WHEN (t.c2 > 0) THEN t.c2 ELSE 0 END AS b RETURN a, b')
        out, used = q.drop_never_null_guards(text, lambda label, p: True, lambda label, p: p == 'c1')
        self.assertEqual(out, 'MATCH (t:Tag) WITH t, t.c1 AS a, CASE WHEN (t.c2 > 0) THEN t.c2 ELSE 0 END AS b RETURN a, b')
        self.assertEqual(used, ['Tag.c1'])
        self.assertIsNone(q.drop_never_null_guards(text, lambda label, p: True))

    def test_unlabelled_variable_is_left(self):
        self.assertIsNone(q.drop_never_null_guards('MATCH (c) RETURN CASE WHEN c.cnt IS NULL THEN 0 ELSE c.cnt END',
                                                   lambda label, p: True))

    def test_fill_values(self):
        self.assertEqual(q.fill_node_values('MATCH (o)-[:O_CUST]->(c) RETURN c.id, count(*)'), ['count(*)'])
        self.assertIsNone(q.fill_node_values('MATCH (c) RETURN c.id'))


class _Constraint:
    def __init__(self, kind, rel):
        self.kind, self.rel = kind, rel

    def describe(self):
        return f'{self.kind}: -[:{self.rel}]- per pair'


class _Constraints:
    items = [_Constraint('unique_undirected_edge', 'KNOWS')]


SUBSET_SCAN = ('MATCH (personA:Person)-[cico_pair:BI20_STUDY_KNOWS]-(personB:Person) '
               'RETURN id(personA) AS source, id(personB) AS target, '
               '(toInteger(min(cico_pair.bi20MinYearGap)) + 1) AS weight')


class UniquePairOverEdgeSubset(unittest.TestCase):
    def test_subset_inherits_base_uniqueness(self):
        text, premise = q.project_unique_relationship_pair(
            SUBSET_SCAN, _Constraints, {'BI20_STUDY_KNOWS': 'KNOWS'})
        self.assertIn('(toInteger(cico_pair.bi20MinYearGap) + 1) AS weight', text)
        self.assertNotIn('min(', text)
        self.assertEqual(premise, 'unique_undirected_edge: -[:KNOWS]- per pair')

    def test_unproven_subset_keeps_the_aggregate(self):
        self.assertIsNone(q.project_unique_relationship_pair(SUBSET_SCAN, _Constraints))

    def test_base_edge_still_needs_its_filter_shape(self):
        text = SUBSET_SCAN.replace('BI20_STUDY_KNOWS]-(personB:Person)',
                                   'KNOWS]-(personB:Person) WHERE (cico_pair.c > 0)')
        projected, premise = q.project_unique_relationship_pair(text, _Constraints)
        self.assertIn('WHERE (cico_pair.c > 0)', projected)
        self.assertEqual(premise, 'unique_undirected_edge: -[:KNOWS]- per pair')


if __name__ == '__main__':
    unittest.main()
