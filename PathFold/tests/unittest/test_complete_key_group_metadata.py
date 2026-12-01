"""Complete per-key DISTINCT counts through normal prepare, no execution."""
import unittest

from tests.unittest import test_production_rewrite_probe as probe_tests


def schema():
    vertices = [dict(type_id=0, type_name='P', primary_keys=['id'], properties=[
        dict(property_id=0, property_name='id', property_type={'primitive_type': 'DT_SIGNED_INT64'})])]
    edges = [dict(type_id=i, type_name=name, properties=([] if name != 'Pair' else [
        dict(property_id=0, property_name='iv_count', property_type={'primitive_type': 'DT_SIGNED_INT64'})]),
        vertex_type_pair_relations=[dict(source_vertex='P', destination_vertex='P', relation='MANY_TO_MANY')])
        for i, name in enumerate(('K', 'S', 'Pair'))]
    return dict(schema=dict(vertex_types=vertices, edge_types=edges))


SOURCE = 'MATCH (a:P)-[:K]-(middle:P)-[:K]-(b:P) RETURN a.id, b.id, count(DISTINCT middle)'
MATCH = 'MATCH (x:P)-[:K]-(m:P)-[:K]-(y:P), (x)-[:S]->(y) '


def partitioned_fixture():
    vertices = [dict(type_id=i, type_name=name, primary_keys=['id'], properties=[
        dict(property_id=0, property_name='id',
             property_type=dict(primitive_type='DT_SIGNED_INT64'))])
        for i, name in enumerate(('A', 'B', 'C', 'M'))]
    definitions = (('R', [('A', 'M')]), ('S', [('M', 'B'), ('M', 'C')]),
                   ('Outer', [('A', 'B'), ('A', 'C')]),
                   ('PairAB', [('A', 'B')]), ('PairAC', [('A', 'C')]))
    edges = [dict(type_id=i, type_name=name,
        properties=([dict(property_id=0, property_name='iv_count',
                         property_type=dict(primitive_type='DT_SIGNED_INT64'))]
                    if name.startswith('Pair') else []),
        vertex_type_pair_relations=[dict(source_vertex=left, destination_vertex=right,
                                         relation='MANY_TO_MANY') for left, right in pairs])
        for i, (name, pairs) in enumerate(definitions)]
    candidate = dict(id='partitioned', fills=[
        f'FILL PairA{label}() FROM (MATCH (a:A)-[:R]->(middle:M)-[:S]->(b:{label}) '
        'RETURN a.id,b.id,count(DISTINCT middle))' for label in ('B', 'C')],
        relations=['PairAB', 'PairAC'], properties=[])
    return dict(schema=dict(vertex_types=vertices, edge_types=edges)), candidate


