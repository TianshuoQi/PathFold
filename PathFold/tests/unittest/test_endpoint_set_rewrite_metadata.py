"""Fixed-hop endpoint sets require a local duplicate-insensitive consumer.

These tests bind FILL metadata and prepare original queries. They never open a
database or execute either the materialization or the query.
"""
import unittest

from tests.unittest import test_production_rewrite_probe as probe_tests


def schema():
    vertices = [dict(type_id=i, type_name=name, primary_keys=['id'], properties=[
        dict(property_id=0, property_name='id',
             property_type=dict(primitive_type='DT_SIGNED_INT64'))])
        for i, name in enumerate(('A', 'B', 'C', 'D'))]
    edges = [dict(type_id=i, type_name=name, properties=[], vertex_type_pair_relations=[
        dict(source_vertex=source, destination_vertex=target, relation='MANY_TO_MANY')])
        for i, (name, source, target) in enumerate((
            ('R', 'A', 'B'), ('S', 'B', 'C'), ('SC', 'B', 'D'),
            ('E', 'C', 'A'), ('ED', 'D', 'A'),
            ('ShortcutAC', 'A', 'C'), ('ShortcutAD', 'A', 'D')))]
    return dict(schema=dict(vertex_types=vertices, edge_types=edges))


def candidate(branches=('C',), bag_branches=()):
    fills = []
    for label in branches:
        distinct = '' if label in bag_branches else 'DISTINCT '
        fills.append(f'FILL ShortcutA{label}() FROM ('
            'MATCH (a:A)-[:R]->(hidden:B)-[:S|SC]->(target:C:D) '
            f'WITH {distinct}a, target '
            f"WHERE label(a) = 'A' AND label(target) = '{label}' RETURN a, target)")
    return dict(id='endpoint-set', fills=fills, properties=[],
                relations=['ShortcutA' + label for label in branches])


PATTERN = 'MATCH (x:A)-[r:R]->(hidden:B)-[:S]->(y:C) '
FAMILY_PATTERN = 'MATCH (x:A)-[r:R]->(hidden:B)-[:S|SC]->(y:C:D) '


@unittest.skipUnless(probe_tests.PROBE.is_file(), 'build check_index_rewrites first')
class EndpointSetRewriteMetadataTests(unittest.TestCase):
    run_probe = probe_tests.ProductionRewriteProbeTests.run_probe

    def check(self, index, query, parameters=None):
        original = dict(id='original', cypher=query)
        if parameters:
            original['parameter_types'] = parameters
        result, report = self.run_probe([index], [original], declared_schema=schema())
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertTrue(report['candidates'][0]['registered'], report)
        checked = report['queries'][0]
        self.assertTrue(checked['planned'], checked)
        self.assertEqual(checked['columns'], checked['baseline_columns'])
        return checked

    def test_distinct_endpoint_projection_reads_the_set(self):
        row = self.check(candidate(), PATTERN + 'RETURN DISTINCT x.id, y.id')
        self.assertTrue(row['automatic_rewrite_success'], row)
        self.assertIn('ShortcutAC', {read['table'] for read in row['introduced_reads']})

    def test_distinct_count_preserves_external_join_and_group_keys(self):
        row = self.check(candidate(), PATTERN +
            'MATCH (y)-[:E]->(outside:A) '
            'RETURN x.id, outside.id, count(DISTINCT y) AS count')
        self.assertTrue(row['automatic_rewrite_success'], row)
        self.assertIn('E', {read['table'] for read in row['semantic_reads']})

    def test_deterministic_case_and_runtime_parameter_are_retained(self):
        row = self.check(candidate(), PATTERN +
            'WHERE y.id > $minimum RETURN x.id, '
            'count(DISTINCT CASE WHEN y.id > $threshold THEN y.id ELSE NULL END) AS n',
            dict(minimum='INT64', threshold='INT64'))
        self.assertTrue(row['automatic_rewrite_success'], row)
        self.assertEqual(row['runtime_parameters'], row['baseline_runtime_parameters'])

    def test_bag_aggregates_and_distinct_of_an_aggregate_are_not_set_consumers(self):
        for projection in ('count(*) AS n', 'count(y) AS n',
                           'DISTINCT count(*) AS n', 'sum(DISTINCT y.id) AS n'):
            with self.subTest(projection=projection):
                row = self.check(candidate(), PATTERN + 'RETURN ' + projection)
                self.assertFalse(row['automatic_rewrite_success'], row)

    def test_hidden_internal_ids_and_original_edge_identity_are_not_retained(self):
        for tail in ('RETURN DISTINCT id(hidden)',
                     'WHERE id(hidden) <> id(x) RETURN DISTINCT x.id, y.id',
                     'RETURN count(DISTINCT r) AS n'):
            with self.subTest(tail=tail):
                row = self.check(candidate(), PATTERN + tail)
                self.assertFalse(row['automatic_rewrite_success'], row)

    def test_distinct_barrier_must_be_in_current_query_part(self):
        row = self.check(candidate(), PATTERN +
            'WITH x,y MATCH (y)-[:E]->(outside:A) RETURN DISTINCT x.id,outside.id')
        self.assertFalse(row['automatic_rewrite_success'], row)

    def test_optional_scope_requires_a_separate_proof(self):
        row = self.check(candidate(), 'MATCH (x:A), (y:C) '
            'OPTIONAL MATCH (x)-[:R]->(:B)-[:S]->(y) RETURN DISTINCT x.id,y.id')
        self.assertFalse(row['automatic_rewrite_success'], row)

    def test_hidden_identity_from_previous_part_remains_a_required_input(self):
        row = self.check(candidate(), 'MATCH (hidden:B) WHERE hidden.id > 0 WITH hidden ' +
                         PATTERN + 'RETURN DISTINCT x.id,y.id')
        self.assertFalse(row['automatic_rewrite_success'], row)

    def test_complete_set_family_reads_both_physical_partitions(self):
        row = self.check(candidate(('C', 'D')), FAMILY_PATTERN +
            'RETURN x.id,count(DISTINCT y) AS n')
        self.assertTrue(row['automatic_rewrite_success'], row)
        self.assertEqual({'ShortcutAC', 'ShortcutAD'},
                         {read['table'] for read in row['introduced_reads']})

    def test_missing_or_mixed_family_cannot_claim_the_complete_set(self):
        for index in (candidate(), candidate(('C', 'D'), bag_branches=('D',))):
            with self.subTest(index=index):
                row = self.check(index, FAMILY_PATTERN + 'RETURN DISTINCT x.id,y.id')
                self.assertFalse(row['automatic_rewrite_success'], row)


if __name__ == '__main__':
    unittest.main()
