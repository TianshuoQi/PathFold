"""Native endpoint partitions retain typed identities and complete bag groups."""
import copy
import json
from pathlib import Path
import subprocess
import tempfile
import unittest

from myscripts.export_index_fill_document import render_candidate
from myscripts.index_native_materialization import native_realizations
from myscripts.index_native_typed_branches import partition_source_graph_keys
from myscripts.index_runtime_batches import runner_environment


ROOT = Path(__file__).resolve().parents[2]
RUNNER = ROOT / 'build/tests/unittest/index_rewrite_fixture_runner'
PRIMARY = dict(PERSON='id', COMMENT='id', POST='id')


def candidate(*, distinct=False, staged=False):
    source = 'MATCH (m:COMMENT:POST)-[e:AUTHOR]->(p:PERSON)\n'
    if staged:
        source += ('WITH p AS owner, m AS message, COUNT(*) AS n\n'
                   'WITH owner AS p2, message AS m2, n AS amount\n'
                   'RETURN p2 AS key_0, m2 AS key_1, amount AS value_0')
    elif distinct:
        source += 'RETURN DISTINCT p AS key_0, m AS key_1, m.text AS value_0'
    else:
        source += 'RETURN p AS key_0, m AS key_1, COUNT(*) AS value_0'
    return dict(id='I-typed', kind=1 if not distinct else 0,
        definition_key='typed-source', logical_definition_key='typed-source',
        keys=['p', 'm'], nodes=[dict(binding='p', labels=['PERSON']),
                               dict(binding='m', labels=['COMMENT', 'POST'])],
        columns=[dict(kind=0 if distinct else 1, type='STRING' if distinct else 'INT64')],
        predicates=[], source_query=source, storage=dict(kind='derived_edge', unique_key=True),
        validation=dict(source_binding='passed'))


class NativeTypedBranchTests(unittest.TestCase):
    def test_alias_chain_keeps_graph_keys_before_aggregation_and_primary_ids(self):
        original = candidate(staged=True)
        before = copy.deepcopy(original)
        branches = render_candidate(original, PRIMARY)
        self.assertEqual(original, before)
        self.assertEqual(len(branches), 2)
        for branch in branches:
            label = branch['labels'][1]
            fill = branch['fill']
            self.assertIn('(m:`' + label + '`)-[e:AUTHOR]', fill)
            self.assertIn('WITH p AS owner, m AS message, COUNT(*) AS n', fill)
            self.assertIn('WITH owner AS p2, message AS m2, n AS amount', fill)
            self.assertNotIn('label(`key_1`)', fill)
            self.assertIn('RETURN p2.`id`, m2.`id`, amount', fill)
            proof = branch['typed_partition']
            self.assertFalse(proof['numeric_primary_keys_used_for_partition'])
            key_proof = next(k for k in proof['keys'] if k['label'] == label)
            self.assertEqual([p['binding'] for p in key_proof['lineage']],
                             ['m2', 'message', 'm'])

    def test_distinct_partition_keeps_graph_identity_and_literal_text(self):
        c = candidate(distinct=True)
        c['source_query'] = c['source_query'].replace('\nRETURN',
            " WHERE m.text <> '(m:COMMENT:POST)'\nRETURN")
        for branch in render_candidate(c, PRIMARY):
            fill = branch['fill']
            self.assertIn("m.text <> '(m:COMMENT:POST)'", fill)
            self.assertIn('RETURN DISTINCT p.`id`, m.`id`, m.text', fill)
            self.assertEqual(fill.count('DISTINCT'), 1)

    def test_shadowed_name_in_earlier_scope_is_not_restricted(self):
        source = ('MATCH (m:COMMENT:POST) WITH COUNT(*) AS total\n'
                  'MATCH (m:COMMENT:POST)-[:AUTHOR]->(p:PERSON)\n'
                  'RETURN p AS key_0,m AS key_1,total AS value_0')
        result, proof = partition_source_graph_keys(source, ['p', 'm'],
            [['PERSON'], ['COMMENT', 'POST']], ['PERSON', 'COMMENT'])
        self.assertIn('MATCH (m:COMMENT:POST) WITH COUNT(*) AS total', result)
        self.assertIn('MATCH (m:`COMMENT`)-[:AUTHOR]', result)
        self.assertTrue(all(len(key['lineage']) == 1 for key in proof['keys']))

    def test_single_label_optional_endpoint_cannot_lose_final_null_filter(self):
        source = ('MATCH (m:COMMENT:POST) OPTIONAL MATCH (m)-[:AUTHOR]->(p:PERSON) '
                  'RETURN p AS key_0,m AS key_1,COUNT(*) AS value_0')
        with self.assertRaisesRegex(ValueError, 'required MATCH'):
            partition_source_graph_keys(source, ['p', 'm'],
                [['PERSON'], ['COMMENT', 'POST']], ['PERSON', 'COMMENT'])

    def test_unsupported_identity_and_global_limits_fail_visibly(self):
        cases = [
            ('MATCH (m:COMMENT:POST) WITH collect(m) AS ms '
             'WITH ms[0] AS m RETURN m AS key_0,1 AS value_0', 'identity'),
            ('MATCH (m:COMMENT:POST) WITH m LIMIT 1 '
             'RETURN m AS key_0,1 AS value_0', 'SKIP or LIMIT'),
            ('MATCH (m:COMMENT:POST) WITH m SKIP 1 '
             'RETURN m AS key_0,1 AS value_0', 'SKIP or LIMIT'),
            ('OPTIONAL MATCH (m:COMMENT:POST) RETURN m AS key_0,1 AS value_0',
             'required MATCH'),
        ]
        for source, error in cases:
            with self.subTest(source=source), self.assertRaisesRegex(ValueError, error):
                partition_source_graph_keys(source, ['m'], [['COMMENT', 'POST']], ['COMMENT'])
        c = candidate(staged=True)
        c['source_query'] = c['source_query'].replace(
            'message AS m2', 'head(collect(message)) AS m2')
        original = dict(candidates=[c], uses=[])
        native, accesses, builds, rejected = native_realizations(original, PRIMARY)
        self.assertEqual(len(native['candidates']), 1)
        self.assertEqual(len(rejected), 1)
        self.assertFalse(accesses)
        self.assertFalse(builds)

    def test_property_free_recursive_identity_partitions_its_keyed_source(self):
        c = candidate()
        c.update(kind=4, columns=[], source_query=(
            'MATCH (m:COMMENT:POST)-[:REPLYOF*0..]->(p:PERSON) '
            'RETURN DISTINCT p AS key_0,m AS key_1'))
        for branch in render_candidate(c, PRIMARY):
            self.assertTrue(branch['typed_partition']['preserves_complete_groups_distinct_and_bag'])
            self.assertEqual(branch['endpoint_encoding'], 'primary_keys')


