"""Native OPTIONAL reads need a witness for this match, not just a stored group."""
import copy
import json
from pathlib import Path
import subprocess
import tempfile
import unittest

from myscripts.index_native_materialization import native_realizations
from myscripts.index_runtime_batches import runner_environment
from myscripts.index_runtime_workload import bind_query_parameters
from myscripts.rewrite_index_query import render_query
from tests.unittest import test_rewrite_index_query as fixtures


ROOT = Path(__file__).resolve().parents[2]
RUNNER = ROOT / 'build/tests/unittest/index_rewrite_fixture_runner'


@unittest.skipUnless(RUNNER.is_file(), 'Build index_rewrite_fixture_runner')
class NativeOptionalBoundaryTests(unittest.TestCase):
    def test_recursive_endpoint_pair_reads_keep_zero_hops_and_mixed_source_labels(self):
        candidate = {'id': 'roots', 'kind': 4, 'keys': ['n0', 'n1'], 'columns': [],
            'definition_key': 'roots', 'logical_definition_key': 'roots',
            'nodes': [{'binding': 'n0', 'labels': ['COMMENT', 'POST']}, {'binding': 'n1', 'labels': ['POST']}],
            'source_query': 'MATCH(m:COMMENT:POST)-[:REPLYOF*0..]->(r:POST) RETURN DISTINCT m AS key_0,r AS key_1',
            'storage': {'kind': 'derived_edge'},
            'validation': {'semantic_proof': 'rule_checked_under_declared_contracts', 'source_binding': 'passed'}}
        outputs = [{'kind': 2, 'binding': name, 'name': 'id', 'children': [],
                    'cypher': '`' + name + '`.`id`'} for name in ['_m', '_r']]
        use = {'source': 'roots/0/0', 'scope': 'local', 'candidate_ids': ['roots'], 'definitions': ['roots'],
            'outputs': outputs, 'distinct': False, 'aliases': {'_m': 'message', '_r': 'root'},
            'remaining_relationships': [], 'remaining_filters': [], 'recoveries': [],
            'reads': [{'bindings': {'_m': 'n0', '_r': 'n1', '_path': 'e0'}, 'columns': {},
                       'covered_relationships': [0], 'optional': False, 'clause': 0}],
            'query_part': {'nodes': [{'binding': '_m', 'labels': ['COMMENT', 'POST']},
                                     {'binding': '_r', 'labels': ['POST']}],
                'relationships': [{'binding': '_path', 'source': 0, 'destination': 1,
                                   'types': ['REPLYOF'], 'recursive': True, 'lower_bound': 0,
                                   'upper_bound': 2**64-1, 'path_semantics': 'WALK', 'directed': True}],
                'clauses': [{'nodes': [0, 1], 'relationships': [0], 'optional': False, 'predicates': []}]}}
        native, accesses, builds, rejected = native_realizations(
            {'candidates': [candidate], 'uses': [use]}, {'POST': 'id', 'COMMENT': 'id'})
        self.assertFalse(rejected)
        original = ('MATCH(message:COMMENT:POST)-[:REPLYOF*0..]->(root:POST) '
                    'RETURN message.id AS messageId,root.id AS rootId ORDER BY messageId')
        rewritten = render_query(original, native['uses'], accesses,
                                 {c['id']: c for c in native['candidates']})
        self.assertEqual(rewritten['status'], 'rewritten', rewritten)
        commands = ['CREATE NODE TABLE POST(id INT64,PRIMARY KEY(id))',
                    'CREATE NODE TABLE COMMENT(id INT64,PRIMARY KEY(id))',
                    'CREATE REL TABLE REPLYOF(FROM COMMENT TO COMMENT,FROM COMMENT TO POST)',
                    'CREATE (:POST {id:1}),(:POST {id:4}),(:COMMENT {id:2}),(:COMMENT {id:3})',
                    'MATCH(c:COMMENT),(p:POST) WHERE c.id=2 AND p.id=1 CREATE(c)-[:REPLYOF]->(p)',
                    'MATCH(c:COMMENT),(p:COMMENT) WHERE c.id=3 AND p.id=2 CREATE(c)-[:REPLYOF]->(p)']
        commands += builds['roots-native']['commands']
        with tempfile.TemporaryDirectory() as directory:
            folder = Path(directory)
            ip, op = folder / 'in.json', folder / 'out.json'
            updates = [
                'CREATE (:COMMENT {id:5})',
                'MATCH(c:COMMENT {id:5}),(p:COMMENT {id:3}) CREATE(c)-[:REPLYOF]->(p)',
                'MATCH(c:COMMENT {id:2})-[r:REPLYOF]->(p:POST {id:1}) DELETE r',
                'MATCH(c:COMMENT {id:2}),(p:POST {id:4}) CREATE(c)-[:REPLYOF]->(p)',
            ]
            for events, expected in [
                ([], [[1, 1], [2, 1], [3, 1], [4, 4]]),
                (updates, [[1, 1], [2, 4], [3, 4], [4, 4], [5, 4]]),
                (['MATCH(c:COMMENT {id:3}),(p:POST {id:1}) CREATE(c)-[:REPLYOF]->(p)',
                  'MATCH(c:COMMENT {id:3})-[r:REPLYOF]->(p:COMMENT {id:2}) DELETE r'],
                 [[1, 1], [2, 1], [3, 1], [4, 4]]),
            ]:
                ip.write_text(json.dumps({'commands': commands + events, 'queries': [
                    {'id': 'original', 'cypher': original}, {'id': 'rewritten', 'cypher': rewritten['cypher']}]}))
                result = subprocess.run([str(RUNNER), str(ip), str(op)], capture_output=True,
                                        text=True, timeout=45, env=runner_environment())
                self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                rows = json.loads(op.read_text())['queries']
                self.assertTrue(all(row['ok'] for row in rows), rows)
                self.assertEqual(rows[0]['rows'], expected)
                self.assertEqual(rows[1]['rows'], rows[0]['rows'])

    def test_existing_group_with_false_or_null_boundary_predicate_is_null_extended(self):
        for mode in ('id', 'null_case'):
            with self.subTest(mode=mode), tempfile.TemporaryDirectory() as directory:
                query, uses, _, candidates = fixtures.count_fixture()
                live = 'message.id' if mode == 'id' else "CASE WHEN message.id>=0 THEN CAST(NULL,'INT64') ELSE message.id END"
                bound = '`_m`.`id`' if mode == 'id' else "CASE WHEN `_m`.`id`>=0 THEN CAST(NULL,'INT64') ELSE `_m`.`id` END"
                query = query.replace('WITH person, message,',
                    'WHERE (' + live + ') > $minimum\nWITH person, message,')
                predicate = {'kind': 4, 'binding': '', 'name': '>', 'type': 'BOOL',
                    'nullable': True, 'cypher': '(' + bound + ') > $minimum',
                    'children': [{'kind': 2, 'binding': '_m', 'name': 'id',
                                  'cypher': '`_m`.`id`', 'children': []},
                                 {'kind': 3, 'binding': '', 'name': 'minimum',
                                  'cypher': '$minimum', 'children': []}]}
                for candidate in candidates.values():
                    candidate['definition_key'] = candidate['id']
                for use in uses:
                    use['definitions'] = use['candidate_ids']
                    use['reads'][0]['match_predicates'] = [copy.deepcopy(predicate)]
                    use['query_part']['clauses'][-1]['predicates'] = [copy.deepcopy(predicate)]
                native, accesses, builds, rejected = native_realizations(
                    {'candidates': list(candidates.values()), 'uses': uses},
                    {'Person': 'id', 'Message': 'id', 'Tag': 'id'})
                self.assertFalse(rejected)
                rendered = render_query(query, native['uses'], accesses,
                                        {c['id']: c for c in native['candidates']}, stage_count=3)
                self.assertEqual(rendered['status'], 'rewritten', rendered)
                commands = fixtures.RewriteExecutionTests().commands()
                for build in builds.values():
                    commands.extend(build['commands'])
                jobs = []
                if mode == 'null_case':
                    jobs.append({'id': 'null-witness', 'cypher': 'MATCH (message:Message) RETURN message.id, (' + live + ') AS witness ORDER BY message.id'})
                for minimum in (0, 1, 3, 100):
                    for name, text in [('baseline', query), ('native', rendered['cypher'])]:
                        jobs.append({'id': str(minimum) + '-' + name,
                            'cypher': bind_query_parameters(text, {'parameter_types': {'minimum': 'INT64'}},
                                                            {'minimum': minimum})})
                folder = Path(directory)
                input_path, output_path = folder / 'input.json', folder / 'output.json'
                input_path.write_text(json.dumps({'commands': commands, 'queries': jobs}))
                result = subprocess.run([str(RUNNER), str(input_path), str(output_path)],
                                        capture_output=True, text=True, timeout=45)
                self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                rows = json.loads(output_path.read_text())['queries']
                self.assertTrue(all(row['ok'] for row in rows), rows)
                values = {row['id']: row['rows'] for row in rows}
                if mode == 'null_case':
                    self.assertEqual(values['null-witness'], [[i, None] for i in (1, 2, 3, 10, 11, 12)])
                for minimum in (0, 1, 3, 100):
                    expected = [[1, 4 if mode == 'id' and minimum < 1 else 0,
                                    3 if mode == 'id' and minimum < 1 else 0],
                                [2, 0, 0],
                                [3, 1 if mode == 'id' and minimum < 3 else 0, 0]]
                    self.assertEqual(values[str(minimum) + '-baseline'], expected)
                    self.assertEqual(values[str(minimum) + '-native'], expected)


if __name__ == '__main__':
    unittest.main()
