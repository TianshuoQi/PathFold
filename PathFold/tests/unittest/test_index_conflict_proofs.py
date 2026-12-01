"""Bound enumeration and real execution of predicate-proved edge separation."""
import json
import os
from pathlib import Path
import subprocess
import tempfile
import unittest

from myscripts.rewrite_index_query import render_query


ROOT = Path(__file__).resolve().parents[2]
ENGINE = Path(os.environ.get('NEUG_ENUMERATION_ENGINE', ROOT / 'build/examples/cpp/enumerate_bi_history'))
RUNNER = Path(os.environ.get('NEUG_INDEX_FIXTURE_RUNNER', ROOT / 'build/tests/unittest/index_rewrite_fixture_runner'))


@unittest.skipUnless(ENGINE.is_file() and RUNNER.is_file(), 'Build enumeration and fixture runner')
class PredicateConflictProofTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.folder = Path(self.tmp.name)

    def invoke(self, engine, name, job):
        ip, op = self.folder / (name + '-input.json'), self.folder / (name + '-output.json')
        ip.write_text(json.dumps(job))
        result = subprocess.run([str(engine), str(ip), str(op)], capture_output=True, text=True, timeout=45)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        return json.loads(op.read_text())

    def enumerate(self, query):
        return self.invoke(ENGINE, 'enumeration', {
            'schema': str(ROOT / 'tests/resources/ldbc/configs/graph-bi.yaml'),
            'constraints': {'relationships': [{'types': ['KNOWS'], 'unique_endpoints': True}]},
            'limits': {'path': 1, 'views': 2, 'prefixes': False},
            'carriers': [{'kind': 'derived_edge', 'source_labels': ['PERSON'],
                          'destination_labels': ['PERSON'], 'unique_key': True,
                          'covers_all_keys': True, 'preserves_null': True, 'preserves_group_presence': True}],
            'queries': [{'id': 'chain', 'cypher': query, 'parameter_types': {}}]})

    def execute(self, name, commands, queries):
        rows = self.invoke(RUNNER, name, {'commands': commands, 'queries': queries})['queries']
        for row in rows:
            self.assertTrue(row['ok'], row)
        return {row['id']: row['rows'] for row in rows}

    def compare_two_read_plan(self, query):
        result = self.enumerate(query)
        self.assertFalse(any(row['truncated'] for row in result['coverage']))
        candidates = {}
        ids = {}
        for index, candidate in enumerate(result['candidates']):
            cid = 'view' + str(index)
            candidate['id'] = cid
            candidates[cid] = candidate
            ids[candidate['definition_key']] = cid
        use = next(u for u in result['uses'] if len(u['reads']) == 2)
        use['candidate_ids'] = [ids[key] for key in use['definitions']]
        use['query_part'] = result['query_parts'][use['query_part_ref']]
        required = {cid: candidates[cid] for cid in use['candidate_ids']}
        self.assertTrue(all(not c['columns'] for c in required.values()))
        accesses = {cid: {'row_label': cid + 'Rows',
                          'key_relationship_types': [cid + 'Src', cid + 'Dst'],
                          'value_properties': []} for cid in required}
        rewritten = render_query(query, [use], accesses, candidates)
        self.assertEqual(rewritten['status'], 'rewritten', rewritten)
        self.assertEqual(rewritten['read_use_count'], 2)

        commands = ['CREATE NODE TABLE PERSON(id INT64,PRIMARY KEY(id))',
                    'CREATE REL TABLE KNOWS(FROM PERSON TO PERSON)']
        commands += [f'CREATE (:PERSON {{id:{i}}})' for i in (1, 2, 3)]
        for a, b in ((1, 2), (2, 3), (1, 3), (3, 1), (2, 2)):
            commands.append(f'MATCH (a:PERSON),(b:PERSON) WHERE a.id={a} AND b.id={b} CREATE (a)-[:KNOWS]->(b)')
        source = self.execute('source', commands, [
            {'id': cid, 'cypher': candidate['source_query']} for cid, candidate in required.items()])
        for cid, rows in source.items():
            commands += [f'CREATE NODE TABLE {cid}Rows(id INT64,PRIMARY KEY(id))',
                         f'CREATE REL TABLE {cid}Src(FROM {cid}Rows TO PERSON)',
                         f'CREATE REL TABLE {cid}Dst(FROM {cid}Rows TO PERSON)']
            for index, (a, b) in enumerate(rows):
                a, b = json.loads(a)['id'], json.loads(b)['id']
                commands += [f'CREATE (:{cid}Rows {{id:{index}}})',
                             f'MATCH (r:{cid}Rows),(a:PERSON) WHERE r.id={index} AND a.id={a} CREATE (r)-[:{cid}Src]->(a)',
                             f'MATCH (r:{cid}Rows),(b:PERSON) WHERE r.id={index} AND b.id={b} CREATE (r)-[:{cid}Dst]->(b)']
        actual = self.execute('joint', commands, [{'id': 'original', 'cypher': query},
                                                 {'id': 'joint', 'cypher': rewritten['cypher']}])
        self.assertEqual(sorted(actual['joint']), sorted(actual['original']))
        return actual['original']

    def test_same_match_disjoint_edges_are_enumerated_rendered_materialized_and_executed(self):
        query = ('MATCH (a:PERSON)-[r:KNOWS]->(b:PERSON)-[s:KNOWS]->(c:PERSON) '
                 'WHERE a.id < b.id AND b.id < c.id RETURN a.id,b.id,c.id')
        self.assertEqual(self.compare_two_read_plan(query), [[1, 2, 3]])

    def test_disjunctive_escape_preserves_repeated_self_loop(self):
        query = ('MATCH (a:PERSON)-[r:KNOWS]->(b:PERSON)-[s:KNOWS]->(c:PERSON) '
                 'WHERE a.id < b.id OR a.id = b.id RETURN a.id,b.id,c.id')
        # Ordinary MATCH allows both occurrences to bind the same physical edge.
        self.assertIn([2, 2, 2], self.compare_two_read_plan(query))


if __name__ == '__main__':
    unittest.main()
