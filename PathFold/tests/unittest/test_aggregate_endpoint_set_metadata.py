"""Aggregate relations may supply endpoint presence without reading values."""
import unittest

from tests.unittest import test_production_rewrite_probe as probe_tests


def fixture(value='count(DISTINCT m)', family=False):
    value_type = 'DT_DOUBLE' if value.startswith('avg(') else 'DT_SIGNED_INT64'
    vertices = [dict(type_id=i, type_name=label, primary_keys=['id'], properties=[
        dict(property_id=0, property_name='id', property_type={'primitive_type': 'DT_SIGNED_INT64'}),
        dict(property_id=1, property_name='value', property_type={'primitive_type': 'DT_DOUBLE'})])
        for i, label in enumerate(('Root', 'Message', 'Reply', 'Tag', 'Class'))]
    definitions = [('HAS', [('Root', 'Message'), ('Root', 'Reply')]),
        ('TAGGED', [('Message', 'Tag'), ('Reply', 'Tag')]), ('TYPE', [('Tag', 'Class')]),
        ('PairMessage', [('Message', 'Class')]), ('PairReply', [('Reply', 'Class')])]
    edges = [dict(type_id=i, type_name=label, properties=([] if not label.startswith('Pair') else [
        dict(property_id=0, property_name='iv_aggregate', property_type={'primitive_type': value_type})]),
        vertex_type_pair_relations=[dict(source_vertex=src, destination_vertex=dst,
            relation='MANY_TO_MANY') for src, dst in endpoints])
        for i, (label, endpoints) in enumerate(definitions)]
    source = ('MATCH (m:Message)-[:TAGGED]->(tag:Tag)-[:TYPE]->(cls:Class) '
              'RETURN m.id, cls.id, ' + value)
    fills = ['FILL PairMessage() FROM (' + source + ')']
    relations = ['PairMessage']
    if family:
        fills = []
        relations = ['PairMessage', 'PairReply']
        for label in ('Message', 'Reply'):
            fills.append('FILL Pair' + label + '() FROM ('
                'MATCH (m:Message:Reply)-[:TAGGED]->(tag:Tag)-[:TYPE]->(cls:Class) '
                'WITH m AS first, cls AS second, ' + value + ' AS aggregate_value '
                "WHERE label(first) = '" + label + "' AND label(second) = 'Class' "
                'RETURN first.id, second.id, aggregate_value)')
    candidate = dict(id='aggregate-presence', fills=fills, properties=[], relations=relations)
    labels = 'Message:Reply' if family else 'Message'
    query = ('MATCH (root:Root)-[:HAS]->(m:' + labels + ')-[tagged:TAGGED]->'
             '(tag:Tag)-[typed:TYPE]->(cls:Class) WHERE cls.id = 1 ')
    return candidate, dict(schema=dict(vertex_types=vertices, edge_types=edges)), query


