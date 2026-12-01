"""Mandatory MATCH commutation must preserve multiplicity and empty groups."""
import copy
import json
from pathlib import Path
import subprocess
import tempfile
import unittest

from myscripts.index_native_materialization import native_realizations
from myscripts.index_runtime_batches import runner_environment
from myscripts.rewrite_index_query import render_query

ROOT = Path(__file__).resolve().parents[2]
RUNNER = ROOT / 'build/tests/unittest/index_rewrite_fixture_runner'


def fixture():
    aggregate = {'kind': 5, 'name': 'COUNT', 'binding': '', 'type': 'INT64',
                 'children': [], 'cypher': 'COUNT(*)'}
    candidate = {'id': 'suffix', 'definition_key': 'suffix', 'kind': 1, 'keys': ['n0'],
        'nodes': [{'binding': 'n0', 'labels': ['B']}, {'binding': 'n1', 'labels': ['C']},
                  {'binding': 'n2', 'labels': ['D']}],
        'columns': [{'kind': 1, 'structural_key': 'count', 'type': 'INT64'}],
        'source_query': 'MATCH (b:B)-[:S]->(c:C) MATCH (c)-[:T]->(d:D) RETURN b AS key_0,COUNT(*) AS value_0',
        'storage': {'kind': 'vertex'},
        'validation': {'semantic_proof': 'rule_checked_under_declared_contracts', 'source_binding': 'passed'}}
    use = {'scope': 'local', 'source': 'q/0/0', 'definitions': ['suffix'], 'candidate_ids': ['suffix'],
        'distinct': False, 'group_by': [], 'outputs': [aggregate],
        'aliases': {x: x for x in 'abcd'}, 'remaining_relationships': [0], 'remaining_filters': [],
        'reads': [{'bindings': {'b': 'n0', 'c': 'n1', 'd': 'n2'},
                   'columns': {'count': 0}, 'optional': False, 'covered_relationships': [1, 2]}],
        'recoveries': [{'rule': 'R2a', 'aggregate': aggregate, 'reads': [0], 'required_columns': ['count']}],
        'query_part': {'input_bindings': [],
            'nodes': [{'binding': x.lower(), 'labels': [x]} for x in 'ABCD'],
            'relationships': [{'binding': 'e' + str(i), 'source': i, 'destination': i + 1,
                               'types': [r], 'directed': True, 'recursive': False}
                              for i, r in enumerate('RST')],
            'clauses': [{'optional': False, 'relationships': [i], 'nodes': [i, i + 1], 'predicates': []}
                        for i in range(3)]}}
    enum, accesses, builds, rejected = native_realizations(
        {'candidates': [candidate], 'uses': [use]}, {x: 'id' for x in 'ABCD'})
    assert not rejected, rejected
    query = 'MATCH (a:A)-[:R]->(b:B) MATCH (b)-[:S]->(c:C) MATCH (c)-[:T]->(d:D) RETURN COUNT(*) AS n'
    return query, enum['uses'][0], accesses, {c['id']: c for c in enum['candidates']}, builds['suffix-native']['commands']


class CrossMatchRewrite(unittest.TestCase):
    def test_only_unfiltered_uncorrelated_mandatory_boundaries_commute(self):
        query, use, accesses, candidates, _ = fixture()
        self.assertEqual(render_query(query, [use], accesses, candidates)['status'], 'rewritten')
        for condition in ('optional', 'filter', 'input', 'recursive'):
            changed = copy.deepcopy(use)
            part = changed['query_part']
            if condition == 'optional':
                part['clauses'][0]['optional'] = True
            elif condition == 'filter':
                part['clauses'][1]['predicates'] = [{'cypher': 'b.id > 0'}]
            elif condition == 'input':
                part['input_bindings'] = ['a']
            else:
                part['relationships'][0]['recursive'] = True
            result = render_query(query, [changed], accesses, candidates)
            self.assertEqual(result['status'], 'unsupported', (condition, result))
            self.assertIn('predicate-free mandatory joins', result['reason'])

    @unittest.skipUnless(RUNNER.exists(), 'Build index_rewrite_fixture_runner')
    def test_native_multihop_summary_keeps_parallel_edge_multiplicity(self):
        query, use, accesses, candidates, build = fixture()
        rewritten = render_query(query, [use], accesses, candidates)
        self.assertEqual(rewritten['status'], 'rewritten', rewritten)
        commands = [f'CREATE NODE TABLE {x}(id INT64,PRIMARY KEY(id))' for x in 'ABCD']
        commands += [f'CREATE REL TABLE {r}(FROM {a} TO {b})' for r, a, b in zip('RST', 'ABC', 'BCD')]
        commands += [f'CREATE (:{x} {{id:1}})' for x in 'ABCD']
        commands += ['CREATE (:B {id:2})']  # An upstream key with no complete suffix.
        for relation, a, b, count in [('R', 'A', 'B', 2), ('S', 'B', 'C', 3), ('T', 'C', 'D', 2)]:
            commands += [f'MATCH(a:{a}),(b:{b}) WHERE a.id=1 AND b.id=1 CREATE(a)-[:{relation}]->(b)'] * count
        commands += ['MATCH(a:A),(b:B) WHERE b.id=2 CREATE(a)-[:R]->(b)']
        with tempfile.TemporaryDirectory() as directory:
            source, output = Path(directory) / 'input.json', Path(directory) / 'output.json'
            source.write_text(json.dumps({'commands': commands + build, 'queries': [
                {'id': 'original', 'cypher': query}, {'id': 'view', 'cypher': rewritten['cypher']}]}))
            run = subprocess.run([str(RUNNER), str(source), str(output)], capture_output=True,
                                 text=True, timeout=45, env=runner_environment())
            self.assertEqual(run.returncode, 0, run.stdout + run.stderr)
            rows = json.loads(output.read_text())['queries']
            self.assertTrue(all(row['ok'] for row in rows), rows)
            self.assertEqual(rows[0]['rows'], [[12]])
            self.assertEqual(rows[1]['rows'], rows[0]['rows'])


if __name__ == '__main__':
    unittest.main()
