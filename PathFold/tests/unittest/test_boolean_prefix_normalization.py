"""Typed Boolean predicates and unique prefix carriers share one physical form."""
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
PROBE = Path(os.environ.get('NEUG_INDEX_REWRITE_CHECKER', ROOT / 'build/examples/cpp/check_index_rewrites'))
RUNNER = Path(os.environ.get('NEUG_INDEX_FIXTURE_RUNNER', ROOT / 'build/tests/unittest/index_rewrite_fixture_runner'))

FIRST = 'MATCH(a:P)-[:R]->(m:P) WITH a,COUNT(m) AS n '
SECOND = 'MATCH(a)-[:K]->(b:P) '
ORIGINAL = FIRST + SECOND + 'RETURN SUM(n) AS total'
FILL = 'FILL P(value,present) FROM (' + FIRST + SECOND + 'WITH a,SUM(n) AS value RETURN a.id,value,true)'


def schema():
    properties = [dict(property_id=i, property_name=name, property_type={'primitive_type': kind})
                  for i, (name, kind) in enumerate((('id', 'DT_SIGNED_INT64'),
                      ('value', 'DT_SIGNED_INT64'), ('present', 'DT_BOOL')))]
    return dict(schema=dict(vertex_types=[dict(type_id=0, type_name='P', primary_keys=['id'], properties=properties)],
        edge_types=[dict(type_id=i, type_name=rel, properties=[], vertex_type_pair_relations=[
            dict(source_vertex='P', destination_vertex='P', relation='MANY_TO_MANY')])
            for i, rel in enumerate(('R', 'K'))]))


def metadata(directory):
    (directory / 'schema.yaml').write_text(yaml.safe_dump(schema()))
    stats = dict(vertex_type_statistics=[dict(type_name='P', count=1000)], edge_type_statistics=[
        dict(type_name=rel, vertex_type_pair_statistics=[dict(source_vertex='P', destination_vertex='P', count=100000)])
        for rel in ('R', 'K')])
    (directory / 'stats.json').write_text(json.dumps(stats))
    return dict(schema=str(directory / 'schema.yaml'), stats_path=str(directory / 'stats.json'))


def explicit(predicate='property'):
    start = ('MATCH(a:P {present:true})' if predicate == 'map' else
             'MATCH(a:P) WHERE ' + {'property': 'a.present', 'equals': 'a.present=true',
                                    'reverse': 'true=a.present'}[predicate])
    return start + ' WITH a,a.value AS value RETURN SUM(value) AS total'


def run_fixture(test, commands, queries, implicit):
    with tempfile.TemporaryDirectory() as temporary:
        directory = Path(temporary)
        (directory / 'input.json').write_text(json.dumps(dict(commands=commands, queries=queries)))
        process = subprocess.run([str(RUNNER), str(directory / 'input.json'), str(directory / 'output.json')],
            text=True, capture_output=True, timeout=60, env=runner_environment(implicit_rewrite=implicit))
        test.assertEqual(process.returncode, 0, process.stderr)
        result = json.loads((directory / 'output.json').read_text())['queries']
        test.assertTrue(all(row['ok'] for row in result), result)
        return {row['id']: row for row in result}


