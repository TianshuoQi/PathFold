"""Every relational key uses the physical relationship, not its traversal."""

import json
import os
from pathlib import Path
import subprocess
import tempfile
import unittest

from myscripts.index_runtime_batches import runner_environment


ROOT = Path(__file__).resolve().parents[2]
RUNNER = Path(os.environ.get(
    'NEUG_INDEX_FIXTURE_RUNNER',
    ROOT / 'build/tests/unittest/index_rewrite_fixture_runner'))


@unittest.skipUnless(RUNNER.is_file(), 'Build index_rewrite_fixture_runner')
class RelationshipDistinctKeysExecution(unittest.TestCase):
    def execute(self, queries, extra_commands=()):
        # Parallel edges are inserted in one transaction, so identical payloads
        # also have identical timestamps. Identity cannot use either as a key.
        commands = [
            'CREATE NODE TABLE P(id INT64 PRIMARY KEY)',
            'CREATE NODE TABLE T(id INT64 PRIMARY KEY)',
            'CREATE REL TABLE R(FROM P TO P,w INT64)',
            'CREATE REL TABLE E(FROM P TO P)',
            'CREATE REL TABLE U(FROM P TO P,w INT64,z STRING)',
            'CREATE REL TABLE M(FROM P TO T,FROM T TO P,w INT64)',
            'CREATE(:P {id:1}),(:P {id:2}),(:P {id:3}),(:P {id:4}),(:T {id:1})',
            'MATCH(a:P {id:1}),(b:P {id:2}) '
            'CREATE(a)-[:R {w:5}]->(b),(a)-[:R {w:5}]->(b)',
            'MATCH(a:P {id:1}) CREATE(a)-[:R {w:9}]->(a)',
            'MATCH(a:P {id:2}),(b:P {id:1}) CREATE(a)-[:R {w:7}]->(b)',
            'MATCH(a:P {id:1}),(b:P {id:2}) CREATE(a)-[:E]->(b),(a)-[:E]->(b)',
            "MATCH(a:P {id:1}),(b:P {id:2}) CREATE(a)-[:U {w:5,z:'same'}]->(b),"
            "(a)-[:U {w:5,z:'same'}]->(b)",
            'MATCH(a:P {id:1}),(b:T {id:1}) '
            'CREATE(a)-[:M {w:5}]->(b),(a)-[:M {w:5}]->(b),(b)-[:M {w:5}]->(a)',
        ]
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory)
            source, output = path / 'input.json', path / 'output.json'
            source.write_text(json.dumps({
                'commands': commands + list(extra_commands),
                'queries': [{'id': key, 'cypher': query}
                            for key, query in queries.items()]}))
            process = subprocess.run(
                [str(RUNNER), str(source), str(output)], capture_output=True,
                text=True, timeout=60,
                env=runner_environment(implicit_rewrite=False))
            self.assertEqual(process.returncode, 0, process.stdout + process.stderr)
            results = json.loads(output.read_text())['queries']
        self.assertTrue(all(row['ok'] for row in results), results)
        return {row['id']: row['rows'] for row in results}

    def test_directed_parallel_edges_survive_all_distinct_and_group_keys(self):
        prefix = 'MATCH(a:P)-[edge:R]->(b:P) '
        queries = {
            'star': prefix + 'WITH DISTINCT * RETURN count(*) AS n',
            'edge': prefix + 'WITH DISTINCT edge RETURN count(*) AS n',
            'composite': prefix + 'WITH DISTINCT edge,1 AS fixed RETURN count(*) AS n',
            'aggregate': prefix + 'RETURN count(DISTINCT edge) AS n',
            'group': prefix + 'WITH edge,count(*) AS uses RETURN count(*) AS n',
            'repeat': prefix + 'MATCH(w:P) WITH DISTINCT edge,w.id % 1 AS fixed '
            'RETURN count(*) AS n',
        }
        self.assertEqual(self.execute(queries), {key: [[4]] for key in queries})

    def test_undirected_access_and_self_loops_keep_one_identity_per_entity(self):
        prefix = 'MATCH(a:P)-[edge:R]-(b:P) '
        queries = {
            'edge': prefix + 'WITH DISTINCT edge RETURN count(*) AS n',
            'composite': prefix + 'WITH DISTINCT edge,1 AS fixed RETURN count(*) AS n',
            'aggregate': prefix + 'RETURN count(DISTINCT edge) AS n',
            'group': prefix + 'WITH edge,count(*) AS uses RETURN count(*) AS n',
            # Endpoint bindings still distinguish the two orientations; only
            # the self-loop's equal binding is removed by the complete key.
            'star': prefix + 'WITH DISTINCT * RETURN count(*) AS n',
            'self-loop': 'MATCH(a:P {id:1})-[edge:R]-(b:P {id:1}) '
            'WITH DISTINCT edge,1 AS fixed RETURN count(*) AS n',
            'incoming': 'MATCH(a:P)<-[edge:R]-(b:P) '
            'WITH DISTINCT edge RETURN count(*) AS n',
        }
        expected = {key: [[4]] for key in queries}
        expected.update({'star': [[7]], 'self-loop': [[1]]})
        self.assertEqual(self.execute(queries), expected)

    def test_empty_and_unbundled_payloads_and_mutation_preserve_identity(self):
        queries = {}
        for relation in ('E', 'U'):
            prefix = f'MATCH(a:P)-[edge:{relation}]-(b:P) '
            queries[f'{relation}-aggregate'] = prefix + 'RETURN count(DISTINCT edge) AS n'
            queries[f'{relation}-composite'] = prefix + \
                'WITH DISTINCT edge,1 AS fixed RETURN count(*) AS n'
        # Unbundled updates can advance only the outgoing CSR timestamp.
        commands = ['MATCH(a:P)-[edge:U]->(b:P) SET edge.w=6']
        self.assertEqual(self.execute(queries, commands), {key: [[2]] for key in queries})

    def test_mixed_label_predicates_optional_nulls_and_equality_keys(self):
        queries = {
            'mixed-aggregate': 'MATCH(a:P:T)-[edge:M]-(b:P:T) WHERE edge.w > 0 '
            'RETURN count(DISTINCT edge) AS n',
            'mixed-composite': 'MATCH(a:P:T)-[edge:M]-(b:P:T) WHERE edge.w > 0 '
            'WITH DISTINCT edge,1 AS fixed RETURN count(*) AS n',
            'optional': 'MATCH(a:P) OPTIONAL MATCH(a)-[edge:E]->(b:P) '
            'WITH DISTINCT a,edge RETURN count(*) AS n',
            'optional-aggregate': 'MATCH(a:P) OPTIONAL MATCH(a)-[edge:E]->(b:P) '
            'RETURN count(DISTINCT edge) AS n',
            'equality': 'MATCH(a:P)-[r:R]->(b:P) MATCH(b)<-[s:R]-(a) '
            'WHERE r=s RETURN count(*) AS n',
        }
        self.assertEqual(self.execute(queries), {
            'mixed-aggregate': [[3]], 'mixed-composite': [[3]],
            'optional': [[5]], 'optional-aggregate': [[2]], 'equality': [[4]]})

    def test_visible_offsets_after_delete_update_and_insert_keep_entity_keys(self):
        commands = [
            'MATCH(a:P {id:1})-[edge:R]->(b:P {id:2}) WITH edge LIMIT 1 DELETE edge',
            'MATCH(a:P {id:1})-[edge:R]->(b:P {id:2}) SET edge.w=6',
            'MATCH(a:P {id:1}),(b:P {id:2}) CREATE(a)-[:R {w:6}]->(b)',
        ]
        queries = {
            'aggregate': 'MATCH(a:P)-[edge:R]-(b:P) RETURN count(DISTINCT edge) AS n',
            'composite': 'MATCH(a:P)-[edge:R]-(b:P) '
            'WITH DISTINCT edge,1 AS fixed RETURN count(*) AS n',
            'payload': 'MATCH(a:P)-[edge:R]->(b:P) RETURN sum(edge.w) AS n',
        }
        self.assertEqual(self.execute(queries, commands), {
            'aggregate': [[4]], 'composite': [[4]], 'payload': [[28]]})

    def test_delete_keeps_bound_entities_across_aliases_labels_and_nulls(self):
        queries = {
            'R': 'MATCH(a:P)-[edge:R]->(b:P) RETURN count(edge) AS n',
            'E': 'MATCH(a:P)-[edge:E]->(b:P) RETURN count(edge) AS n',
            'M': 'MATCH(a:P:T)-[edge:M]->(b:P:T) RETURN count(edge) AS n',
        }
        commands = [
            'MATCH(a:P {id:1})-[r:E]->(b:P {id:2}) MATCH(a)-[s:R]->(b) '
            'WITH r,s LIMIT 1 DELETE r,s',
            'MATCH(a:P:T)-[edge:M]->(b:P:T) WITH edge LIMIT 1 DELETE edge',
            'MATCH(a:P {id:4}) OPTIONAL MATCH(a)-[edge:E]->(b:P) DELETE edge',
        ]
        self.assertEqual(self.execute(queries, commands), {
            'R': [[3]], 'E': [[1]], 'M': [[2]]})


if __name__ == '__main__':
    unittest.main()