@unittest.skipUnless(probe_tests.PROBE.is_file(), 'build check_index_rewrites first')
class CompleteKeyGroupMetadataTests(unittest.TestCase):
    run_probe = probe_tests.ProductionRewriteProbeTests.run_probe

    def check(self, query, source=SOURCE):
        result, report = self.run_probe([dict(id='complete', fills=['FILL Pair() FROM (' + source + ')'],
            properties=[], relations=['Pair'])], [dict(id='original', cypher=query)], declared_schema=schema())
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertTrue(report['candidates'][0]['registered'], report['candidates'])
        checked = report['queries'][0]
        self.assertTrue(checked['planned'], checked)
        self.assertEqual(checked['columns'], checked['baseline_columns'])
        return checked

    def test_complete_pair_count_survives_repeated_outer_witnesses(self):
        checked = self.check(MATCH + 'RETURN x.id, y.id, count(DISTINCT m) AS n ORDER BY n DESC')
        self.assertTrue(checked['automatic_rewrite_success'], checked)
        relations = {r['table'] for r in checked['semantic_reads'] if r['kind'] == 'relationship'}
        self.assertIn('Pair', relations)
        self.assertIn('S', relations)
        self.assertNotIn('K', relations)
        self.assertIn('iv_count', {r.get('property') for r in checked['semantic_reads']})

    def test_merged_keys_global_count_and_other_aggregates_are_rejected(self):
        for tail in ('RETURN x.id, count(DISTINCT m) AS n',
                     'RETURN count(DISTINCT m) AS n',
                     'RETURN x.id, y.id, count(DISTINCT m) AS n, count(*) AS rows',
                     'RETURN x.id, y.id, count(DISTINCT m) AS n, sum(m.id) AS total'):
            with self.subTest(tail=tail):
                self.assertFalse(self.check(MATCH + tail)['automatic_rewrite_success'])

    def test_hidden_group_filter_or_boundary_cannot_split_saved_group(self):
        for query in (MATCH + 'WHERE m.id > 0 RETURN x.id, y.id, count(DISTINCT m) AS n',
                      MATCH + 'RETURN x.id, y.id, m.id, count(DISTINCT m) AS n',
                      MATCH + 'MATCH (m)-[:S]->(outside:P) RETURN x.id,y.id,count(DISTINCT m) AS n'):
            with self.subTest(query=query):
                self.assertFalse(self.check(query)['automatic_rewrite_success'])

    def test_limited_source_does_not_supply_complete_groups(self):
        index = dict(id='complete', fills=['FILL Pair() FROM (' + SOURCE + ' LIMIT 1)'],
                     properties=[], relations=['Pair'])
        result, report = self.run_probe([index], [dict(id='original',
            cypher=MATCH + 'RETURN x.id,y.id,count(DISTINCT m) AS n')], declared_schema=schema())
        self.assertEqual(result.returncode, 0, result.stderr)
        registration = report['candidates'][0]
        if not registration['registered']:
            # Registration may reject pagination before a rewrite is tried.
            # Only this explicit source contract rejection satisfies the test.
            self.assertEqual(registration['failure_stage'], 'register')
            self.assertIn('DISTINCT, SKIP and LIMIT are not supported in incremental FILL source queries.',
                          registration['error'])
            self.assertEqual(registration['index_entries'], [])
        row = report['queries'][0]
        self.assertTrue(row['planned'], row)
        self.assertEqual(row['columns'], row['baseline_columns'])
        self.assertFalse(row['automatic_rewrite_success'], row)

    def test_hidden_identity_input_from_previous_with_is_not_forgotten(self):
        query = 'MATCH (m:P) WHERE m.id > 0 WITH m ' + MATCH + \
            'RETURN x.id,y.id,count(DISTINCT m) AS n'
        self.assertFalse(self.check(query)['automatic_rewrite_success'])

    def test_hidden_internal_identity_predicate_cannot_survive_replacement(self):
        query = MATCH + 'WHERE id(m) <> id(x) RETURN x.id,y.id,count(DISTINCT m) AS n'
        self.assertFalse(self.check(query)['automatic_rewrite_success'])

    def test_source_covered_hidden_identity_predicate_remains_eligible(self):
        source = SOURCE.replace(' RETURN', ' WHERE id(middle) <> id(a) RETURN')
        query = MATCH + 'WHERE id(m) <> id(x) RETURN x.id,y.id,count(DISTINCT m) AS n'
        self.assertTrue(self.check(query, source)['automatic_rewrite_success'])

    def test_residual_exists_is_safe_only_on_retained_endpoints(self):
        for endpoint, expected in (('y', True), ('m', False)):
            with self.subTest(endpoint=endpoint):
                query = MATCH + f'WHERE NOT EXISTS {{ MATCH (x)-[:S]->({endpoint}) }} ' + \
                    'RETURN x.id,y.id,count(DISTINCT m) AS n'
                self.assertEqual(self.check(query)['automatic_rewrite_success'], expected)

    def test_equal_scalar_primary_keys_from_different_labels_cannot_merge_groups(self):
        declared, candidate = partitioned_fixture()
        query = ('MATCH (x:A)-[:R]->(m:M)-[:S]->(y:B:C), (x)-[:Outer]->(y) '
                 'RETURN x.id,y.id,count(DISTINCT m) AS n')
        result, report = self.run_probe([candidate], [dict(id='collision', cypher=query)],
                                        declared_schema=declared)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertTrue(report['candidates'][0]['registered'], report['candidates'])
        row = report['queries'][0]
        self.assertTrue(row['planned'], row)
        self.assertEqual(row['columns'], row['baseline_columns'])
        self.assertFalse(row['automatic_rewrite_success'], row)


if __name__ == '__main__':
    unittest.main()
