"""COUNT(*) FILLs may supply COUNT of a newly null-extended graph identity."""
import unittest

from tests.unittest import test_production_rewrite_probe as probe_tests


def fixture():
    vertices = []
    for index, label in enumerate(('Person', 'Message')):
        properties = [dict(property_id=0, property_name='id',
                           property_type=dict(primitive_type='DT_SIGNED_INT64')),
                      dict(property_id=1, property_name='nullable_value',
                           property_type=dict(primitive_type='DT_SIGNED_INT64'))]
        if label == 'Message':
            properties.append(dict(property_id=2, property_name='iv_count',
                                   property_type=dict(primitive_type='DT_SIGNED_INT64')))
        vertices.append(dict(type_id=index, type_name=label, primary_keys=['id'], properties=properties))
    declared = dict(schema=dict(vertex_types=vertices, edge_types=[dict(type_id=0, type_name='LIKES',
        properties=[], vertex_type_pair_relations=[dict(source_vertex='Person',
            destination_vertex='Message', relation='MANY_TO_MANY')])]))
    candidate = dict(id='count', fills=[
        'FILL Message(iv_count) FROM (MATCH (p:Person)-[:LIKES]->(m:Message) '
        'RETURN m.id, count(*))'], properties=[dict(table='Message', property='iv_count')])
    return candidate, declared


@unittest.skipUnless(probe_tests.PROBE.is_file(), 'build check_index_rewrites first')
class OptionalCountRewriteMetadataTests(unittest.TestCase):
    run_probe = probe_tests.ProductionRewriteProbeTests.run_probe

    def test_new_optional_node_and_edge_counts_read_the_row_count(self):
        candidate, declared = fixture()
        queries = [dict(id=operand, cypher='MATCH (m:Message) '
            'OPTIONAL MATCH (m)<-[edge:LIKES]-(p:Person) '
            f'RETURN m.id AS id, count({operand}) AS n') for operand in ('p', 'edge')]
        result, report = self.run_probe([candidate], queries, declared_schema=declared)
        self.assertEqual(result.returncode, 0, result.stderr)
        for row in report['queries']:
            self.assertTrue(row['planned'], row)
            self.assertTrue(row['automatic_rewrite_success'], row)
            self.assertEqual(row['columns'], row['baseline_columns'])
            self.assertIn('iv_count', {read.get('property') for read in row['introduced_reads']})

    def test_bound_anchor_nullable_property_and_distinct_are_not_row_counts(self):
        candidate, declared = fixture()
        queries = [dict(id=operand, cypher='MATCH (m:Message) '
            'OPTIONAL MATCH (m)<-[edge:LIKES]-(p:Person) '
            f'RETURN m.id AS id, count({operand}) AS n')
            for operand in ('m', 'p.nullable_value', 'DISTINCT p', 'DISTINCT edge')]
        result, report = self.run_probe([candidate], queries, declared_schema=declared)
        self.assertEqual(result.returncode, 0, result.stderr)
        for row in report['queries']:
            self.assertTrue(row['planned'], row)
            self.assertFalse(row['automatic_rewrite_success'], row)

    def test_identity_from_an_earlier_part_is_not_newly_null_extended(self):
        candidate, declared = fixture()
        query = ('MATCH (p:Person), (m:Message) WITH p, m '
                 'OPTIONAL MATCH (p)-[edge:LIKES]->(m) '
                 'RETURN m.id AS id, count(p) AS n')
        result, report = self.run_probe([candidate], [dict(id='bound-node', cypher=query)],
                                        declared_schema=declared)
        self.assertEqual(result.returncode, 0, result.stderr)
        row = report['queries'][0]
        self.assertTrue(row['planned'], row)
        self.assertFalse(row['automatic_rewrite_success'], row)

    def test_rebinding_an_existing_edge_stays_a_bind_failure(self):
        candidate, declared = fixture()
        query = ('MATCH (p:Person)-[edge:LIKES]->(m:Message) WITH p, edge, m '
                 'OPTIONAL MATCH (p)-[edge:LIKES]->(m) '
                 'RETURN m.id AS id, count(edge) AS n')
        result, report = self.run_probe([candidate], [dict(id='bound-edge', cypher=query)],
                                        declared_schema=declared)
        self.assertEqual(result.returncode, 0, result.stderr)
        row = report['queries'][0]
        self.assertFalse(row['planned'], row)
        self.assertFalse(row['automatic_rewrite_success'], row)
        self.assertIn('Bind relationship edge', row['error'])

    def test_new_filter_on_the_counted_node_keeps_the_source_scan(self):
        candidate, declared = fixture()
        query = ('MATCH (m:Message) OPTIONAL MATCH (m)<-[edge:LIKES]-(p:Person) '
                 'WHERE p.nullable_value > 5 RETURN m.id AS id, count(p) AS n')
        result, report = self.run_probe([candidate], [dict(id='filtered', cypher=query)],
                                        declared_schema=declared)
        self.assertEqual(result.returncode, 0, result.stderr)
        row = report['queries'][0]
        self.assertTrue(row['planned'], row)
        self.assertFalse(row['automatic_rewrite_success'], row)


if __name__ == '__main__':
    unittest.main()
