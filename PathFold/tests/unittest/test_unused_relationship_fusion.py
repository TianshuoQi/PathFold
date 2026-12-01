"""Unused edge names must not force edge payloads; real edge uses remain intact."""
from collections import Counter
import json
import os
from pathlib import Path
import subprocess
import tempfile
import unittest

import yaml

from myscripts.index_runtime_batches import runner_environment


ROOT = Path(__file__).resolve().parents[2]
ESTIMATOR = Path(os.environ.get('INDEX_QUERY_ESTIMATOR', ROOT / 'build/examples/cpp/estimate_index_queries'))
RUNNER = Path(os.environ.get('NEUG_INDEX_FIXTURE_RUNNER', ROOT / 'build/tests/unittest/index_rewrite_fixture_runner'))
PROBE = Path(os.environ.get('NEUG_INDEX_REWRITE_CHECKER', ROOT / 'build/examples/cpp/check_index_rewrites'))


def operators(node):
    yield node
    for child in node.get('children', []):
        yield from operators(child)


@unittest.skipUnless(ESTIMATOR.is_file() and RUNNER.is_file(), 'build estimator and fixture runner')
class UnusedRelationshipFusion(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.path = Path(self.tmp.name)
        self.edges = [(1, 2, 2), (1, 2, 5), (2, 3, 7), (1, 3, 11), (3, 3, 13)]
        self.schema = {'name': 'unused_edge_fusion', 'schema': {
            'vertex_types': [{'type_id': 0, 'type_name': 'P', 'primary_keys': ['id'],
                'properties': [{'property_id': 0, 'property_name': 'id',
                    'property_type': {'primitive_type': 'DT_SIGNED_INT64'}}]}],
            'edge_types': [{'type_id': 0, 'type_name': 'R',
                'vertex_type_pair_relations': [{'source_vertex': 'P', 'destination_vertex': 'P',
                    'relation': 'MANY_TO_MANY'}],
                'properties': [{'property_id': 0, 'property_name': 'w',
                    'property_type': {'primitive_type': 'DT_SIGNED_INT64'}}]}]}}
        self.stats = {'vertex_type_statistics': [{'type_id': 0, 'type_name': 'P', 'count': 4}],
            'edge_type_statistics': [{'type_id': 0, 'type_name': 'R',
                'vertex_type_pair_statistics': [{'source_vertex': 'P', 'destination_vertex': 'P', 'count': 5}]}]}

    def estimate(self, queries):
        (self.path / 'schema.yaml').write_text(yaml.safe_dump(self.schema))
        (self.path / 'stats.json').write_text(json.dumps(self.stats))
        request = {'schema': str(self.path / 'schema.yaml'), 'stats_path': str(self.path / 'stats.json'),
            'queries': [dict(id=key, cypher=query, execution_plan=True) for key, query in queries.items()]}
        (self.path / 'input.json').write_text(json.dumps(request))
        process = subprocess.run([str(ESTIMATOR), str(self.path / 'input.json'), str(self.path / 'output.json')],
            env=runner_environment(implicit_rewrite=False), capture_output=True, text=True, timeout=60)
        self.assertEqual(process.returncode, 0, process.stdout + process.stderr)
        output = json.loads((self.path / 'output.json').read_text())['queries']
        self.assertTrue(all(row['ok'] for row in output), output)
        return {row['id']: row for row in output}

    def execute(self, queries, empty=False, materialize=False):
        commands = ['CREATE NODE TABLE P(id INT64 PRIMARY KEY)',
            'CREATE REL TABLE R(FROM P TO P,w INT64)',
            'CREATE(:P {id:1}),(:P {id:2}),(:P {id:3}),(:P {id:4})']
        if not empty:
            commands += [f'MATCH(a:P {{id:{a}}}),(b:P {{id:{b}}}) CREATE(a)-[:R {{w:{w}}}]->(b)'
                         for a, b, w in self.edges]
        if materialize:
            commands += ['CREATE REL TABLE Shortcut(FROM P TO P)',
                'FILL Shortcut() FROM (MATCH(a:P)-[:R]->(b:P)-[:R]->(c:P) RETURN a,c)']
        request = {'commands': commands,
            'queries': [dict(id=key, cypher=query) for key, query in queries.items()]}
        (self.path / 'execution-input.json').write_text(json.dumps(request))
        process = subprocess.run([str(RUNNER), str(self.path / 'execution-input.json'),
            str(self.path / 'execution-output.json')], env=runner_environment(implicit_rewrite=materialize),
            capture_output=True, text=True, timeout=120)
        self.assertEqual(process.returncode, 0, process.stdout + process.stderr)
        output = json.loads((self.path / 'execution-output.json').read_text())['queries']
        self.assertTrue(all(row['ok'] for row in output), output)
        return {row['id']: row for row in output}

    def test_unused_names_have_same_execution_work_as_anonymous_relationships(self):
        queries = {
            'anonymous': 'MATCH(a:P)-[:R]->(b:P) RETURN count(*) AS n',
            'named': 'MATCH(a:P)-[unused:R]->(b:P) RETURN count(*) AS n',
            'chain-anonymous': 'MATCH(a:P)-[:R]->(b:P)-[:R]->(c:P) RETURN count(*) AS n',
            'chain-named': 'MATCH(a:P)-[first:R]->(b:P)-[second:R]->(c:P) RETURN count(*) AS n',
        }
        plans = self.estimate(queries)
        self.assertEqual(plans['anonymous']['execution_cost']['work'], plans['named']['execution_cost']['work'])
        self.assertEqual(plans['chain-anonymous']['execution_cost']['work'], plans['chain-named']['execution_cost']['work'])
        self.assertFalse(any(op['type'] == 'GET_V' for op in operators(plans['named']['operators'])))
        chain = sum(1 for a, b, _ in self.edges for c, d, _ in self.edges if b == c)
        for empty in (False, True):
            actual = self.execute(queries, empty=empty)
            for name, row in actual.items():
                self.assertEqual(row['rows'], [[0 if empty else chain if name.startswith('chain') else 5]], name)

    def test_local_node_filter_does_not_keep_unreferenced_named_edges(self):
        queries = {
            'anonymous': 'MATCH(a:P)-[:R]->(b:P) WHERE a.id <> 1 RETURN count(*) AS n',
            'named': 'MATCH(a:P)-[unused:R]->(b:P) WHERE a.id <> 1 RETURN count(*) AS n',
            'property': 'MATCH(a:P)-[r:R]->(b:P) WHERE a.id <> 1 RETURN sum(r.w) AS n',
            'identity': 'MATCH(a:P)-[r:R]->(b:P) WHERE a.id <> 1 RETURN count(DISTINCT r) AS n',
            'edge-filter': 'MATCH(a:P)-[r:R]->(b:P) WHERE a.id <> 1 AND r.w > 5 RETURN count(*) AS n',
            'destination-anonymous': 'MATCH(a:P)-[:R]->(b:P) WHERE b.id <> 2 RETURN count(*) AS n',
            'destination-named': 'MATCH(a:P)-[unused:R]->(b:P) WHERE b.id <> 2 RETURN count(*) AS n',
        }
        plans = self.estimate(queries)
        self.assertEqual(plans['anonymous']['execution_cost']['work'],
                         plans['named']['execution_cost']['work'])
        self.assertFalse(any(op['type'] == 'GET_V'
                             for op in operators(plans['named']['operators'])))
        self.assertEqual(plans['destination-anonymous']['execution_cost']['work'],
                         plans['destination-named']['execution_cost']['work'])
        self.assertFalse(any(op['type'] == 'GET_V' for op in
                             operators(plans['destination-named']['operators'])))
        for name in ('property', 'identity', 'edge-filter'):
            self.assertTrue(any(op['type'] == 'GET_V'
                                for op in operators(plans[name]['operators'])), name)
        for empty in (False, True):
            actual = self.execute(queries, empty=empty)
            for name, expected in {'anonymous': 2, 'named': 2, 'property': 20,
                                   'identity': 2, 'edge-filter': 2,
                                   'destination-anonymous': 3, 'destination-named': 3}.items():
                self.assertEqual(actual[name]['rows'], [[0 if empty else expected]], name)

    def test_properties_identity_inequality_and_stage_aliases_keep_edge_values(self):
        queries = {
            'property': 'MATCH(a:P)-[r:R]->(b:P) RETURN sum(r.w) AS n',
            'identity': 'MATCH(a:P)-[r:R]->(b:P) RETURN count(DISTINCT r) AS n',
            'inequality': 'MATCH(a:P)-[r:R]->(b:P) MATCH(a)-[s:R]->(c:P) WHERE r <> s RETURN count(*) AS n',
            'stage-alias': 'MATCH(a:P)-[r:R]->(b:P) WITH r AS saved RETURN sum(saved.w) AS n',
            'predicate': 'MATCH(a:P)-[r:R]->(b:P) WHERE r.w > 5 RETURN count(*) AS n',
            'case': 'MATCH(a:P)-[r:R]->(b:P) RETURN sum(CASE WHEN r.w > 5 THEN 1 ELSE 0 END) AS n',
            'optional': 'MATCH(a:P) OPTIONAL MATCH(a)-[r:R]->(b:P) RETURN count(*) AS n,count(r) AS edges',
        }
        plans = self.estimate(queries)
        for name in ('property', 'identity', 'inequality', 'stage-alias', 'predicate', 'case'):
            self.assertTrue(any(op['type'] == 'GET_V' for op in operators(plans[name]['operators'])), name)
        degree = Counter(a for a, _, _ in self.edges)
        expected = {'property': [[38]], 'identity': [[5]],
            'inequality': [[sum(d * (d - 1) for d in degree.values())]],
            'stage-alias': [[38]], 'predicate': [[3]], 'case': [[3]], 'optional': [[6, 5]]}
        actual = self.execute(queries)
        for name, rows in expected.items():
            self.assertEqual(actual[name]['rows'], rows, name)

    def test_wildcard_projection_and_distinct_keep_parallel_edge_identity(self):
        # The two 1->2 edges share their endpoints but have distinct physical
        # identities. WITH DISTINCT * implicitly consumes the named edge.
        self.edges = [(1, 2, 2), (1, 2, 5)]
        queries = {
            'distinct-star': 'MATCH(a:P)-[edge:R]->(b:P) WITH DISTINCT * RETURN count(*) AS n',
            'return-star': 'MATCH(a:P)-[edge:R]->(b:P) RETURN *',
            'with-star': 'MATCH(a:P)-[edge:R]->(b:P) WITH * RETURN sum(edge.w) AS n',
        }
        plans = self.estimate(queries)
        for name in queries:
            self.assertTrue(any(op['type'] == 'GET_V' for op in operators(plans[name]['operators'])), name)
        actual = self.execute(queries)
        self.assertEqual(actual['distinct-star']['rows'], [[2]])
        self.assertEqual(actual['with-star']['rows'], [[7]])
        self.assertEqual(len(actual['return-star']['rows']), 2)
        self.assertEqual(actual['return-star']['columns'], ['a', 'b', 'edge'])
        self.assertEqual(len(actual['return-star']['types']), 3)

    @unittest.skipUnless(PROBE.is_file(), 'build check_index_rewrites')
    def test_production_bag_replacement_and_explicit_plan_have_equal_cost(self):
        self.schema['schema']['edge_types'].append({'type_id': 1, 'type_name': 'Shortcut',
            'properties': [], 'vertex_type_pair_relations': [{'source_vertex': 'P',
                'destination_vertex': 'P', 'relation': 'MANY_TO_MANY'}]})
        self.stats['vertex_type_statistics'][0]['count'] = 100
        self.stats['edge_type_statistics'][0]['vertex_type_pair_statistics'][0]['count'] = 10000
        self.stats['edge_type_statistics'].append({'type_id': 1, 'type_name': 'Shortcut',
            'vertex_type_pair_statistics': [{'source_vertex': 'P', 'destination_vertex': 'P', 'count': 100}]})
        source = 'MATCH(a:P)-[:R]->(b:P)-[:R]->(c:P) RETURN count(*) AS n'
        explicit = 'MATCH(a:P)-[:Shortcut]->(c:P) RETURN count(*) AS n'
        plans = self.estimate({'explicit': explicit})
        request = {'stats_path': str(self.path / 'stats.json'), 'candidates': [{
            'id': 'bag', 'relations': ['Shortcut'], 'properties': [],
            'fills': ['FILL Shortcut() FROM (MATCH(a:P)-[:R]->(b:P)-[:R]->(c:P) RETURN a,c)']}],
            'queries': [{'id': 'original', 'cypher': source}]}
        (self.path / 'production-input.json').write_text(json.dumps(request))
        process = subprocess.run([str(PROBE), '--compile-only', '--schema', str(self.path / 'schema.yaml'),
            '--input', str(self.path / 'production-input.json'), '--output', str(self.path / 'production-output.json')],
            env=runner_environment(implicit_rewrite=True), capture_output=True, text=True, timeout=120)
        self.assertEqual(process.returncode, 0, process.stdout + process.stderr)
        actual = json.loads((self.path / 'production-output.json').read_text())['queries'][0]
        self.assertTrue(actual['automatic_rewrite_success'], actual)
        self.assertEqual(actual['requires'], ['bag'])
        self.assertEqual(actual['execution_cost']['work'], plans['explicit']['execution_cost']['work'])
        chain = sum(1 for a, b, _ in self.edges for c, d, _ in self.edges if b == c)
        execution = self.execute({'original': source, 'explicit': explicit}, materialize=True)
        for row in execution.values():
            self.assertEqual(row['rows'], [[chain]])


    @unittest.skipUnless(PROBE.is_file(), 'build check_index_rewrites')
    def test_production_bag_with_retained_node_filter_has_equal_cost(self):
        self.schema['schema']['edge_types'].append({'type_id': 1, 'type_name': 'Shortcut',
            'properties': [], 'vertex_type_pair_relations': [{'source_vertex': 'P',
                'destination_vertex': 'P', 'relation': 'MANY_TO_MANY'}]})
        self.stats['vertex_type_statistics'][0]['count'] = 100
        self.stats['edge_type_statistics'][0]['vertex_type_pair_statistics'][0]['count'] = 10000
        self.stats['edge_type_statistics'].append({'type_id': 1, 'type_name': 'Shortcut',
            'vertex_type_pair_statistics': [{'source_vertex': 'P', 'destination_vertex': 'P', 'count': 100}]})
        source = 'MATCH(a:P)-[:R]->(b:P)-[:R]->(c:P) WHERE a.id <> 1 RETURN count(*) AS n'
        explicit = 'MATCH(a:P)-[:Shortcut]->(c:P) WHERE a.id <> 1 RETURN count(*) AS n'
        plans = self.estimate({'explicit': explicit})
        request = {'stats_path': str(self.path / 'stats.json'), 'candidates': [{
            'id': 'bag', 'relations': ['Shortcut'], 'properties': [],
            'fills': ['FILL Shortcut() FROM (MATCH(a:P)-[:R]->(b:P)-[:R]->(c:P) RETURN a,c)']}],
            'queries': [{'id': 'original', 'cypher': source}]}
        (self.path / 'production-input.json').write_text(json.dumps(request))
        process = subprocess.run([str(PROBE), '--compile-only', '--schema', str(self.path / 'schema.yaml'),
            '--input', str(self.path / 'production-input.json'), '--output', str(self.path / 'production-output.json')],
            env=runner_environment(implicit_rewrite=True), capture_output=True, text=True, timeout=120)
        self.assertEqual(process.returncode, 0, process.stdout + process.stderr)
        actual = json.loads((self.path / 'production-output.json').read_text())['queries'][0]
        self.assertTrue(actual['automatic_rewrite_success'], actual)
        self.assertEqual(actual['requires'], ['bag'])
        self.assertEqual(actual['execution_cost']['work'], plans['explicit']['execution_cost']['work'])
        chain = sum(1 for a, b, _ in self.edges for c, d, _ in self.edges if b == c and a != 1)
        execution = self.execute({'original': source, 'explicit': explicit}, materialize=True)
        for row in execution.values():
            self.assertEqual(row['rows'], [[chain]])


if __name__ == '__main__':
    unittest.main()
