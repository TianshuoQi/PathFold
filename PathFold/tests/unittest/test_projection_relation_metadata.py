"""Implicit reads of row-preserving derived relations; compiler metadata only."""
import unittest

from tests.unittest import test_production_rewrite_probe as probe_tests


def schema():
    vertices = [dict(type_id=i, type_name=name, primary_keys=['id'], properties=[
        dict(property_id=0, property_name='id', property_type={'primitive_type': 'DT_SIGNED_INT64'})])
        for i, name in enumerate(('A', 'B', 'C'))]
    edges = [dict(type_id=i, type_name=name, properties=[], vertex_type_pair_relations=[
        dict(source_vertex=src, destination_vertex=dst, relation='MANY_TO_MANY')])
        for i, (name, src, dst) in enumerate((('R', 'A', 'B'), ('S', 'A', 'C'),
                                            ('DB', 'B', 'A'), ('DC', 'C', 'A')))]
    return dict(schema=dict(vertex_types=vertices, edge_types=edges))


def candidate(*, branches=('B',), distinct=False, post='', tail='', predicate=''):
    fills = []
    for label in branches:
        fills.append(f'FILL D{label}() FROM ('
            'MATCH (a:A)-[:R|S]->(b:B:C) ' + predicate + ' '
            'WITH ' + ('DISTINCT ' if distinct else '') + 'b AS k0, a AS k1 '
            f"WHERE label(k0) = '{label}' AND label(k1) = 'A' " + post + ' '
            'RETURN k0, k1 ' + tail + ')')
    return dict(id='bag', fills=fills, properties=[], relations=['D' + label for label in branches])


@unittest.skipUnless(probe_tests.PROBE.is_file(), 'build check_index_rewrites first')
class ProjectionRelationMetadataTests(unittest.TestCase):
    run_probe = probe_tests.ProductionRewriteProbeTests.run_probe

    def check(self, index, query):
        result, report = self.run_probe([index], [dict(id='original', cypher=query)],
                                        declared_schema=schema())
        self.assertEqual(result.returncode, 0, result.stderr)
        checked = report['queries'][0]
        self.assertTrue(checked['planned'], checked)
        self.assertEqual(checked['columns'], checked['baseline_columns'])
        return checked

    def test_typed_node_endpoints_preserve_direction_and_bag_count(self):
        checked = self.check(candidate(), 'MATCH (:A)-[:R]->(:B) RETURN count(*) AS n')
        self.assertTrue(checked['automatic_rewrite_success'], checked)
        self.assertIn('DB', {r['table'] for r in checked['introduced_reads']})
        self.assertNotIn('R', {r['table'] for r in checked['semantic_reads']})

    def test_complete_family_reads_every_typed_partition(self):
        checked = self.check(candidate(branches=('B', 'C')),
                             'MATCH (a:A)-[:R|S]->(b:B:C) RETURN a.id, count(*) AS n')
        self.assertTrue(checked['automatic_rewrite_success'], checked)
        self.assertEqual({'DB', 'DC'}, {r['table'] for r in checked['introduced_reads']})

    def test_missing_family_member_cannot_drop_source_rows(self):
        checked = self.check(candidate(),
                             'MATCH (a:A)-[:R|S]->(b:B:C) RETURN a.id, count(*) AS n')
        self.assertFalse(checked['automatic_rewrite_success'], checked)

    def test_distinct_source_cannot_replace_a_bag(self):
        checked = self.check(candidate(distinct=True),
                             'MATCH (:A)-[:R]->(:B) RETURN count(*) AS n')
        self.assertFalse(checked['automatic_rewrite_success'], checked)

    def test_original_relationship_identity_is_not_replaced_by_derived_identity(self):
        checked = self.check(candidate(),
                             'MATCH (:A)-[r:R]->(:B) RETURN count(DISTINCT r) AS n')
        self.assertFalse(checked['automatic_rewrite_success'], checked)

    def test_extra_dispatch_filter_or_limit_does_not_authorize_unfiltered_read(self):
        for index in (candidate(post='AND k1.id > 0'), candidate(tail='LIMIT 1')):
            with self.subTest(index=index):
                checked = self.check(index, 'MATCH (:A)-[:R]->(:B) RETURN count(*) AS n')
                self.assertFalse(checked['automatic_rewrite_success'], checked)

    def test_source_predicate_still_has_to_match_original(self):
        index = candidate(predicate='WHERE a.id > 0')
        checked = self.check(index, 'MATCH (:A)-[:R]->(:B) RETURN count(*) AS n')
        self.assertFalse(checked['automatic_rewrite_success'], checked)
        checked = self.check(index, 'MATCH (x:A)-[:R]->(:B) WHERE x.id > 0 RETURN count(*) AS n')
        self.assertTrue(checked['automatic_rewrite_success'], checked)


if __name__ == '__main__':
    unittest.main()
