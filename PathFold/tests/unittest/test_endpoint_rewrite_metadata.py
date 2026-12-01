"""Functional endpoint recovery through production prepare, without graph execution."""
import unittest

from tests.unittest import test_production_rewrite_probe as probe_tests


Q1 = ('MATCH (:Country)<-[:City_isPartOf_Country]-(:City)'
      '<-[:Person_isLocatedIn_City]-(:Person)<-[:Forum_hasMember_Person]-(:Forum)'
      '-[:Forum_containerOf_Post]->(:Post)<-[:Comment_replyOf_Post]-(:Comment)'
      '-[:Comment_hasTag_Tag]->(:Tag)-[:Tag_hasType_TagClass]->(:TagClass) '
      'RETURN count(*) AS count')
Q2 = ('MATCH (person1:Person)-[:Person_knows_Person]-(person2:Person), '
      '(person1)<-[:Comment_hasCreator_Person]-(comment:Comment)'
      '-[:Comment_replyOf_Post]->(post:Post)-[:Post_hasCreator_Person]->(person2) '
      'RETURN count(*) AS count')
Q3 = ('MATCH (person2:Person)-[:Person_isLocatedIn_City]->(city2:City)'
      '-[:City_isPartOf_Country]->(country), '
      '(country:Country)<-[:City_isPartOf_Country]-(city1:City)'
      '<-[:Person_isLocatedIn_City]-(person1:Person)-[:Person_knows_Person]-(person2)'
      '-[:Person_knows_Person]-(person3:Person)-[:Person_isLocatedIn_City]->(city3:City)'
      '-[:City_isPartOf_Country]->(country), '
      '(person3)-[:Person_knows_Person]-(person1) RETURN count(*) AS count')


def endpoint_schema(carrier, count=1):
    labels = ('Country', 'City', 'Person', 'Forum', 'Post', 'Comment', 'Tag', 'TagClass')
    vertices = []
    for i, label in enumerate(labels):
        columns = [(label + 'Id', 'DT_SIGNED_INT64'), ('code', 'DT_SIGNED_INT64')]
        if label == carrier:
            columns.extend((f'iv_key{j}', 'DT_SIGNED_INT64') for j in range(count))
            columns.append(('iv_present', 'DT_BOOL'))
        vertices.append(dict(type_id=i, type_name=label, primary_keys=[label + 'Id'],
            properties=[dict(property_id=j, property_name=name,
                             property_type=dict(primitive_type=kind))
                        for j, (name, kind) in enumerate(columns)]))
    definitions = [
        ('City_isPartOf_Country', 'City', 'Country', 'MANY_TO_ONE'),
        ('Person_isLocatedIn_City', 'Person', 'City', 'MANY_TO_ONE'),
        ('Forum_hasMember_Person', 'Forum', 'Person', 'MANY_TO_MANY'),
        ('Forum_containerOf_Post', 'Forum', 'Post', 'ONE_TO_MANY'),
        ('Comment_replyOf_Post', 'Comment', 'Post', 'MANY_TO_ONE'),
        ('Comment_hasTag_Tag', 'Comment', 'Tag', 'MANY_TO_MANY'),
        ('Tag_hasType_TagClass', 'Tag', 'TagClass', 'MANY_TO_ONE'),
        ('Person_knows_Person', 'Person', 'Person', 'MANY_TO_MANY'),
        ('Comment_hasCreator_Person', 'Comment', 'Person', 'MANY_TO_ONE'),
        ('Post_hasCreator_Person', 'Post', 'Person', 'MANY_TO_ONE'),
        ('EXTRA_LOCATION', 'Person', 'City', 'MANY_TO_MANY'),
    ]
    edges = [dict(type_id=i, type_name=name, properties=[], vertex_type_pair_relations=[
        dict(source_vertex=source, destination_vertex=destination, relation=multiplicity)])
        for i, (name, source, destination, multiplicity) in enumerate(definitions)]
    return dict(schema=dict(vertex_types=vertices, edge_types=edges))


def endpoint_candidate(carrier, match, key, values, *, distinct=True):
    properties = [f'iv_key{i}' for i in range(len(values))] + ['iv_present']
    source = ('MATCH ' + match + ' RETURN ' + ('DISTINCT ' if distinct else '')
              + ', '.join([key, *values, 'true']))
    return dict(id='endpoint', fills=[f'FILL {carrier}({", ".join(properties)}) FROM ({source})'],
                properties=[dict(table=carrier, property=name) for name in properties])