@unittest.skipUnless(probe_tests.PROBE.is_file(), 'build check_index_rewrites first')
class AggregateEndpointSetMetadataTests(unittest.TestCase):
    run_probe = probe_tests.ProductionRewriteProbeTests.run_probe

    def check(self, candidate, schema, query):
        result, report = self.run_probe([candidate], [dict(id='original', cypher=query)],
                                       declared_schema=schema)
        self.assertEqual(result.returncode, 0, result.stderr)
        row = report['queries'][0]
        self.assertTrue(row['planned'], row)
        self.assertEqual(row['columns'], row['baseline_columns'])
        return row, report

    def assert_presence_read(self, row, expected=('PairMessage',)):
        self.assertTrue(row['automatic_rewrite_success'], row)
        relations = {read['table'] for read in row['semantic_reads'] if read['kind'] == 'relationship'}
        self.assertTrue(set(expected) <= relations, relations)
        self.assertIn('HAS_Root_Message', relations)
        if 'PairReply' in expected:
            self.assertIn('HAS_Root_Reply', relations)
        self.assertFalse(any(name == 'TAGGED' or name.startswith('TAGGED_') for name in relations))
        self.assertFalse(any(name == 'TYPE' or name.startswith('TYPE_') for name in relations))
        self.assertNotIn('iv_aggregate', {read.get('property') for read in row['semantic_reads']})

    def test_retained_distinct_count_uses_presence_without_aggregate_column(self):
        candidate, schema, query = fixture()
        row, report = self.check(candidate, schema, query + 'RETURN root.id, count(DISTINCT m) AS n')
        self.assert_presence_read(row)
        self.assertTrue(report['candidates'][0]['registered'], report)

    def test_avg_source_is_only_a_set_and_does_not_become_sum_of_averages(self):
        candidate, schema, query = fixture('avg(tag.value)')
        row, _ = self.check(candidate, schema, query + 'RETURN root.id, count(DISTINCT m) AS n')
        self.assert_presence_read(row)

    def test_distinct_projection_uses_endpoint_presence(self):
        candidate, schema, query = fixture()
        row, _ = self.check(candidate, schema, query + 'RETURN DISTINCT root.id, m.id')
        self.assert_presence_read(row)

    def test_typed_label_family_proves_all_sources_and_keeps_all_partitions(self):
        candidate, schema, query = fixture(family=True)
        row, _ = self.check(candidate, schema, query + 'RETURN root.id, count(DISTINCT m) AS n')
        self.assert_presence_read(row, ('PairMessage', 'PairReply'))

    def test_missing_partition_cannot_narrow_a_union_node(self):
        candidate, schema, query = fixture(family=True)
        candidate['fills'] = candidate['fills'][:1]
        candidate['relations'] = candidate['relations'][:1]
        row, _ = self.check(candidate, schema, query + 'RETURN root.id, count(DISTINCT m) AS n')
        self.assertFalse(row['automatic_rewrite_success'], row)

    def test_bag_counts_hidden_identity_and_hidden_filter_are_not_endpoint_sets(self):
        candidate, schema, query = fixture()
        for tail in ('RETURN root.id, count(m) AS n',
                     'RETURN DISTINCT root.id, count(m) AS n',
                     'RETURN root.id, count(DISTINCT m) AS n, count(*) AS rows',
                     'RETURN root.id, count(DISTINCT tag) AS n',
                     'RETURN root.id, count(DISTINCT tagged) AS n',
                     'RETURN DISTINCT root.id, tag.id'):
            with self.subTest(tail=tail):
                row, _ = self.check(candidate, schema, query + tail)
                self.assertFalse(row['automatic_rewrite_success'], row)
        row, _ = self.check(candidate, schema,
            query + 'AND tag.value > 0 RETURN root.id, count(DISTINCT m) AS n')
        self.assertFalse(row['automatic_rewrite_success'], row)

    def test_source_having_limit_and_extra_grouping_do_not_prove_complete_pairs(self):
        candidate, schema, query = fixture()
        sources = [
            'MATCH (m:Message)-[:TAGGED]->(tag:Tag)-[:TYPE]->(cls:Class) '
                'RETURN m.id, cls.id, count(DISTINCT m) LIMIT 1',
            'MATCH (m:Message)-[:TAGGED]->(tag:Tag)-[:TYPE]->(cls:Class) '
                'WITH m, cls, count(DISTINCT m) AS n WHERE n > 2 RETURN m.id, cls.id, n',
            'MATCH (m:Message)-[:TAGGED]->(tag:Tag)-[:TYPE]->(cls:Class) '
                'WITH m, cls, tag, count(DISTINCT m) AS n RETURN m.id, cls.id, n']
        for source in sources:
            with self.subTest(source=source):
                candidate['fills'] = ['FILL PairMessage() FROM (' + source + ')']
                row, _ = self.check(candidate, schema, query + 'RETURN root.id, count(DISTINCT m) AS n')
                self.assertFalse(row['automatic_rewrite_success'], row)


if __name__ == '__main__':
    unittest.main()
