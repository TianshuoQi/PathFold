"""Partitioned DISTINCT: duplicate witnesses, empty groups, and overlap traps."""
import copy
import itertools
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
    def node(name):
        return {'kind': 1, 'binding': name, 'type': 'NODE', 'children': [],
                'cypher': '`' + name + '`', 'nullable': True}
    aggregate = {'kind': 5, 'binding': '', 'name': 'COUNT', 'type': 'INT64',
                 'children': [node('_e')], 'cypher': 'COUNT(DISTINCT `_e`)', 'distinct': True}
    projection = {'kind': 2, 'binding': '_g', 'name': 'id', 'type': 'INT64',
                  'children': [], 'cypher': '`_g`.`id`'}
    candidate = {'id': 'partition', 'kind': 1, 'keys': ['n0'],
        'definition_key': 'partition', 'logical_definition_key': 'partition',
        'nodes': [{'binding': 'n0', 'labels': ['Partition']}, {'binding': 'n1', 'labels': ['Item']}],
        'columns': [{'kind': 8, 'structural_key': 'distinct_items', 'type': 'INT64'}],
        'storage': {'kind': 'vertex'},
        'source_query': 'MATCH (k:Partition)-[:OWNS]->(e:Item) RETURN k AS key_0,COUNT(DISTINCT e) AS value_0',
        'validation': {'semantic_proof': 'rule_checked_under_declared_contracts', 'source_binding': 'passed'}}
    enumeration, accesses, builds, rejected = native_realizations(
        {'candidates': [candidate], 'uses': []}, {'Partition': ('id', 'INT64'), 'Item': ('id', 'INT64')})
    assert not rejected, rejected
    candidate = enumeration['candidates'][0]
    use = {'scope': 'local', 'source': 'example/0/0', 'candidate_ids': [candidate['id']],
        'distinct': False, 'aliases': {'_g': 'g', '_k': 'k', '_e': 'e'},
        'group_by': [projection], 'outputs': [projection, aggregate],
        'remaining_relationships': [0], 'remaining_filters': [],
        'reads': [{'bindings': {'_k': 'n0', '_e': 'n1', '_owns': 'e0'},
                   'columns': {'distinct_items': 0}, 'optional': True, 'clause': 1,
                   'covered_relationships': [1], 'match_predicates': [], 'no_match_projections': {}}],
        'recoveries': [{'rule': 'R2partition', 'aggregate': aggregate, 'reads': [0],
                        'required_columns': ['distinct_items'], 'deduplicate_bindings': ['_g', '_k'],
                        'no_match_operand': {'kind': 0, 'nullable': True, 'cypher': 'NULL'}}],
        'query_part': {'aggregates': [aggregate], 'input_bindings': [],
            'nodes': [{'binding': '_g', 'labels': ['Cohort']}, {'binding': '_k', 'labels': ['Partition']},
                      {'binding': '_e', 'labels': ['Item']}],
            'relationships': [{'binding': '_visits', 'source': 0, 'destination': 1, 'types': ['VISITS'],
                               'directed': True, 'recursive': False},
                              {'binding': '_owns', 'source': 1, 'destination': 2, 'types': ['OWNS'],
                               'directed': True, 'recursive': False}],
            'clauses': [{'optional': False, 'nodes': [0, 1], 'relationships': [0], 'predicates': []},
                        {'optional': True, 'nodes': [1, 2], 'relationships': [1], 'predicates': []}]}}
    query = ('MATCH (g:Cohort)-[:VISITS]->(k:Partition) OPTIONAL MATCH (k)-[:OWNS]->(e:Item) '
             'RETURN g.id AS id,COUNT(DISTINCT e) AS n ORDER BY id')
    return query, use, accesses, {candidate['id']: candidate}, builds[candidate['id']]['commands']


