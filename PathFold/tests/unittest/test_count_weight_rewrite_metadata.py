"""An indexed row count weights identities in the remaining mandatory graph."""
import unittest

from tests.unittest import test_production_rewrite_probe as probe_tests


def fixture():
    vertices = [dict(type_id=i, type_name=name, primary_keys=['id'], properties=[
        dict(property_id=0, property_name='id', property_type=dict(primitive_type='DT_SIGNED_INT64')),
        dict(property_id=1, property_name='value', property_type=dict(primitive_type='DT_SIGNED_INT64'))])
        for i, name in enumerate(('A', 'B', 'C', 'D'))]
    edges = [dict(type_id=i, type_name=name, properties=([] if name != 'Pair' else [
        dict(property_id=0, property_name='iv_count', property_type=dict(primitive_type='DT_SIGNED_INT64'))]),
        vertex_type_pair_relations=[dict(source_vertex=left, destination_vertex=right, relation='MANY_TO_MANY')])
        for i, (name, left, right) in enumerate((('R', 'A', 'B'), ('S', 'B', 'C'),
                                               ('T', 'C', 'D'), ('Pair', 'A', 'C')))]
    candidate = dict(id='row-count', fills=[
        'FILL Pair() FROM (MATCH (a:A)-[:R]->(hidden:B)-[:S]->(b:C) '
        'RETURN a.id, b.id, count(*))'], relations=['Pair'], properties=[])
    return dict(schema=dict(vertex_types=vertices, edge_types=edges)), candidate


PATTERN = 'MATCH (x:A)-[:R]->(hidden:B)-[:S]->(y:C)-[outside:T]->(z:D) '


@unittest.skipUnless(probe_tests.PROBE.is_file(), 'build check_index_rewrites first')
class CountWeightMetadataTests(unittest.TestCase):
    run_probe = probe_tests.ProductionRewriteProbeTests.run_probe

    def check(self, query):
        schema, candidate = fixture()
        result, report = self.run_probe([candidate], [dict(id='original', cypher=query)],
                                        declared_schema=schema)
        self.assertEqual(result.returncode, 0, result.stderr)
        row = report['queries'][0]
        self.assertTrue(row['planned'], row)
        self.assertEqual(row['columns'], row['baseline_columns'])
        return row

    def test_outside_node_and_edge_counts_use_source_multiplicity(self):
        for operand in ('z', 'outside'):
            with self.subTest(operand=operand):
                row = self.check(PATTERN + f'RETURN x.id, count({operand}) AS n ORDER BY n DESC')
                self.assertTrue(row['automatic_rewrite_success'], row)
                self.assertIn('iv_count', {r.get('property') for r in row['semantic_reads']})
                relations = {r['table'] for r in row['semantic_reads'] if r['kind'] == 'relationship'}
                self.assertIn('Pair', relations)
                self.assertIn('T', relations)
                self.assertNotIn('R', relations)
                self.assertNotIn('S', relations)

    def test_retained_nullable_aggregates_receive_a_proved_weight(self):
        for aggregate in ('count(z.value)', 'sum(z.value)'):
            with self.subTest(aggregate=aggregate):
                row = self.check(PATTERN + 'RETURN x.id, ' + aggregate + ' AS n')
                self.assertTrue(row['automatic_rewrite_success'], row)
                self.assertIn('Pair', {r['table'] for r in row['semantic_reads']})
                self.assertIn('T', {r['table'] for r in row['semantic_reads']})
                self.assertNotIn('R', {r['table'] for r in row['semantic_reads']})
                self.assertNotIn('S', {r['table'] for r in row['semantic_reads']})
                expression = ('CASE WHEN IS_NULL(z.value) THEN 0 ELSE Pair.iv_count'
                              if aggregate.startswith('count') else '*(z.value,Pair.iv_count)')
                self.assertIn(expression, row['logical_plan'])

    def test_hidden_values_and_unproved_aggregates_keep_the_source_graph(self):
        for aggregate in ('sum(hidden.value)', 'count(hidden.value)', 'avg(hidden.value)'):
            with self.subTest(aggregate=aggregate):
                self.assertFalse(self.check(PATTERN + 'RETURN x.id, ' + aggregate + ' AS n')
                                 ['automatic_rewrite_success'])

    def test_every_aggregate_must_preserve_source_multiplicity(self):
        for counted in ('z', 'hidden'):
            for other in ('sum(z.value)', 'avg(z.value)', 'count(z.value)', 'count(DISTINCT z)'):
                with self.subTest(counted=counted, other=other):
                    row = self.check(PATTERN + 'RETURN x.id, count(' + counted +
                                     ') AS n, ' + other + ' AS extra')
                    allowed = other in ('sum(z.value)', 'avg(z.value)', 'count(z.value)')
                    self.assertEqual(row['automatic_rewrite_success'], allowed, row)
                    if other == 'avg(z.value)':
                        self.assertIn('SUM(*(z.value,Pair.iv_count))', row['logical_plan'])
                        self.assertIn('SUM(CASE WHEN IS_NULL(z.value) THEN 0 ELSE Pair.iv_count)',
                                      row['logical_plan'])
                    if allowed:
                        self.assertIn('iv_count', {r.get('property') for r in row['semantic_reads']})
                        self.assertNotIn('R', {r['table'] for r in row['semantic_reads']})
                        self.assertNotIn('S', {r['table'] for r in row['semantic_reads']})

    def test_all_ordinary_graph_counts_receive_the_same_row_weight(self):
        for other in ('count(outside)', 'count(hidden)', 'count(*)'):
            with self.subTest(other=other):
                row = self.check(PATTERN + 'RETURN x.id, count(z) AS n, ' + other + ' AS extra')
                self.assertTrue(row['automatic_rewrite_success'], row)
                self.assertIn('iv_count', {read.get('property') for read in row['semantic_reads']})
                relations = {read['table'] for read in row['semantic_reads']
                             if read['kind'] == 'relationship'}
                self.assertIn('Pair', relations)
                self.assertIn('T', relations)
                self.assertNotIn('R', relations)
                self.assertNotIn('S', relations)

    def test_hidden_filter_cannot_be_applied_after_counting(self):
        for predicate in ('hidden.id > 0', 'id(hidden) <> id(x)'):
            with self.subTest(predicate=predicate):
                self.assertFalse(self.check(PATTERN + 'WHERE ' + predicate +
                                            ' RETURN x.id, count(z) AS n')['automatic_rewrite_success'])

    def test_previously_bound_hidden_node_is_not_an_unrestricted_count_group(self):
        self.assertFalse(self.check('MATCH (hidden:B) WHERE hidden.id > 0 WITH hidden ' +
                                    PATTERN + 'RETURN x.id, count(z) AS n')['automatic_rewrite_success'])

    def test_global_empty_count_requires_a_separate_zero_row_proof(self):
        self.assertFalse(self.check(PATTERN + 'RETURN count(z) AS n')
                         ['automatic_rewrite_success'])

    def test_optional_bound_identity_does_not_use_the_optional_row_count(self):
        self.assertFalse(self.check('MATCH (z:D) OPTIONAL MATCH '
            '(x:A)-[:R]->(hidden:B)-[:S]->(y:C)-[:T]->(z) '
            'RETURN z.id, count(z) AS n')['automatic_rewrite_success'])


if __name__ == '__main__':
    unittest.main()
