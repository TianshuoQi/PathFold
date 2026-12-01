"""Complete pair counts preserve repeated endpoint guards through OPTIONAL."""
import copy
from pathlib import Path
import unittest

import yaml

from tests.unittest import test_production_rewrite_probe as probe_tests


BI8 = '''MATCH (tag:TAG {name: $tag})
MATCH (person:PERSON)
OPTIONAL MATCH (person)-[interest:HASINTEREST]->(tag)
WITH tag, person, count(DISTINCT interest) AS interestCount
WITH tag, person, 100 * interestCount AS interestScore
OPTIONAL MATCH (tag)<-[:HASTAG]-(message:COMMENT:POST)-[:HASCREATOR]->(person)
  WHERE $startDate < message.creationDate AND message.creationDate < $endDate
WITH tag, person, interestScore, count(DISTINCT message) AS messageCount
WITH tag, person, interestScore + messageCount AS score
WHERE score > 0
OPTIONAL MATCH (person)-[:KNOWS]-(friend:PERSON)
OPTIONAL MATCH (friend)-[friendInterest:HASINTEREST]->(tag)
WITH tag, person, score, friend, count(DISTINCT friendInterest) AS friendInterestCount
WITH tag, person, score, friend, 100 * friendInterestCount AS friendInterestScore
OPTIONAL MATCH (tag)<-[:HASTAG]-(friendMessage:COMMENT:POST)-[:HASCREATOR]->(friend)
  WHERE $startDate < friendMessage.creationDate AND friendMessage.creationDate < $endDate
WITH person, score, friend, friendInterestScore, count(DISTINCT friendMessage) AS friendMessageCount
WITH person, score, friend, friendInterestScore + friendMessageCount AS friendScore
RETURN person.id, score, sum(friendScore) AS friendsScore
ORDER BY score + friendsScore DESC, person.id ASC LIMIT 100'''


def pair_fixture(reverse=False):
    base = Path(__file__).resolve().parents[1] / 'resources/ldbc/configs/graph-bi.yaml'
    declared = yaml.safe_load(base.read_text())
    edges = declared['schema']['edge_types']
    endpoints = ('PERSON', 'TAG') if reverse else ('TAG', 'PERSON')
    edges.append(dict(type_id=max(e['type_id'] for e in edges) + 1, type_name='PairInterest',
        vertex_type_pair_relations=[dict(source_vertex=endpoints[0], destination_vertex=endpoints[1],
                                         relation='MANY_TO_MANY')],
        properties=[dict(property_id=0, property_name='iv_count',
                          property_type=dict(primitive_type='DT_SIGNED_INT64'))]))
    keys = 'p.id, t.id' if reverse else 't.id, p.id'
    candidate = dict(id='pair', fills=[
        'FILL PairInterest() FROM (MATCH (p:PERSON)-[edge:HASINTEREST]->(t:TAG) '
        'RETURN ' + keys + ', count(DISTINCT edge))'], relations=['PairInterest'])
    return candidate, declared


@unittest.skipUnless(probe_tests.PROBE.is_file(), 'build check_index_rewrites first')
class OptionalPairRewriteMetadataTests(unittest.TestCase):
    run_probe = probe_tests.ProductionRewriteProbeTests.run_probe

    def assert_rewritten(self, row):
        self.assertTrue(row['planned'], row)
        self.assertTrue(row['automatic_rewrite_success'], row)
        self.assertEqual(row['columns'], row['baseline_columns'])
        self.assertIn('PairInterest', {read['table'] for read in row['introduced_reads']})

    def test_full_bi8_property_map_and_multiple_with_boundaries(self):
        # The two raw BI candidates differ only in ordered carrier endpoints.
        for reverse in (False, True):
            with self.subTest(reverse=reverse):
                candidate, declared = pair_fixture(reverse)
                result, report = self.run_probe([candidate], [dict(id='bi8', cypher=BI8,
                    parameter_types=dict(tag='STRING', startDate='TIMESTAMP', endDate='TIMESTAMP'))],
                    declared_schema=declared)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assert_rewritten(report['queries'][0])

    def test_endpoint_guard_remains_at_optional_boundary(self):
        candidate, declared = pair_fixture()
        query = ('MATCH (tag:TAG {name:$tag}), (person:PERSON) '
                 'OPTIONAL MATCH (person)-[interest:HASINTEREST]->(tag) '
                 'WHERE person.id > $minimum '
                 'RETURN tag.id, person.id, count(DISTINCT interest) AS interestCount')
        result, report = self.run_probe([candidate], [dict(id='guard', cypher=query,
            parameter_types=dict(tag='STRING', minimum='INT64'))], declared_schema=declared)
        self.assertEqual(result.returncode, 0, result.stderr)
        row = report['queries'][0]
        self.assert_rewritten(row)
        self.assertEqual(row['runtime_parameters'], row['baseline_runtime_parameters'])
        self.assertIn('tag.name', row['logical_plan'])
        self.assertIn('person.id', row['logical_plan'])

    def test_partial_edge_filter_and_missing_grouping_key_remain_rejected(self):
        candidate, declared = pair_fixture()
        prefix = 'MATCH (tag:TAG), (person:PERSON) OPTIONAL MATCH (person)-[interest:HASINTEREST]->(tag) '
        queries = [dict(id='edge', cypher=prefix +
            'WHERE interest.creationDate > $startDate RETURN tag.id, person.id, '
            'count(DISTINCT interest) AS interestCount', parameter_types=dict(startDate='TIMESTAMP')),
            dict(id='missing-key', cypher=prefix + 'RETURN person.id, count(DISTINCT interest) AS interestCount'),
            dict(id='bag-count', cypher=prefix +
                 'RETURN tag.id, person.id, count(DISTINCT interest) AS interestCount, count(*) AS rows')]
        result, report = self.run_probe([candidate], queries, declared_schema=declared)
        self.assertEqual(result.returncode, 0, result.stderr)
        for row in report['queries']:
            self.assertTrue(row['planned'], row)
            self.assertFalse(row['automatic_rewrite_success'], row)

    def test_prebound_edge_and_hidden_internal_id_filter_remain_rejected(self):
        candidate, declared = pair_fixture()
        queries = [dict(id='prebound-edge', cypher=
            'MATCH (person:PERSON)-[knownInterest:HASINTEREST]->(tag:TAG) '
            'WHERE knownInterest.creationDate > $startDate WITH person,tag,knownInterest '
            'OPTIONAL MATCH (person)-[interest:HASINTEREST]->(tag) '
            'RETURN tag.id,person.id,count(DISTINCT knownInterest) AS n',
            parameter_types=dict(startDate='TIMESTAMP')),
            dict(id='edge-id', cypher=
            'MATCH (person:PERSON),(tag:TAG) '
            'OPTIONAL MATCH (person)-[interest:HASINTEREST]->(tag) '
            'WHERE id(interest) > 0 '
            'RETURN tag.id,person.id,count(DISTINCT interest) AS n')]
        result, report = self.run_probe([candidate], queries, declared_schema=declared)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertTrue(report['candidates'][0]['registered'], report['candidates'])
        for row in report['queries']:
            self.assertTrue(row['planned'], row)
            self.assertEqual(row['columns'], row['baseline_columns'])
            self.assertFalse(row['automatic_rewrite_success'], row)


if __name__ == '__main__':
    unittest.main()