class PartitionProofTests(unittest.TestCase):
    def test_small_exhaustive_set_model_and_both_invalid_shortcuts(self):
        checked = 0
        # Each entity is absent or owned by exactly one partition.
        for owners in itertools.product((-1, 0, 1), repeat=3):
            sets = [{e for e, owner in enumerate(owners) if owner == key} for key in range(2)]
            for visits in itertools.product(range(3), repeat=2):
                actual = set().union(*(sets[key] for key, n in enumerate(visits) if n))
                restored = sum(len(sets[key]) for key, n in enumerate(visits) if n)
                self.assertEqual(len(actual), restored)
                checked += 1
        self.assertEqual(checked, 243)
        self.assertNotEqual(len({1, 2}), 2 * len({1, 2}))  # Repeated upstream key.
        self.assertNotEqual(len({1} | {1}), len({1}) + len({1}))  # Overlapping partitions.

    def test_renderer_requires_complete_deduplication_evidence(self):
        query, use, accesses, candidates, _ = fixture()
        result = render_query(query, [use], accesses, candidates)
        self.assertEqual(result['status'], 'rewritten', result)
        self.assertIn('WITH DISTINCT `g`, `k`,', result['cypher'])
        self.assertIn('SUM(', result['cypher'])
        for retained in ([], ['_g'], ['_k'], ['_g', '_e'], ['_g', '_k', '_k']):
            broken = copy.deepcopy(use)
            broken['recoveries'][0]['deduplicate_bindings'] = retained
            self.assertEqual(render_query(query, [broken], accesses, candidates)['status'], 'unsupported')

    @unittest.skipUnless(RUNNER.is_file(), 'Build index_rewrite_fixture_runner')
    def test_native_fill_counts_disjoint_sets_once_and_preserves_empty_optional_group(self):
        query, use, accesses, candidates, build = fixture()
        rewritten = render_query(query, [use], accesses, candidates)
        self.assertEqual(rewritten['status'], 'rewritten', rewritten)
        commands = ['CREATE NODE TABLE Cohort(id INT64,PRIMARY KEY(id))',
                    'CREATE NODE TABLE Partition(id INT64,PRIMARY KEY(id))',
                    'CREATE NODE TABLE Item(id INT64,PRIMARY KEY(id))',
                    'CREATE REL TABLE VISITS(FROM Cohort TO Partition)',
                    'CREATE REL TABLE OWNS(FROM Partition TO Item)',
                    'CREATE (:Cohort {id:1}),(:Cohort {id:2}),(:Cohort {id:3})',
                    'CREATE (:Partition {id:10}),(:Partition {id:20}),(:Partition {id:30})',
                    'CREATE (:Item {id:100}),(:Item {id:101}),(:Item {id:200})']
        for group, key in ((1, 10), (1, 10), (1, 20), (1, 30), (2, 30), (2, 30)):
            commands.append(f'MATCH(g:Cohort),(k:Partition) WHERE g.id={group} AND k.id={key} CREATE(g)-[:VISITS]->(k)')
        for key, entity in ((10, 100), (10, 101), (20, 200)):
            commands.append(f'MATCH(k:Partition),(e:Item) WHERE k.id={key} AND e.id={entity} CREATE(k)-[:OWNS]->(e)')
        with tempfile.TemporaryDirectory() as directory:
            folder = Path(directory)
            source, output = folder / 'input.json', folder / 'output.json'
            source.write_text(json.dumps({'commands': commands + build, 'queries': [
                {'id': 'original', 'cypher': query}, {'id': 'rewritten', 'cypher': rewritten['cypher']}]}))
            run = subprocess.run([str(RUNNER), str(source), str(output)], capture_output=True,
                                 text=True, timeout=45, env=runner_environment())
            self.assertEqual(run.returncode, 0, run.stdout + run.stderr)
            rows = json.loads(output.read_text())['queries']
            self.assertTrue(all(row['ok'] for row in rows), rows)
            self.assertEqual(rows[0]['rows'], [[1, 3], [2, 0]])
            self.assertEqual(rows[1]['rows'], rows[0]['rows'])


if __name__ == '__main__':
    unittest.main()
