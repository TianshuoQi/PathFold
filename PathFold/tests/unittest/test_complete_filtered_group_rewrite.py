"""Read complete DISTINCT witness counts across WITH and OPTIONAL boundaries."""
import json
import os
from pathlib import Path
import subprocess
import tempfile
import unittest

import yaml

from myscripts.index_runtime_batches import runner_environment

ROOT = Path(__file__).resolve().parents[2]
PROBE = Path(os.environ.get('NEUG_REWRITE_PROBE', ROOT / 'build/examples/cpp/check_index_rewrites'))
RUNNER = Path(os.environ.get('NEUG_REWRITE_FIXTURE', ROOT / 'build/tests/unittest/index_rewrite_fixture_runner'))
SOURCE = ("MATCH(w:Message:Reply)-[:T]->(t:Tag),(w)-[:C]->(p:Person) "
          "WHERE w.score>5 AND t.name='chosen' RETURN t.id,p.id,count(DISTINCT w)")
PATTERN = ("(m:Message:Reply)-[:T]->(t:Tag),(m)-[:C]->(p:Person) "
           "WHERE m.score>5 AND t.name='chosen' ")
BASE = "MATCH(t:Tag {name:'chosen'}),(p:Person) "
CARRIED = (BASE + 'OPTIONAL MATCH(p)-[i:I]->(t) '
           'WITH t,p,count(DISTINCT i) AS previous ')
SCORE = CARRIED + 'WITH t,p,100*previous AS score '
TAIL = 'RETURN t.id AS tag,p.id AS person,score,count(DISTINCT m) AS n ORDER BY tag,person'


def schema():
    def prop(i, name, kind):
        data_type = {'string': {'long_text': None}} if kind == 'STRING' else {'primitive_type': kind}
        return dict(property_id=i, property_name=name, property_type=data_type)
    vertices = [dict(type_id=i, type_name=name, primary_keys=['id'], properties=[
        prop(0, 'id', 'DT_SIGNED_INT64')] + ([prop(1, 'name', 'STRING')] if name == 'Tag'
        else [prop(1, 'score', 'DT_SIGNED_INT64')] if name in ('Message', 'Reply') else []))
        for i, name in enumerate(('Tag', 'Person', 'Message', 'Reply', 'Outer'))]
    triples = [('T', 'Message', 'Tag'), ('T', 'Reply', 'Tag'),
               ('C', 'Message', 'Person'), ('C', 'Reply', 'Person'),
               ('I', 'Person', 'Tag'), ('Pair', 'Tag', 'Person')]
    edges = [dict(type_id=i, type_name=name,
        properties=([prop(0, 'v', 'DT_SIGNED_INT64')] if name == 'Pair' else []),
        vertex_type_pair_relations=[dict(source_vertex=a, destination_vertex=b,
            relation='MANY_TO_MANY') for label, a, b in triples if label == name])
        for i, name in enumerate(dict.fromkeys(t[0] for t in triples))]
    return dict(schema=dict(vertex_types=vertices, edge_types=edges))


def candidate(source=SOURCE):
    return dict(id='complete', fills=['FILL Pair() FROM (' + source + ')'], relations=['Pair'])


