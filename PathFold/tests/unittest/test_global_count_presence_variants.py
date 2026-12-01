"""Implicit COUNT products must compare every proved presence-filter subset."""
import json
import os
from pathlib import Path
import subprocess
import tempfile
from types import SimpleNamespace
import unittest
from unittest import mock

import yaml

from myscripts.index_runtime_batches import runner_environment
from selection.verify_bound_count_semantics import statement_state, verify_logical

ROOT = Path(__file__).resolve().parents[2]
PROBE = Path(os.environ.get('NEUG_INDEX_REWRITE_CHECKER', ROOT / 'build/examples/cpp/check_index_rewrites'))
ESTIMATOR = Path(os.environ.get('INDEX_QUERY_ESTIMATOR', ROOT / 'build/examples/cpp/estimate_index_queries'))
RUNNER = Path(os.environ.get('NEUG_INDEX_FIXTURE_RUNNER', ROOT / 'build/tests/unittest/index_rewrite_fixture_runner'))
SOURCE = 'MATCH(a:A)-[:R]->(b:B), (a)-[:S]->(c:C) RETURN count(*) AS n'
FILLS = ['FILL A(nr) FROM (MATCH(a:A)-[:R]->(b:B) RETURN a.id,COUNT(*))',
         'FILL A(ns) FROM (MATCH(a:A)-[:S]->(c:C) RETURN a.id,COUNT(*))']


def explicit(mask):
    predicates = [f'a.{name} <> 0' for i, name in enumerate(('nr', 'ns')) if mask & (1 << i)]
    return ('MATCH(a:A)' + (' WHERE ' + ' AND '.join(predicates) if predicates else '') +
            ' RETURN CASE WHEN SUM(a.nr*a.ns) IS NULL THEN 0 ELSE SUM(a.nr*a.ns) END AS n')