@unittest.skipUnless(ESTIMATOR.is_file() and PROBE.is_file(), 'build metadata tools')
class BooleanPrefixMetadata(unittest.TestCase):
    def estimate(self, directory, queries):
        request = dict(metadata(directory), catalog_fills=[FILL], queries=[
            dict(id=str(i), cypher=query, execution_plan=True) for i, query in enumerate(queries)])
        (directory / 'direct.json').write_text(json.dumps(request))
        process = subprocess.run([str(ESTIMATOR), str(directory / 'direct.json'), str(directory / 'direct-out.json')],
            text=True, capture_output=True, timeout=60, env=runner_environment(implicit_rewrite=False))
        self.assertEqual(process.returncode, 0, process.stderr)
        rows = json.loads((directory / 'direct-out.json').read_text())['queries']
        self.assertTrue(all(row['ok'] for row in rows), rows)
        self.assertTrue(all(not row['index_rewrite_search']['compared'] and
                            row['index_rewrite_search']['alternatives'] == 0 for row in rows))
        return rows

    def test_bare_boolean_where_equality_and_pattern_map_have_same_independent_cost(self):
        with tempfile.TemporaryDirectory() as temporary:
            rows = self.estimate(Path(temporary), [explicit(kind) for kind in ('property', 'equals', 'reverse', 'map')])
            self.assertEqual(len({row['execution_cost']['work'] for row in rows}), 1)
            self.assertEqual(len({row['execution_cost']['operators'][0]['output_rows'] for row in rows}), 1)
            for row in rows:
                self.assertNotIn('EQUALS(', json.dumps(row['operators']))

    def test_implicit_unique_node_prefix_matches_independent_plan_without_distinct(self):
        with tempfile.TemporaryDirectory() as temporary:
            directory = Path(temporary)
            direct = self.estimate(directory, [explicit()])[0]
            request = dict(stats_path=str(directory / 'stats.json'), candidates=[dict(id='prefix', fills=[FILL],
                properties=[dict(table='P', property=name) for name in ('value', 'present')], relations=[])],
                queries=[dict(id='original', cypher=ORIGINAL)])
            (directory / 'implicit.json').write_text(json.dumps(request))
            process = subprocess.run([str(PROBE), '--compile-only', '--schema', str(directory / 'schema.yaml'),
                '--input', str(directory / 'implicit.json'), '--output', str(directory / 'implicit-out.json')],
                text=True, capture_output=True, timeout=60, env=runner_environment(implicit_rewrite=True))
            self.assertEqual(process.returncode, 0, process.stderr)
            actual = json.loads((directory / 'implicit-out.json').read_text())['queries'][0]
            self.assertTrue(actual['automatic_rewrite_success'], actual)
            self.assertEqual(actual['requires'], ['prefix'])
            self.assertTrue(actual['index_rewrite_search']['complete'])
            self.assertEqual(actual['index_rewrite_search']['failures'], 0)
            self.assertEqual(actual['execution_cost']['work'], direct['execution_cost']['work'])
            self.assertNotIn('DISTINCT[', actual['logical_plan'])
            trace = actual['bound_rewrite_trace']['after']['single_queries'][0]['parts'][0]
            self.assertFalse(trace['projection']['distinct'])
            self.assertEqual(sum(len(g['nodes']) for c in trace['reading_clauses'] for g in c['graphs']), 1)
            self.assertTrue(all(not g['relationships'] for c in trace['reading_clauses'] for g in c['graphs']))