@unittest.skipUnless(PROBE.is_file(), 'build check_index_rewrites first')
class CompleteFilteredGroupMetadata(unittest.TestCase):
    def check(self, queries, source=SOURCE):
        with tempfile.TemporaryDirectory(prefix='neug-complete-filtered-group-') as folder:
            p = Path(folder)
            (p / 'schema.yaml').write_text(yaml.safe_dump(schema(), sort_keys=False))
            (p / 'input.json').write_text(json.dumps(dict(candidates=[candidate(source)],
                queries=[dict(id=k, cypher=v) for k, v in queries.items()])))
            proc = subprocess.run([str(PROBE), '--schema', str(p / 'schema.yaml'),
                '--input', str(p / 'input.json'), '--output', str(p / 'output.json'), '--compile-only'],
                env=runner_environment(implicit_rewrite=True), capture_output=True, text=True, timeout=60)
            self.assertEqual(proc.returncode, 0, proc.stderr)
            report = json.loads((p / 'output.json').read_text())
            self.assertTrue(report['candidates'][0]['registered'], report)
            for row in report['queries']:
                self.assertTrue(row['planned'], row)
                self.assertEqual(row['columns'], row['baseline_columns'])
            return report['queries']

    def test_complete_group_accepts_carried_aggregates_and_scalar_finalizers(self):
        queries = {'mandatory-count': CARRIED + 'MATCH ' + PATTERN +
            'RETURN t.id,p.id,previous,count(DISTINCT m) AS n',
            'mandatory-score': SCORE + 'MATCH ' + PATTERN + TAIL,
            'optional-count': CARRIED + 'OPTIONAL MATCH ' + PATTERN +
            'RETURN t.id,p.id,previous,count(DISTINCT m) AS n',
            'optional-score': SCORE + 'OPTIONAL MATCH ' + PATTERN + TAIL}
        for row in self.check(queries):
            self.assertTrue(row['automatic_rewrite_success'], row)
            self.assertIn('v', {r.get('property') for r in row['introduced_reads']})

    def test_optional_full_count_retains_two_keys_and_duplicate_outer_rows(self):
        prefix = "MATCH(o:Outer),(t:Tag {name:'chosen'}),(p:Person) WITH o,t,p "
        query = prefix + 'OPTIONAL MATCH ' + PATTERN + 'RETURN t.id,p.id,count(DISTINCT m) AS n'
        self.assertTrue(self.check({'repeated': query})[0]['automatic_rewrite_success'])

    def test_incomplete_groups_and_hidden_witness_observers_are_rejected(self):
        queries = {
            'missing-key': BASE + 'OPTIONAL MATCH ' + PATTERN + 'RETURN p.id,count(DISTINCT m) AS n',
            'extra-filter': BASE + 'OPTIONAL MATCH ' + PATTERN.replace('m.score>5', 'm.score>6') +
                'RETURN t.id,p.id,count(DISTINCT m) AS n',
            'extra-hidden-filter': BASE + 'OPTIONAL MATCH ' + PATTERN +
                'AND m.id>10 RETURN t.id,p.id,count(DISTINCT m) AS n',
            'hidden-group': BASE + 'OPTIONAL MATCH ' + PATTERN +
                'RETURN t.id,p.id,m.id,count(DISTINCT m) AS n',
            'bag-observer': BASE + 'OPTIONAL MATCH ' + PATTERN +
                'RETURN t.id,p.id,count(DISTINCT m) AS n,count(*) AS rows',
            'prebound-witness': 'MATCH(m:Message:Reply) WITH m ' + BASE +
                'OPTIONAL MATCH ' + PATTERN + 'RETURN t.id,p.id,count(DISTINCT m) AS n',
        }
        for row in self.check(queries):
            self.assertFalse(row['automatic_rewrite_success'], row)

    def test_optional_retained_key_count_cannot_use_zero_for_missing_source(self):
        source = SOURCE.replace('count(DISTINCT w)', 'count(DISTINCT t)')
        query = BASE + 'OPTIONAL MATCH ' + PATTERN + 'RETURN t.id,p.id,count(DISTINCT t) AS n'
        self.assertFalse(self.check({'retained': query}, source)[0]['automatic_rewrite_success'])