@unittest.skipUnless(probe_tests.PROBE.is_file(), 'build check_index_rewrites first')
class EndpointRewriteMetadataTests(unittest.TestCase):
    run_probe = probe_tests.ProductionRewriteProbeTests.run_probe

    def assert_witness(self, checked, stored='iv_key0'):
        self.assertTrue(checked['planned'], checked)
        self.assertTrue(checked['automatic_rewrite_success'], checked)
        self.assertEqual(checked['columns'], checked['baseline_columns'])
        self.assertEqual(checked['requires'], ['endpoint'])
        self.assertIn(stored, {read.get('property') for read in checked['introduced_reads']})
        self.assertIn('iv_present', {read.get('property') for read in checked['semantic_reads']})

    def test_real_lsqb_endpoint_candidates_keep_connected_components_plannable(self):
        cases = [
            (299, 'Person', '(n1:Person)-[:Person_isLocatedIn_City]->(n0:City)',
             'n1.PersonId', ['n0.CityId'], [Q1, Q3]),
            (305, 'Post', '(n1:Forum)-[:Forum_containerOf_Post]->(n0:Post)',
             'n0.PostId', ['n1.ForumId'], [Q1]),
            (307, 'Comment', '(n1:Comment)-[:Comment_replyOf_Post]->(n0:Post), '
             '(n1)-[:Comment_hasCreator_Person]->(n2:Person)',
             'n1.CommentId', ['n0.PostId', 'n2.PersonId'], [Q2]),
            (308, 'Comment', '(n1:Comment)-[:Comment_replyOf_Post]->(n0:Post)',
             'n1.CommentId', ['n0.PostId'], [Q1, Q2]),
            (309, 'Comment', '(n0:Forum)-[:Forum_containerOf_Post]->(n1:Post), '
             '(n2:Comment)-[:Comment_replyOf_Post]->(n1)',
             'n2.CommentId', ['n1.PostId', 'n0.ForumId'], [Q1]),
            (310, 'Comment', '(n0:Forum)-[:Forum_containerOf_Post]->(n1:Post), '
             '(n2:Comment)-[:Comment_replyOf_Post]->(n1)',
             'n2.CommentId', ['n0.ForumId'], [Q1]),
        ]
        for position, carrier, match, key, values, originals in cases:
            with self.subTest(candidate=position):
                result, report = self.run_probe(
                    [endpoint_candidate(carrier, match, key, values)],
                    [dict(id=str(i), cypher=cypher) for i, cypher in enumerate(originals)],
                    declared_schema=endpoint_schema(carrier, len(values)))
                self.assertEqual(result.returncode, 0, result.stderr)
                for checked in report['queries']:
                    # The two-hop candidate can remove the internal Post;
                    # q1 only needs the stored Forum identity at the boundary.
                    self.assert_witness(checked, 'iv_key1' if position == 309 else 'iv_key0')

    def test_presence_only_and_unused_endpoint_columns_still_filter_leaf_existence(self):
        for distinct, values in [(False, []), (True, ['n1.TagClassId'])]:
            with self.subTest(endpoint_columns=bool(values)):
                index = endpoint_candidate('Tag',
                    '(n0:Tag)-[:Tag_hasType_TagClass]->(n1:TagClass)',
                    'n0.TagId', values, distinct=distinct)
                result, report = self.run_probe([index], [dict(id='q1', cypher=Q1)],
                    declared_schema=endpoint_schema('Tag', len(values)))
                self.assertEqual(result.returncode, 0, result.stderr)
                checked = report['queries'][0]
                self.assert_witness(checked, 'iv_present')
                self.assertNotIn('Tag_hasType_TagClass', checked['logical_plan'])

    def test_unmatched_edge_between_matched_endpoints_is_preserved(self):
        index = endpoint_candidate('Person',
            '(p:Person)-[:Person_isLocatedIn_City]->(c:City)',
            'p.PersonId', ['c.CityId'])
        original = ('MATCH (p:Person)-[:Person_isLocatedIn_City]->(c:City), '
                    '(p)-[:EXTRA_LOCATION]->(c) RETURN count(*) AS count')
        result, report = self.run_probe([index], [dict(id='extra', cypher=original)],
                                        declared_schema=endpoint_schema('Person'))
        self.assertEqual(result.returncode, 0, result.stderr)
        checked = report['queries'][0]
        self.assert_witness(checked)
        relations = {read['table'] for read in checked['semantic_reads']
                     if read['kind'] == 'relationship'}
        self.assertIn('EXTRA_LOCATION', relations)
        self.assertNotIn('Person_isLocatedIn_City', relations)

    def test_non_primary_property_cannot_restore_a_boundary_vertex(self):
        index = endpoint_candidate('Person',
            '(p:Person)-[:Person_isLocatedIn_City]->(c:City)',
            'p.PersonId', ['c.code'])
        result, report = self.run_probe([index], [dict(id='q1', cypher=Q1)],
                                        declared_schema=endpoint_schema('Person'))
        self.assertEqual(result.returncode, 0, result.stderr)
        checked = report['queries'][0]
        self.assertTrue(checked['planned'], checked)
        self.assertFalse(checked['automatic_rewrite_success'], checked)
        self.assertIn('Person_isLocatedIn_City', checked['logical_plan'])

    def test_uncovered_endpoint_edge_requires_an_identity_column(self):
        index = endpoint_candidate('Person',
            '(p:Person)-[:Person_isLocatedIn_City]->(c:City)',
            'p.PersonId', [])
        original = ('MATCH (p:Person)-[:Person_isLocatedIn_City]->(c:City), '
                    '(p)-[:EXTRA_LOCATION]->(c) RETURN count(*) AS count')
        result, report = self.run_probe([index], [dict(id='extra', cypher=original)],
                                        declared_schema=endpoint_schema('Person', 0))
        self.assertEqual(result.returncode, 0, result.stderr)
        checked = report['queries'][0]
        self.assertTrue(checked['planned'], checked)
        self.assertFalse(checked['automatic_rewrite_success'], checked)
        self.assertIn('Person_isLocatedIn_City', checked['logical_plan'])
        self.assertIn('EXTRA_LOCATION', checked['logical_plan'])


if __name__ == '__main__':
    unittest.main()
