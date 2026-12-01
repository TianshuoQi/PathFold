"""Automatic label carriers with partial online COUNT fallback on real graphs."""
import copy
import hashlib
import json
import os
from pathlib import Path
import subprocess
import tempfile
import unittest

from myscripts.index_candidate_partitions import enrich_label_partitions
from myscripts.index_native_materialization import native_realizations
from myscripts.index_runtime_batches import runner_environment
from myscripts.index_runtime_workload import bind_query_parameters
from myscripts.rewrite_index_query import render_query


ROOT = Path(__file__).resolve().parents[2]
ENGINE = Path(os.environ.get('NEUG_ENUMERATION_ENGINE', ROOT / 'build/examples/cpp/enumerate_bi_history'))
RUNNER = ROOT / 'build/tests/unittest/index_rewrite_fixture_runner'
QUERY = ('MATCH(tag:TAG {name:$tag})<-[:HASTAG]-(message:COMMENT:POST)-[:HASCREATOR]->(person:PERSON) '
         'OPTIONAL MATCH(message)<-[:LIKES]-(liker:PERSON) '
         'WITH person,message,count(liker) AS likeCount '
         'OPTIONAL MATCH(message)<-[:REPLYOF]-(reply:COMMENT) '
         'WITH person,message,likeCount,count(reply) AS replyCount '
         'RETURN label(message) AS kind,message.id AS id,likeCount,replyCount ORDER BY kind,id')
NULL_QUERY = ('MATCH(person:PERSON) OPTIONAL MATCH(message:COMMENT:POST)-[:HASCREATOR]->(person) '
              'WITH person,message OPTIONAL MATCH(message)<-[:LIKES]-(liker:PERSON) '
              'RETURN person.id AS id,count(liker) AS n ORDER BY id')
EMPTY_QUERY = ('MATCH(tag:TAG {name:$tag})<-[:HASTAG]-(message:COMMENT:POST) '
               'OPTIONAL MATCH(message)<-[:LIKES]-(liker:PERSON) RETURN count(liker) AS n')


def schema():
    return ['CREATE NODE TABLE PERSON(id INT64,PRIMARY KEY(id))',
            'CREATE NODE TABLE POST(id INT64,PRIMARY KEY(id))',
            'CREATE NODE TABLE COMMENT(id INT64,PRIMARY KEY(id))',
            'CREATE NODE TABLE FORUM(id INT64,PRIMARY KEY(id))',
            'CREATE NODE TABLE TAG(id INT64,name STRING,PRIMARY KEY(id))',
            'CREATE REL TABLE HASTAG(FROM POST TO TAG,FROM COMMENT TO TAG,FROM FORUM TO TAG)',
            'CREATE REL TABLE HASCREATOR(FROM POST TO PERSON,FROM COMMENT TO PERSON)',
            'CREATE REL TABLE LIKES(FROM PERSON TO POST,FROM PERSON TO COMMENT)',
            'CREATE REL TABLE REPLYOF(FROM COMMENT TO POST,FROM COMMENT TO COMMENT)']


def data():
    commands = ['CREATE(:PERSON {id:1}),(:PERSON {id:2}),(:PERSON {id:3}),(:PERSON {id:4})',
                'CREATE(:POST {id:10}),(:POST {id:11}),(:COMMENT {id:10}),(:COMMENT {id:11}),(:COMMENT {id:20}),(:COMMENT {id:21})',
                "CREATE(:TAG {id:1,name:'chosen'}),(:TAG {id:2,name:'other'})"]
    relations = [('POST', 10, 'HASCREATOR', 'PERSON', 1), ('COMMENT', 10, 'HASCREATOR', 'PERSON', 1),
                 ('POST', 11, 'HASCREATOR', 'PERSON', 2), ('COMMENT', 11, 'HASCREATOR', 'PERSON', 2),
                 ('PERSON', 2, 'LIKES', 'POST', 10), ('PERSON', 3, 'LIKES', 'POST', 10),
                 ('PERSON', 2, 'LIKES', 'COMMENT', 10),
                 ('COMMENT', 20, 'REPLYOF', 'POST', 10), ('COMMENT', 21, 'REPLYOF', 'POST', 10),
                 ('COMMENT', 20, 'REPLYOF', 'COMMENT', 10)]
    # Parallel edges produce repeated upstream rows. Equal numeric IDs belong
    # to different vertex tables and must not collapse into one partition.
    for label in ('POST', 'COMMENT'):
        relations.extend([(label, 10, 'HASTAG', 'TAG', 1), (label, 10, 'HASTAG', 'TAG', 1),
                          (label, 11, 'HASTAG', 'TAG', 1), (label, 10, 'HASTAG', 'TAG', 2)])
    for sl, source, rel, dl, destination in relations:
        commands.append(f'MATCH(a:{sl}),(b:{dl}) WHERE a.id={source} AND b.id={destination} CREATE(a)-[:{rel}]->(b)')
    return commands