@unittest.skipUnless(RUNNER.is_file(), 'Build index_rewrite_fixture_runner')
class NativeTypedBranchExecutionTests(unittest.TestCase):
    def test_shared_numeric_ids_parallel_bag_grouping_and_distinct_values(self):
        commands = [
            'CREATE NODE TABLE PERSON(id INT64, PRIMARY KEY(id))',
            'CREATE NODE TABLE COMMENT(id INT64,text STRING,PRIMARY KEY(id))',
            'CREATE NODE TABLE POST(id INT64,text STRING,PRIMARY KEY(id))',
            'CREATE REL TABLE AUTHOR(FROM COMMENT TO PERSON,FROM POST TO PERSON)',
            "CREATE (:PERSON {id:7}),(:COMMENT {id:1,text:'comment'}),(:POST {id:1,text:'post'})",
            'MATCH (m:COMMENT),(p:PERSON) CREATE (m)-[:AUTHOR]->(p)',
            'MATCH (m:COMMENT),(p:PERSON) CREATE (m)-[:AUTHOR]->(p)',
            'MATCH (m:POST),(p:PERSON) CREATE (m)-[:AUTHOR]->(p)',
        ]
        queries, expected = [], {}
        for mode in ('count', 'staged', 'distinct'):
            c = candidate(distinct=mode == 'distinct', staged=mode == 'staged')
            c['id'] += '-' + mode
            branches = render_candidate(c, PRIMARY)
            for branch in branches:
                commands.extend(branch['ddl'] + [branch['fill']])
                label, prop = branch['labels'][1], branch['value_columns'][0]
                name = mode + '-' + label
                query = ('MATCH (p:PERSON)-[v:`' + branch['target'] + '`]->(m:' + label + ') '
                         'RETURN p.id,m.id,v.`' + prop + '`')
                queries.append(dict(id=name, cypher=query))
                expected[name] = [[7, 1, label.lower() if mode == 'distinct' else
                                   (2 if label == 'COMMENT' else 1)]]
        with tempfile.TemporaryDirectory(prefix='pathfold-typed-branches-') as directory:
            folder = Path(directory)
            ip, op = folder / 'input.json', folder / 'output.json'
            ip.write_text(json.dumps(dict(commands=commands, queries=queries)))
            process = subprocess.run([str(RUNNER), str(ip), str(op)], capture_output=True,
                                     text=True, timeout=45, env=runner_environment())
            self.assertEqual(process.returncode, 0, process.stdout + process.stderr)
            rows = json.loads(op.read_text())['queries']
            self.assertEqual(len(rows), len(expected))
            for row in rows:
                self.assertTrue(row['ok'], row)
                self.assertEqual(row['rows'], expected[row['id']], row['id'])


if __name__ == '__main__':
    unittest.main()