def graph():
    commands = ['CREATE NODE TABLE Tag(id INT64,name STRING,PRIMARY KEY(id))',
        'CREATE NODE TABLE Person(id INT64 PRIMARY KEY)',
        'CREATE NODE TABLE Message(id INT64,score INT64,PRIMARY KEY(id))',
        'CREATE NODE TABLE Reply(id INT64,score INT64,PRIMARY KEY(id))',
        'CREATE NODE TABLE Outer(id INT64 PRIMARY KEY)',
        'CREATE REL TABLE T(FROM Message TO Tag,FROM Reply TO Tag)',
        'CREATE REL TABLE C(FROM Message TO Person,FROM Reply TO Person)',
        'CREATE REL TABLE I(FROM Person TO Tag)',
        "CREATE(:Tag{id:1,name:'chosen'}),(:Tag{id:2,name:'other'}),(:Tag{id:3,name:'chosen'})",
        'CREATE(:Person{id:1}),(:Person{id:2}),(:Person{id:3}),(:Outer{id:1}),(:Outer{id:2})',
        'CREATE(:Message{id:10,score:10}),(:Message{id:11,score:5}),(:Message{id:12,score:10})',
        'CREATE(:Reply{id:10,score:10}),(:Reply{id:11,score:20})']
    for label, key, tag, person, repeats in [('Message',10,1,1,2), ('Reply',10,1,1,1),
            ('Message',11,1,1,1), ('Message',12,1,2,1), ('Reply',11,2,1,1)]:
        for _ in range(repeats):
            commands += [f'MATCH(m:{label}),(t:Tag) WHERE m.id={key} AND t.id={tag} CREATE(m)-[:T]->(t)',
                f'MATCH(m:{label}),(p:Person) WHERE m.id={key} AND p.id={person} CREATE(m)-[:C]->(p)']
    for person in (1,1,2):
        commands.append(f'MATCH(p:Person),(t:Tag) WHERE p.id={person} AND t.id=1 CREATE(p)-[:I]->(t)')
    return commands


@unittest.skipUnless(RUNNER.is_file(), 'build index_rewrite_fixture_runner first')
class CompleteFilteredGroupExecution(unittest.TestCase):
    def execute(self, commands, queries, implicit):
        with tempfile.TemporaryDirectory(prefix='neug-complete-filtered-rows-') as folder:
            p = Path(folder)
            (p / 'input.json').write_text(json.dumps(dict(commands=commands,
                queries=[dict(id=k, cypher=v) for k,v in queries.items()])))
            proc = subprocess.run([str(RUNNER), str(p / 'input.json'), str(p / 'output.json')],
                env=runner_environment(implicit_rewrite=implicit), capture_output=True, text=True, timeout=60)
            self.assertEqual(proc.returncode, 0, proc.stderr)
            results = json.loads((p / 'output.json').read_text())['queries']
            self.assertTrue(all(r['ok'] for r in results), results)
            return {r['id']: r for r in results}

    def test_real_counts_preserve_parallel_paths_equal_typed_ids_and_missing_groups(self):
        queries = {'mandatory': SCORE + 'MATCH ' + PATTERN + TAIL,
            'optional': SCORE + 'OPTIONAL MATCH ' + PATTERN + TAIL,
            'duplicate-outer': "MATCH(o:Outer),(t:Tag {name:'chosen'}),(p:Person) WITH o,t,p " +
                'OPTIONAL MATCH ' + PATTERN + 'RETURN t.id AS tag,p.id AS person,count(DISTINCT m) AS n ORDER BY tag,person',
            'empty-input': (SCORE + 'OPTIONAL MATCH ' + PATTERN + TAIL).replace("name:'chosen'", "name:'absent'")}
        baseline = self.execute(graph(), queries, False)
        actual = self.execute(graph() + ['CREATE REL TABLE Pair(FROM Tag TO Person,v INT64)'] +
                              candidate()['fills'], queries, True)
        self.assertEqual(baseline, actual)
        self.assertEqual(actual['mandatory']['rows'], [[1,1,200,2],[1,2,100,1]])
        self.assertEqual(actual['optional']['rows'],
            [[1,1,200,2],[1,2,100,1],[1,3,0,0],[3,1,0,0],[3,2,0,0],[3,3,0,0]])
        self.assertEqual(actual['duplicate-outer']['rows'],
            [[1,1,2],[1,2,1],[1,3,0],[3,1,0],[3,2,0],[3,3,0]])
        self.assertEqual(actual['empty-input']['rows'], [])


if __name__ == '__main__':
    unittest.main()