def execute(commands, queries):
    with tempfile.TemporaryDirectory() as directory:
        folder = Path(directory)
        source, output = folder / 'in.json', folder / 'out.json'
        source.write_text(json.dumps({'commands': commands, 'queries': queries}))
        run = subprocess.run([str(RUNNER), str(source), str(output)], capture_output=True,
                             text=True, timeout=45, env=runner_environment())
        if run.returncode:
            raise AssertionError(run.stdout + run.stderr)
        rows = json.loads(output.read_text())['queries']
        if not all(row['ok'] for row in rows):
            raise AssertionError(rows)
        return {row['id']: row for row in rows}


@unittest.skipUnless(ENGINE.is_file() and RUNNER.is_file(), 'Build enumeration and fixture runners')
class LabelPartitionTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        job = json.loads((ROOT / 'examples/cpp/query_templates/ldbc-bi/enumeration/coverage-config.json').read_text())
        job['schema'] = str(ROOT / 'tests/resources/ldbc/configs/graph-bi.yaml')
        job['limits']['prefixes'] = False
        job['queries'] = [{'id': name, 'cypher': text, 'parameter_types': types}
                          for name, text, types in [('counts', QUERY, {'tag': 'STRING'}),
                                                    ('nullable', NULL_QUERY, {}),
                                                    ('empty', EMPTY_QUERY, {'tag': 'STRING'})]]
        with tempfile.TemporaryDirectory() as directory:
            folder = Path(directory)
            source, output = folder / 'in.json', folder / 'out.json'
            source.write_text(json.dumps(job))
            run = subprocess.run([str(ENGINE), str(source), str(output)], capture_output=True,
                                 text=True, timeout=45)
            if run.returncode:
                raise AssertionError(run.stdout + run.stderr)
            cls.original = json.loads(output.read_text())
        ids = {c['definition_key']: 'I-' + hashlib.sha256(c['definition_key'].encode()).hexdigest()[:16]
               for c in cls.original['candidates']}
        for candidate in cls.original['candidates']:
            candidate['id'] = ids[candidate['definition_key']]
        for use in cls.original['uses']:
            use['candidate_ids'] = [ids[key] for key in use['definitions']]
        cls.enriched = enrich_label_partitions(cls.original)

    def test_derivation_is_independent_stable_and_pending_actual_binding(self):
        before = copy.deepcopy(self.original)
        again = enrich_label_partitions(self.original)
        self.assertEqual(self.original, before)
        self.assertEqual(self.enriched, again)
        additions = [c for c in again['candidates'] if c.get('label_partition')]
        self.assertEqual(len(additions), 4)
        self.assertEqual({c['id'] for c in self.original['candidates']},
                         {c['id'] for c in again['candidates'] if not c.get('label_partition')})
        for candidate in additions:
            self.assertEqual(candidate['validation']['source_binding'], 'pending')
            self.assertNotIn('$', candidate['source_query'])
            self.assertEqual(candidate['id'], 'I-' + hashlib.sha256(candidate['definition_key'].encode()).hexdigest()[:16])
            self.assertEqual(candidate['storage']['source_labels'], [candidate['label_partition']['label']])
        self.assertEqual(enrich_label_partitions(again), again)

    def test_runtime_filters_in_a_definition_are_never_partitioned(self):
        changed = copy.deepcopy(self.original)
        for candidate in changed['candidates']:
            candidate['source_query'] += ' /* $literal is harmless */ '
            candidate['source_query'] = candidate['source_query'].replace('COUNT(*)', 'COUNT($runtime)')
        self.assertFalse(any(c.get('label_partition') for c in enrich_label_partitions(changed)['candidates']))

    def test_selected_labels_use_native_counts_and_uncovered_labels_stay_online(self):
        narrowed = copy.deepcopy(self.enriched)
        narrowed['candidates'] = [c for c in narrowed['candidates'] if c.get('label_partition')]
        narrowed['uses'] = [u for u in narrowed['uses'] if u.get('label_partition')]
        native, accesses, builds, rejected = native_realizations(narrowed, {'POST': 'id', 'COMMENT': 'id', 'PERSON': 'id'})
        self.assertFalse(rejected)
        candidates = {c['id']: c for c in native['candidates']}
        pending = render_query(QUERY, [u for u in native['uses'] if u['source'].startswith('counts/')][:1], accesses, candidates)
        self.assertEqual(pending['status'], 'unsupported')
        # Actually bind each source and execute every FILL on a separate empty
        # graph before admitting its derived source as binding-passed.
        commands = schema()
        for build in builds.values():
            commands.extend(build['commands'])
        execute(commands, [{'id': c['id'], 'cypher': c['source_query']} for c in candidates.values()])
        for candidate in candidates.values():
            candidate['validation']['source_binding'] = 'passed'
        for labels in (['COMMENT'], ['POST'], ['COMMENT', 'POST']):
            with self.subTest(labels=labels):
                selected_uses = [u for u in native['uses'] if u['label_partition']['covered_labels'] == labels]
                selected_ids = {cid for use in selected_uses for cid in use['candidate_ids']}
                commands = schema() + data()
                for cid in sorted(selected_ids):
                    commands.extend(builds[cid]['commands'])
                jobs = []
                for owner, query, types, values in [('counts', QUERY, {'tag': 'STRING'}, ['chosen', 'other', 'absent']),
                                                   ('nullable', NULL_QUERY, {}, [None]),
                                                   ('empty', EMPTY_QUERY, {'tag': 'STRING'}, ['chosen', 'absent'])]:
                    choices = [u for u in selected_uses if u['source'].startswith(owner + '/')]
                    self.assertTrue(choices, owner)
                    rewritten = render_query(query, choices, accesses, candidates)
                    self.assertEqual(rewritten['status'], 'rewritten', rewritten)
                    if owner == 'counts':
                        self.assertEqual(rewritten['cypher'].count('OPTIONAL MATCH'), 0 if len(labels) == 2 else 2)
                        if len(labels) == 1:
                            self.assertIn('WHERE (NOT (label(', rewritten['cypher'])
                    for value in values:
                        params = {'tag': value} if types else {}
                        for arm, cypher in [('baseline', query), ('indexed', rewritten['cypher'])]:
                            jobs.append({'id': f'{owner}/{value}/{arm}', 'cypher': bind_query_parameters(cypher, {'parameter_types': types}, params)})
                rows = execute(commands, jobs)
                for name in rows:
                    if name.endswith('/baseline'):
                        self.assertEqual(rows[name]['rows'], rows[name.replace('/baseline', '/indexed')]['rows'], name)
                self.assertEqual(rows['counts/chosen/baseline']['rows'],
                                 [['COMMENT', 10, 2, 1], ['COMMENT', 11, 0, 0], ['POST', 10, 4, 2], ['POST', 11, 0, 0]])
                self.assertEqual(rows['counts/absent/baseline']['rows'], [])
                self.assertEqual(rows['empty/absent/baseline']['rows'], [[0]])
                self.assertEqual(rows['nullable/None/baseline']['rows'], [[1, 3], [2, 0], [3, 0], [4, 0]])


if __name__ == '__main__':
    unittest.main()
