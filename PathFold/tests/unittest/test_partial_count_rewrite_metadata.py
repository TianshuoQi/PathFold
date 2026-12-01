"""Single-label counts retain online OPTIONAL counting for all other labels."""
import json
from pathlib import Path
import unittest

from tests.unittest import test_production_rewrite_probe as probe_tests


def fixture():
    vertices = []
    for index, label in enumerate(('Root', 'Article', 'Reply', 'Person')):
        props = [dict(property_id=0, property_name='id',
                      property_type={'primitive_type': 'DT_SIGNED_INT64'}),
                 dict(property_id=1, property_name='value',
                      property_type={'primitive_type': 'DT_SIGNED_INT64'})]
        if label == 'Article':
            props.append(dict(property_id=2, property_name='iv_count',
                              property_type={'primitive_type': 'DT_SIGNED_INT64'}))
        vertices.append(dict(type_id=index, type_name=label, primary_keys=['id'], properties=props))
    edges = [dict(type_id=i, type_name=label, properties=[],
        vertex_type_pair_relations=[dict(source_vertex=source, destination_vertex=target,
            relation='MANY_TO_MANY') for source, target in pairs])
        for i, (label, pairs) in enumerate([
            ('VISITS', [('Root', 'Article'), ('Root', 'Reply')]),
            ('LIKES', [('Person', 'Article'), ('Person', 'Reply')]),
            ('OTHER', [('Person', 'Article'), ('Person', 'Reply')])])]
    source = 'MATCH (p:Person)-[:LIKES]->(m:Article) RETURN m.id, count(*)'
    candidate = dict(id='partial', fills=['FILL Article(iv_count) FROM (' + source + ')'],
                     properties=[dict(table='Article', property='iv_count')])
    prefix = ('MATCH (root:Root)-[:VISITS]->(m:Article:Reply) '
              'OPTIONAL MATCH (m)<-[edge:LIKES]-(p:Person) ')
    return candidate, dict(schema=dict(vertex_types=vertices, edge_types=edges)), prefix, source


class PartialCountAlgebraTests(unittest.TestCase):
    def test_null_rows_other_labels_and_repeated_outer_rows_keep_the_same_counts(self):
        labels = {'a': 'Article', 'empty': 'Article', 'r': 'Reply', 'other': 'Unknown'}
        edges = {'a': ['e1', 'e2', 'e3'], 'r': ['e4', 'e5'], 'other': ['e6']}
        stored = {'a': 3}
        outer = ['a', 'a', 'empty', 'r', 'r', 'other']
        original, rewritten = {}, {}
        for key in outer:
            original[key] = original.get(key, 0) + len(edges.get(key, []))
            rows = [None] if labels[key] == 'Article' else edges.get(key, []) or [None]
            value = sum(stored.get(key, 0) if labels[key] == 'Article'
                        else int(edge is not None) for edge in rows)
            rewritten[key] = rewritten.get(key, 0) + value
        self.assertEqual(rewritten, original)
        self.assertEqual(rewritten, {'a': 6, 'empty': 0, 'r': 4, 'other': 1})


