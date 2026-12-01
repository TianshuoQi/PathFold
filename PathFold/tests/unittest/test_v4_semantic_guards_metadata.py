"""Reject semantically incomplete substitutions through prepare only.

These checks inspect compiler plans; the counterexamples in comments establish
why the rejected rewrite is unsound without executing any graph or FILL.
"""
import unittest

from tests.unittest import test_production_rewrite_probe as probe_tests
from tests.unittest.test_complete_key_group_metadata import schema


@unittest.skipUnless(probe_tests.PROBE.is_file(), 'build check_index_rewrites first')
class V4SemanticGuardMetadataTests(unittest.TestCase):
    run_probe = probe_tests.ProductionRewriteProbeTests.run_probe

    def check(self, source, query, node=False, declared=None):
        declared = declared or schema()
        if node:
            declared['schema']['vertex_types'][0]['properties'].append(dict(
                property_id=1, property_name='iv_count',
                property_type=dict(primitive_type='DT_SIGNED_INT64')))
        candidate = dict(id='saved', fills=[
            ('FILL P(iv_count)' if node else 'FILL Pair()') + ' FROM (' + source + ')'],
            properties=[dict(table='P', property='iv_count')] if node else [],
            relations=[] if node else ['Pair'])
        result, report = self.run_probe([candidate], [dict(id='original', cypher=query)],
                                        declared_schema=declared)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertTrue(report['candidates'][0]['registered'], report['candidates'])
        checked = report['queries'][0]
        self.assertTrue(checked['planned'], checked)
        self.assertEqual(checked['columns'], checked['baseline_columns'])
        return checked

    def test_directed_source_cannot_drop_reverse_rows_of_same_label_request(self):
        # One edge u->v gives two ordered bindings to the undirected request;
        # the directed source supplies only one. Ordered FILL keys do not fix it.
        source = 'MATCH (a:P)-[:K]->(b:P) RETURN a.id,b.id,count(*)'
        for pattern, expected in (('(x:P)-[:K]->(y:P)', True),
                                  ('(x:P)-[:K]-(y:P)', False)):
            with self.subTest(pattern=pattern):
                row = self.check(source, 'MATCH ' + pattern + ' RETURN count(*) AS n')
                self.assertEqual(row['automatic_rewrite_success'], expected, row)

    def test_undirected_source_cannot_add_reverse_rows_to_directed_request(self):
        source = 'MATCH (a:P)-[:K]-(b:P) RETURN a.id,b.id,count(*)'
        for pattern, expected in (('(x:P)-[:K]-(y:P)', True),
                                  ('(x:P)-[:K]->(y:P)', False),
                                  ('(x:P)<-[:K]-(y:P)', False)):
            with self.subTest(pattern=pattern):
                row = self.check(source, 'MATCH ' + pattern + ' RETURN count(*) AS n')
                self.assertEqual(row['automatic_rewrite_success'], expected, row)

    def test_declared_distinct_endpoint_types_prove_reverse_impossible(self):
        declared = schema()
        declared['schema']['vertex_types'].append(dict(
            type_id=1, type_name='Q', primary_keys=['id'], properties=[dict(
                property_id=0, property_name='id',
                property_type=dict(primitive_type='DT_SIGNED_INT64'))]))
        for edge in declared['schema']['edge_types']:
            edge['vertex_type_pair_relations'][0]['destination_vertex'] = 'Q'
        source = 'MATCH (a:P)-[:K]->(b:Q) RETURN a.id,b.id,count(*)'
        for pattern in ('(x:P)-[:K]-(y:Q)', '(y:Q)-[:K]-(x:P)'):
            with self.subTest(pattern=pattern):
                row = self.check(source, 'MATCH ' + pattern + ' RETURN count(*) AS n',
                                 declared=declared)
                self.assertTrue(row['automatic_rewrite_success'], row)

    def test_prior_hidden_identity_is_an_input_not_a_fresh_summed_dimension(self):
        # a->b1 and a->b2 store 2; a previously selected b1 permits only one row.
        source = 'MATCH (a:P)-[:K]->(b:P) RETURN a.id,count(*)'
        query = ('MATCH (b:P) WHERE b.id=1 WITH b '
                 'MATCH (a:P)-[:K]->(b) RETURN a.id,count(*) AS n')
        self.assertFalse(self.check(source, query, node=True)['automatic_rewrite_success'])

    def test_hidden_internal_id_residual_cannot_reference_a_removed_node(self):
        source = 'MATCH (a:P)-[:K]->(b:P) RETURN a.id,count(*)'
        query = ('MATCH (a:P)-[:K]->(b:P) WHERE id(a)<>id(b) '
                 'RETURN a.id,count(*) AS n')
        self.assertFalse(self.check(source, query, node=True)['automatic_rewrite_success'])

    def test_source_covered_internal_id_filter_keeps_complete_node_count(self):
        source = ('MATCH (a:P)-[:K]->(b:P) WHERE id(a)<>id(b) '
                  'RETURN a.id,count(*)')
        query = ('MATCH (x:P)-[:K]->(y:P) WHERE id(x)<>id(y) '
                 'RETURN x.id,count(*) AS n')
        self.assertTrue(self.check(source, query, node=True)['automatic_rewrite_success'])

    def test_bag_projection_cannot_erase_hidden_scope_or_identity_predicates(self):
        source = 'MATCH (a:P)-[:K]->(h:P)-[:K]->(b:P) RETURN a.id,b.id'
        for query in (
                'MATCH (a:P)-[:K]->(h:P)-[:K]->(b:P) '
                'WHERE id(a)<>id(h) RETURN count(*) AS n',
                'MATCH (h:P) WHERE h.id=1 WITH h '
                'MATCH (a:P)-[:K]->(h)-[:K]->(b:P) RETURN count(*) AS n'):
            with self.subTest(query=query):
                declared = schema()
                declared['schema']['edge_types'][-1]['properties'] = []
                self.assertFalse(self.check(source, query, declared=declared)
                                 ['automatic_rewrite_success'])

    def test_bag_aggregate_arguments_must_refer_to_retained_values(self):
        source = 'MATCH (a:P)-[:K]->(h:P)-[:K]->(b:P) RETURN a.id,b.id'
        for aggregate, expected in (('count(*)', True), ('count(a)', True),
                                     ('count(h)', False), ('sum(h.id)', False)):
            with self.subTest(aggregate=aggregate):
                declared = schema()
                declared['schema']['edge_types'][-1]['properties'] = []
                row = self.check(source, 'MATCH (a:P)-[:K]->(h:P)-[:K]->(b:P) '
                                 f'RETURN {aggregate} AS n', declared=declared)
                self.assertEqual(row['automatic_rewrite_success'], expected, row)


if __name__ == '__main__':
    unittest.main()