@unittest.skipUnless(RUNNER.is_file(), 'build fixture runner')
class BooleanPrefixExecution(unittest.TestCase):
    def test_boolean_forms_keep_false_null_and_optional_boundaries(self):
        commands = ['CREATE NODE TABLE P(id INT64 PRIMARY KEY,flag BOOL DEFAULT false)',
                    'CREATE REL TABLE R(FROM P TO P)',
                    'CREATE(:P{id:1,flag:true}),(:P{id:2,flag:false}),(:P{id:3,flag:true})',
                    'MATCH(a:P{id:1}),(b:P) WHERE b.id>1 CREATE(a)-[:R]->(b)']
        queries, expected = [], {}
        for kind in ('property', 'equals', 'reverse', 'map'):
            predicate = {'property': 'b.flag', 'equals': 'b.flag=true', 'reverse': 'true=b.flag'}.get(kind)
            optional = ('OPTIONAL MATCH(a)-[:R]->(b:P {flag:true})' if kind == 'map' else
                        'OPTIONAL MATCH(a)-[:R]->(b:P) WHERE ' + predicate)
            queries.append(dict(id=kind, cypher='MATCH(a:P) ' + optional + ' RETURN a.id AS aid,b.id AS bid ORDER BY aid,bid'))
            expected[kind] = [[1, 3], [2, None], [3, None]]
            if kind != 'map':
                queries.append(dict(id='after-' + kind, cypher='MATCH(a:P) OPTIONAL MATCH(a)-[:R]->(b:P) '
                    'WITH a,b WHERE ' + predicate + ' RETURN a.id AS aid,b.id AS bid ORDER BY aid,bid'))
                expected['after-' + kind] = [[1, 3]]
        queries += [dict(id='projection', cypher='MATCH(a:P) OPTIONAL MATCH(a)-[:R]->(b:P) '
                        'RETURN a.id AS aid,b.id AS bid,b.flag=true AS projected ORDER BY aid,bid'),
                    dict(id='false', cypher='MATCH(a:P) WHERE a.flag=false RETURN a.id AS id')]
        expected['projection'] = [[1, 2, False], [1, 3, True], [2, None, None], [3, None, None]]
        expected['false'] = [[2]]
        for implicit in (False, True):
            with self.subTest(implicit=implicit):
                rows = run_fixture(self, commands, queries, implicit)
                self.assertEqual({key: row['rows'] for key, row in rows.items()}, expected)
                self.assertEqual(rows['projection']['columns'], ['aid', 'bid', 'projected'])

    def test_equal_payload_nodes_and_parallel_relationship_carriers_preserve_group_counts(self):
        stages = ('MATCH(a:P) OPTIONAL MATCH(a)-[:R]->(m:P) WITH a,COUNT(m) AS n '
                  'MATCH(a)-[:K]->(b:P) ')
        for carrier in ('node', 'relationship'):
            commands = ['CREATE NODE TABLE P(id INT64 PRIMARY KEY,value INT64 DEFAULT 0,present BOOL DEFAULT false)',
                        'CREATE REL TABLE R(FROM P TO P)',
                        'CREATE REL TABLE K(FROM P TO P,value INT64 DEFAULT 0,present BOOL DEFAULT false)',
                        'CREATE(:P{id:1}),(:P{id:2}),(:P{id:3}),(:P{id:4}),(:P{id:9})']
            commands += [f'MATCH(a:P{{id:{aid}}}),(b:P{{id:9}}) CREATE(a)-[:{rel}]->(b)'
                         for rel, ids in [('R', (1, 2)), ('K', (1, 1, 2, 2, 3))] for aid in ids]
            if carrier == 'node':
                commands += ['FILL P(value,present) FROM (' + stages +
                             'WITH a,SUM(n) AS value RETURN a.id,value,true)']
                read = 'MATCH(a:P) WHERE a.present WITH a,a.value AS value '
                rows_read = 'MATCH(a:P) WHERE a.present RETURN a.id AS id,a.value AS value ORDER BY id'
            else:
                commands += ['FILL K(value,present) FROM (' + stages +
                             'WITH a,b,SUM(n) AS value RETURN a.id,b.id,value,true)']
                read = 'MATCH(a:P)-[r:K]->(b:P) WHERE r.present WITH DISTINCT a,b,r.value AS value '
                rows_read = ('MATCH(a:P)-[r:K]->(b:P) WHERE r.present '
                             'RETURN DISTINCT a.id AS id,r.value AS value ORDER BY id')
            queries = [dict(id='original', cypher=stages + 'RETURN SUM(n) AS total'),
                       dict(id='read', cypher=read + 'RETURN SUM(value) AS total'),
                       dict(id='groups', cypher=rows_read),
                       dict(id='user-distinct', cypher=read + 'WITH DISTINCT value RETURN SUM(value) AS total')]
            for implicit in (False, True):
                with self.subTest(carrier=carrier, implicit=implicit):
                    rows = run_fixture(self, commands, queries, implicit)
                    self.assertEqual(rows['original']['rows'], [[4]])
                    self.assertEqual(rows['read']['rows'], [[4]])
                    self.assertEqual(rows['groups']['rows'], [[1, 2], [2, 2], [3, 0]])
                    self.assertEqual(rows['user-distinct']['rows'], [[2]])


if __name__ == '__main__':
    unittest.main()