@unittest.skipUnless(probe_tests.PROBE.is_file(), 'build check_index_rewrites first')
class PartialCountRewriteMetadataTests(unittest.TestCase):
    run_probe = probe_tests.ProductionRewriteProbeTests.run_probe

    def check(self, query, source=None, parameter_types=None):
        candidate, schema, _, default = fixture()
        candidate['fills'] = ['FILL Article(iv_count) FROM (' + (source or default) + ')']
        request = dict(id='original', cypher=query)
        if parameter_types is not None:
            request['parameter_types'] = parameter_types
        result, report = self.run_probe([candidate], [request], declared_schema=schema)
        self.assertEqual(result.returncode, 0, result.stderr)
        row = report['queries'][0]
        self.assertTrue(row['planned'], row)
        self.assertEqual(row['columns'], row['baseline_columns'])
        return row

    def test_fresh_node_and_edge_counts_keep_other_labels_online(self):
        _, _, prefix, _ = fixture()
        for operand in ('p', 'edge'):
            with self.subTest(operand=operand):
                row = self.check(prefix + 'WITH root, m, count(' + operand + ') AS n '
                    'RETURN root.id AS root, m.id AS id, n ORDER BY n DESC')
                self.assertTrue(row['automatic_rewrite_success'], row)
                self.assertIn('iv_count', {read.get('property') for read in row['introduced_reads']})
                self.assertIn('LIKES_Person_Reply', {read['table'] for read in row['reads']
                                                   if read['kind'] == 'relationship'})
                self.assertIn('Join Type: LEFT', row['logical_plan'])
                self.assertIn('NOT(EQUALS(LABEL(', row['logical_plan'])

    def test_parameter_in_outer_match_and_downstream_aggregate_keep_their_contracts(self):
        _, _, prefix, _ = fixture()
        query = prefix.replace('OPTIONAL MATCH', 'WHERE root.id > $minimum OPTIONAL MATCH')
        query += ('WITH root, m, count(p) AS n '
                  'WITH root, sum(n) AS total RETURN root.id AS id, total')
        row = self.check(query, parameter_types={'minimum': 'INT64'})
        self.assertTrue(row['automatic_rewrite_success'], row)
        self.assertEqual(row['runtime_parameters'], row['baseline_runtime_parameters'])
        self.assertEqual(row['runtime_parameters'][0]['type'], 'INT64')

    def test_previous_with_count_is_an_incoming_scalar_for_the_next_optional(self):
        for expression in ('count(previous)', 'count(previous) + 1'):
            with self.subTest(expression=expression):
                query = ('MATCH (root:Root)-[:VISITS]->(m:Article:Reply) '
                    'OPTIONAL MATCH (m)<-[:OTHER]-(previous:Person) '
                    'WITH root, m, ' + expression + ' AS previousCount '
                    'OPTIONAL MATCH (m)<-[edge:LIKES]-(p:Person) '
                    'WITH root, m, previousCount, count(p) AS n '
                    'WITH root, sum(previousCount) AS before, sum(n) AS after '
                    'RETURN root.id AS id, before, after ORDER BY after DESC')
                row = self.check(query)
                self.assertTrue(row['automatic_rewrite_success'], row)
                self.assertIn('iv_count', {read.get('property') for read in row['introduced_reads']})
                self.assertIn('OTHER_Person_Article', {read['table'] for read in row['reads']
                                                      if read['kind'] == 'relationship'})

    def test_new_aggregate_is_not_a_previous_with_scalar_by_name_or_structure(self):
        prefix = ('MATCH (root:Root)-[:VISITS]->(m:Article:Reply) '
                  'OPTIONAL MATCH (m)<-[:OTHER]-(previous:Person) '
                  'WITH root, m, previous, count(previous) AS n '
                  'OPTIONAL MATCH (m)<-[edge:LIKES]-(p:Person) ')
        queries = [
            prefix + 'WITH root,m,n,count(previous) AS again,count(p) AS now '
                     'RETURN root.id,m.id,n,again,now',
            prefix + 'WITH root,m,count(p.value) AS n RETURN root.id,m.id,n',
            prefix + 'WITH root,m,n,count(DISTINCT p) AS now RETURN root.id,m.id,n,now',
            prefix + 'WITH root,m,n,p,count(p) AS now RETURN root.id,m.id,n,p.id,now']
        for query in queries:
            with self.subTest(query=query):
                self.assertFalse(self.check(query)['automatic_rewrite_success'])

    def test_distinct_anchor_nullable_property_and_star_counts_do_not_use_partial_count(self):
        _, _, prefix, _ = fixture()
        for operand in ('DISTINCT p', 'DISTINCT edge', 'm', 'p.value', '*'):
            with self.subTest(operand=operand):
                row = self.check(prefix + 'WITH root, m, count(' + operand + ') AS n '
                                 'RETURN root.id, m.id, n')
                self.assertFalse(row['automatic_rewrite_success'], row)

    def test_missing_typed_group_hidden_outputs_and_optional_filters_are_rejected(self):
        _, _, prefix, _ = fixture()
        for query in (prefix + 'RETURN count(p) AS n',
                      prefix + 'RETURN m.id, count(p) AS n',
                      prefix + 'WITH m, p, count(p) AS n RETURN m.id, p.id, n',
                      prefix + 'WHERE p.value > 0 WITH m, count(p) AS n RETURN m.id, n'):
            with self.subTest(query=query):
                self.assertFalse(self.check(query)['automatic_rewrite_success'])

    def test_previously_bound_neighbor_and_incomplete_relationship_domain_are_rejected(self):
        _, _, prefix, _ = fixture()
        queries = [
            ('MATCH (p:Person), (m:Article:Reply) WITH p, m '
             'OPTIONAL MATCH (p)-[edge:LIKES]->(m) '
             'WITH m, count(p) AS n RETURN m.id, n'),
            prefix.replace('[edge:LIKES]', '[edge:LIKES|OTHER]') +
                'WITH root, m, count(p) AS n RETURN root.id,m.id,n']
        for query in queries:
            with self.subTest(query=query):
                self.assertFalse(self.check(query)['automatic_rewrite_success'])

    def test_filtered_or_limited_source_cannot_count_the_unfiltered_branch(self):
        _, _, prefix, source = fixture()
        query = prefix + 'WITH root,m,count(p) AS n RETURN root.id,m.id,n'
        for changed in (source.replace('RETURN', 'WHERE p.value > 0 RETURN'),
                        source + ' LIMIT 1', source.replace('count(*)', 'count(DISTINCT p)')):
            with self.subTest(source=changed):
                self.assertFalse(self.check(query, source=changed)['automatic_rewrite_success'])


if __name__ == '__main__':
    unittest.main()