@unittest.skipUnless(PROBE.is_file() and ESTIMATOR.is_file(), 'build metadata tools')
class GlobalCountPresenceVariants(unittest.TestCase):
    @mock.patch.dict(os.environ, {'NEUG_INDEX_REWRITE_SEARCH_MODE': 'search'})
    def test_implicit_global_product_matches_minimum_independent_filter_subset(self):
        vertex = lambda i, name: {'type_id': i, 'type_name': name, 'primary_keys': ['id'],
            'properties': [dict(property_id=j, property_name=p, property_type={'primitive_type': 'DT_SIGNED_INT64'})
                           for j, p in enumerate(('id', 'nr', 'ns') if name == 'A' else ('id',))]}
        edge = lambda i, name, target: {'type_id': i, 'type_name': name, 'properties': [],
            'vertex_type_pair_relations': [{'source_vertex': 'A', 'destination_vertex': target,
                                           'relation': 'MANY_TO_MANY'}]}
        schema = {'name': 'global_count_presence', 'schema': {
            'vertex_types': [vertex(i, name) for i, name in enumerate(('A', 'B', 'C'))],
            'edge_types': [edge(0, 'R', 'B'), edge(1, 'S', 'C')]}}
        stats = {'vertex_type_statistics': [dict(type_id=i, type_name=name, count=10000)
                 for i, name in enumerate(('A', 'B', 'C'))],
            'edge_type_statistics': [dict(type_id=i, type_name=name, vertex_type_pair_statistics=[
                dict(source_vertex='A', destination_vertex=label, count=1000000)])
                for i, (name, label) in enumerate((('R', 'B'), ('S', 'C')))]}
        with tempfile.TemporaryDirectory() as directory:
            p = Path(directory)
            (p / 'schema.yaml').write_text(yaml.safe_dump(schema))
            (p / 'stats.json').write_text(json.dumps(stats))
            estimate = {'schema': str(p / 'schema.yaml'), 'stats_path': str(p / 'stats.json'),
                'catalog_fills': FILLS, 'queries': [dict(id=str(mask), cypher=explicit(mask), execution_plan=True)
                                                   for mask in range(4)]}
            (p / 'direct.json').write_text(json.dumps(estimate))
            result = subprocess.run([str(ESTIMATOR), str(p / 'direct.json'), str(p / 'direct-out.json')],
                capture_output=True, text=True, timeout=60, env=runner_environment(implicit_rewrite=False))
            self.assertEqual(result.returncode, 0, result.stderr)
            direct = json.loads((p / 'direct-out.json').read_text())['queries']
            self.assertTrue(all(row['ok'] for row in direct), direct)
            self.assertLess(direct[0]['execution_cost']['work'], min(row['execution_cost']['work'] for row in direct[1:]))
            request = {'stats_path': str(p / 'stats.json'), 'candidates': [dict(id=name, fills=[fill],
                properties=[dict(table='A', property=name)], relations=[]) for name, fill in zip(('nr', 'ns'), FILLS)],
                'queries': [dict(id='original', cypher=SOURCE)]}
            (p / 'implicit.json').write_text(json.dumps(request))
            result = subprocess.run([str(PROBE), '--compile-only', '--schema', str(p / 'schema.yaml'),
                '--input', str(p / 'implicit.json'), '--output', str(p / 'implicit-out.json')],
                capture_output=True, text=True, timeout=60, env=runner_environment(implicit_rewrite=True))
            self.assertEqual(result.returncode, 0, result.stderr)
            actual = json.loads((p / 'implicit-out.json').read_text())['queries'][0]
            self.assertTrue(actual['automatic_rewrite_success'], actual)
            self.assertEqual(actual['requires'], ['nr', 'ns'])
            self.assertTrue(actual['index_rewrite_search']['complete'], actual['index_rewrite_search'])
            self.assertEqual(actual['index_rewrite_search']['failures'], 0)
            self.assertEqual(actual['execution_cost']['work'], direct[0]['execution_cost']['work'])
            self.assertNotIn('NOT_EQUALS', actual['logical_plan'])
            # Check the projection through the actual child value scope.
            # A CASE and its SUM accumulator sharing the output alias lets
            # GExprConverter resolve the CASE to that existing child column,
            # bypassing the intended empty-input guard.
            state = statement_state(actual['bound_rewrite_trace']['after'])
            proof = verify_logical(actual['structured_logical_plan'], state,
                                   SimpleNamespace(edge_domains={}))
            self.assertEqual(proof['status'], 'proved')

    @unittest.skipUnless(RUNNER.is_file(), 'build fixture runner')
    def test_empty_carrier_zero_factors_and_parallel_bags_keep_count_and_sum_semantics(self):
        for vertices, edges in ((True, True), (True, False), (False, False)):
            for implicit in (False, True):
                with self.subTest(vertices=vertices, edges=edges, implicit=implicit), tempfile.TemporaryDirectory() as directory:
                    p = Path(directory)
                    commands = ['CREATE NODE TABLE A(id INT64 PRIMARY KEY,nr INT64 DEFAULT 0,ns INT64 DEFAULT 0)',
                        'CREATE NODE TABLE B(id INT64 PRIMARY KEY)', 'CREATE NODE TABLE C(id INT64 PRIMARY KEY)',
                        'CREATE REL TABLE R(FROM A TO B)', 'CREATE REL TABLE S(FROM A TO C)']
                    if vertices:
                        commands += ['CREATE(:A{id:1}),(:A{id:2}),(:A{id:3}),(:B{id:1}),(:C{id:1})']
                    if edges:
                        for label, rel, ids in [('B', 'R', (1, 1, 3)), ('C', 'S', (1, 1, 1, 2))]:
                            commands += [f'MATCH(a:A {{id:{aid}}}),(x:{label}) CREATE(a)-[:{rel}]->(x)' for aid in ids]
                    commands += FILLS
                    queries = [dict(id='original', cypher=SOURCE),
                               dict(id='unaliased', cypher=SOURCE.replace(' AS n', ''))]
                    queries += [dict(id=str(mask), cypher=explicit(mask)) for mask in range(4)]
                    # User SUM and grouped COUNT do not inherit the global
                    # COUNT proof. Compare them across rewrite modes as well.
                    queries += [dict(id='sum', cypher=SOURCE.replace('count(*)', 'SUM(a.id)')),
                        dict(id='grouped', cypher=SOURCE.replace('count(*) AS n', 'a.id AS id,count(*) AS n ORDER BY id'))]
                    (p / 'input.json').write_text(json.dumps(dict(commands=commands, queries=queries)))
                    result = subprocess.run([str(RUNNER), str(p / 'input.json'), str(p / 'output.json')],
                        capture_output=True, text=True, timeout=60, env=runner_environment(implicit_rewrite=implicit))
                    self.assertEqual(result.returncode, 0, result.stderr)
                    rows = json.loads((p / 'output.json').read_text())['queries']
                    self.assertTrue(all(row['ok'] for row in rows), rows)
                    expected = [[6 if edges else 0]]
                    for row in rows[:6]:
                        self.assertEqual(row['rows'], expected, row)
                    self.assertEqual(rows[-1]['rows'], [[1, 6]] if edges else [])
                    if not implicit:
                        sum_rows = rows[-2]['rows']
                        unaliased_columns = rows[1]['columns']
                    else:
                        self.assertEqual(rows[-2]['rows'], sum_rows)
                        self.assertEqual(rows[1]['columns'], unaliased_columns)


if __name__ == '__main__':
    unittest.main()
