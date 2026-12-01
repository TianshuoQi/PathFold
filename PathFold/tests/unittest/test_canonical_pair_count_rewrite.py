"""Canonical one-edge COUNT materializations preserve optional distinct bags."""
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
RUNNER = Path(os.environ.get('NEUG_INDEX_FIXTURE_RUNNER',
                            ROOT / 'build/tests/unittest/index_rewrite_fixture_runner'))
PROBE = Path(os.environ.get('NEUG_INDEX_REWRITE_CHECKER',
                           ROOT / 'build/examples/cpp/check_index_rewrites'))
QUERY = ('MATCH (a:P)-[:DUP]->(extra:P), (b:P) '
         'OPTIONAL MATCH (a)-[edge:R]->(b) '
         'RETURN a.id AS sourceId,b.id AS targetId,count(DISTINCT edge) AS n '
         'ORDER BY sourceId,targetId')
FILL = ('FILL PairCount() FROM (MATCH (a:P)-[edge:R]->(b:P) '
        'RETURN a.id,b.id,count(edge) AS c)')


@unittest.skipUnless(RUNNER.is_file() and PROBE.is_file(), 'build fixture and metadata tools')
class CanonicalPairCountRewrite(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.path = Path(self.directory.name)

    def execute(self, edges, materialize):
        commands = ['CREATE NODE TABLE P(id INT64 PRIMARY KEY)',
                    'CREATE REL TABLE R(FROM P TO P)',
                    'CREATE REL TABLE DUP(FROM P TO P)',
                    'CREATE(:P {id:1}),(:P {id:2}),(:P {id:3}),(:P {id:4})',
                    'MATCH(a:P {id:1}),(b:P {id:3}),(c:P {id:4}) '
                    'CREATE(a)-[:DUP]->(b),(a)-[:DUP]->(c)',
                    'MATCH(a:P {id:2}),(b:P {id:4}) CREATE(a)-[:DUP]->(b)']
        commands += [f'MATCH(a:P {{id:{a}}}),(b:P {{id:{b}}}) CREATE(a)-[:R]->(b)'
                     for a, b in edges]
        if materialize:
            commands += ['CREATE REL TABLE PairCount(FROM P TO P,c INT64)', FILL]
        request = dict(commands=commands, queries=[dict(id='original', cypher=QUERY)])
        (self.path / 'execution-input.json').write_text(json.dumps(request))
        environment = runner_environment(implicit_rewrite=materialize)
        environment.pop('NEUG_ALLOW_LEGACY_FILL_EXPRESSIONS', None)
        process = subprocess.run([str(RUNNER), str(self.path / 'execution-input.json'),
                                  str(self.path / 'execution-output.json')],
                                 env=environment, capture_output=True, text=True, timeout=60)
        self.assertEqual(process.returncode, 0, process.stdout + process.stderr)
        output = json.loads((self.path / 'execution-output.json').read_text())
        self.assertTrue(output['queries'][0]['ok'], output)
        return output['queries'][0]['rows']

    def test_parallel_edges_self_loops_missing_pairs_and_upstream_duplicates(self):
        # The two equal endpoint pairs are distinct edge entities. The extra
        # DUP paths repeat each a=1 pair, which must not double its stored count.
        for edges in ([(1, 2), (1, 2), (1, 1), (2, 1), (3, 2)], []):
            with self.subTest(edges=edges):
                counts = Counter(edges)
                expected = [[a, b, counts[a, b]] for a in (1, 2) for b in range(1, 5)]
                self.assertEqual(self.execute(edges, False), expected)
                self.assertEqual(self.execute(edges, True), expected)

    def test_canonical_fill_is_registered_and_the_original_optional_query_rewrites(self):
        declared = dict(schema=dict(vertex_types=[dict(
            type_id=0, type_name='P', primary_keys=['id'], properties=[dict(
                property_id=0, property_name='id',
                property_type=dict(primitive_type='DT_SIGNED_INT64'))])], edge_types=[dict(
            type_id=i, type_name=name, vertex_type_pair_relations=[dict(
                source_vertex='P', destination_vertex='P', relation='MANY_TO_MANY')],
            properties=([dict(property_id=0, property_name='c',
                              property_type=dict(primitive_type='DT_SIGNED_INT64'))]
                        if name == 'PairCount' else []))
            for i, name in enumerate(('R', 'DUP', 'PairCount'))]))
        (self.path / 'schema.yaml').write_text(yaml.safe_dump(declared))
        request = dict(candidates=[dict(id='pair', relations=['PairCount'], fills=[FILL])],
                       queries=[dict(id='original', cypher=QUERY)])
        (self.path / 'input.json').write_text(json.dumps(request))
        environment = runner_environment(implicit_rewrite=True)
        environment.pop('NEUG_ALLOW_LEGACY_FILL_EXPRESSIONS', None)
        process = subprocess.run([str(PROBE), '--compile-only', '--schema', str(self.path / 'schema.yaml'),
                                  '--input', str(self.path / 'input.json'),
                                  '--output', str(self.path / 'output.json')],
                                 env=environment, capture_output=True, text=True, timeout=60)
        self.assertEqual(process.returncode, 0, process.stdout + process.stderr)
        output = json.loads((self.path / 'output.json').read_text())
        self.assertTrue(output['candidates'][0]['registered'], output)
        row = output['queries'][0]
        self.assertTrue(row['automatic_rewrite_success'], row)
        self.assertEqual(row['columns'], row['baseline_columns'])
        self.assertEqual(row['requires'], ['pair'])


if __name__ == '__main__':
    unittest.main()
