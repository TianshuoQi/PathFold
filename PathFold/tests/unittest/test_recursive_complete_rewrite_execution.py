"""Two generated recursive lookups preserve a complete parameterized request.

The automatic query comes only from the original query's bound Usage proofs.
The separately constructed manual read is a comparison target, never a seed.
"""
import copy
import json
from pathlib import Path
import subprocess
import tempfile
import unittest

from myscripts.enumerate_bi_history import cypher_tokens
from myscripts.index_candidate_refinements import assign_candidate_ids
from myscripts.index_native_materialization import native_realizations
from myscripts.index_runtime_batches import runner_environment
from myscripts.index_execution_boundaries import preserve_match_boundaries
from myscripts.rewrite_index_query import render_query

ROOT = Path(__file__).resolve().parents[2]
ENGINE = ROOT / 'build/examples/cpp/enumerate_bi_history'
RUNNER = ROOT / 'build/tests/unittest/index_rewrite_fixture_runner'


def original_query():
    text = (ROOT / 'examples/cpp/query_templates/ldbc-bi/bi17/baseline.cypher').read_text()
    return text.replace("'{}'", '$tag', 1).replace("INTERVAL('{} HOURS')", '$delta')


def generator_job():
    job = json.loads((ROOT / 'examples/cpp/query_templates/ldbc-bi/enumeration/coverage-config.json').read_text())
    job['schema'] = str(ROOT / 'tests/resources/ldbc/configs/graph-bi.yaml')
    job['limits'].update(prefixes=False, views=1)
    job['queries'] = [{'id': 'recursive-lookup', 'cypher': original_query(),
                       'parameter_types': {'tag': 'STRING', 'delta': 'INTERVAL'}}]
    return job


def root_forum_candidate(candidate):
    labels = {node['binding']: node['labels'] for node in candidate['nodes']}
    return (len(candidate['keys']) == 2 and not candidate['columns'] and
            set(labels[candidate['keys'][0]]) == {'COMMENT', 'POST'} and
            labels[candidate['keys'][1]] == ['FORUM'] and
            'REPLYOF' in candidate['source_query'] and 'CONTAINEROF' in candidate['source_query'])


def graph_commands():
    commands = [
        'CREATE NODE TABLE COMMENT(id INT64,creationDate TIMESTAMP,PRIMARY KEY(id))',
        'CREATE NODE TABLE POST(id INT64,creationDate TIMESTAMP,PRIMARY KEY(id))',
        'CREATE NODE TABLE PERSON(id INT64,PRIMARY KEY(id))',
        'CREATE NODE TABLE FORUM(id INT64,PRIMARY KEY(id))',
        'CREATE NODE TABLE TAG(id INT64,name STRING,PRIMARY KEY(id))',
        'CREATE REL TABLE HASTAG(FROM COMMENT TO TAG,FROM POST TO TAG,FROM FORUM TO TAG)',
        'CREATE REL TABLE HASCREATOR(FROM COMMENT TO PERSON,FROM POST TO PERSON)',
        'CREATE REL TABLE HASMEMBER(FROM FORUM TO PERSON)',
        'CREATE REL TABLE REPLYOF(FROM COMMENT TO COMMENT,FROM COMMENT TO POST)',
        'CREATE REL TABLE CONTAINEROF(FROM FORUM TO POST)',
        "CREATE(:TAG {id:1,name:'Music'}),(:TAG {id:2,name:'Unused'})",
        'CREATE(:FORUM {id:100}),(:FORUM {id:200})',
        'CREATE(:PERSON {id:1}),(:PERSON {id:2}),(:PERSON {id:3}),(:PERSON {id:4})',
    ]
    for label, identifier, date in [('POST', 10, '2020-01-01'), ('POST', 20, '2020-01-03'),
                                    ('COMMENT', 11, '2020-01-02'), ('COMMENT', 12, '2020-01-02'),
                                    ('COMMENT', 30, '2020-01-10'), ('COMMENT', 31, '2020-01-11'),
                                    ('COMMENT', 32, '2020-01-12'), ('COMMENT', 40, '2019-01-01')]:
        commands.append(f"CREATE(:{label} {{id:{identifier},creationDate:TIMESTAMP('{date}')}})")
    links = [('CONTAINEROF', 'FORUM', 100, 'POST', 10),
             ('CONTAINEROF', 'FORUM', 200, 'POST', 20),
             ('REPLYOF', 'COMMENT', 11, 'POST', 10),
             ('REPLYOF', 'COMMENT', 12, 'POST', 10),
             ('REPLYOF', 'COMMENT', 30, 'POST', 20),
             ('REPLYOF', 'COMMENT', 31, 'COMMENT', 30),
             ('REPLYOF', 'COMMENT', 32, 'COMMENT', 30),
             ('HASMEMBER', 'FORUM', 100, 'PERSON', 2),
             ('HASMEMBER', 'FORUM', 100, 'PERSON', 3),
             ('HASMEMBER', 'FORUM', 200, 'PERSON', 4)]
    for label, identifier, author in [('POST', 10, 1), ('COMMENT', 11, 1), ('COMMENT', 12, 4),
                                      ('COMMENT', 30, 3), ('COMMENT', 31, 2), ('COMMENT', 32, 2),
                                      ('COMMENT', 40, 1)]:
        links += [('HASCREATOR', label, identifier, 'PERSON', author),
                  ('HASTAG', label, identifier, 'TAG', 1)]
    for relation, source, a, target, b in links:
        commands.append(f'MATCH(a:{source}),(b:{target}) WHERE a.id={a} AND b.id={b} '
                        f'CREATE(a)-[:{relation}]->(b)')
    return commands


@unittest.skipUnless(ENGINE.is_file() and RUNNER.is_file(), 'Build enumeration and execution fixture runners')
class RecursiveCompleteRewriteExecutionTests(unittest.TestCase):
    def invoke(self, engine, folder, stem, job):
        ip, op = folder / (stem + '-input.json'), folder / (stem + '-output.json')
        ip.write_text(json.dumps(job))
        result = subprocess.run([str(engine), str(ip), str(op)], capture_output=True,
                                text=True, timeout=60, env=runner_environment())
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        return json.loads(op.read_text())

    def test_two_occurrences_preserve_interval_distinct_optional_and_missing_roots(self):
        with tempfile.TemporaryDirectory() as temporary:
            folder = Path(temporary)
            enumeration = assign_candidate_ids(self.invoke(ENGINE, folder, 'enumerate', generator_job()))
            native, accesses, builds, rejected = native_realizations(enumeration,
                {label: 'id' for label in ('COMMENT', 'POST', 'FORUM', 'PERSON', 'TAG')})
            candidate = next(c for c in native['candidates'] if root_forum_candidate(c))
            cid = candidate['id']
            self.assertNotIn(cid, rejected)
            self.assertFalse(any(kind == 'parameter' for kind, _ in cypher_tokens(candidate['source_query'])))
            uses = []
            for stage in (0, 1):
                use = next(copy.deepcopy(u) for u in native['uses']
                           if u['source'].endswith('/0/' + str(stage)) and u['candidate_ids'] == [cid])
                use['query_part'] = native['query_parts'][use['query_part_ref']]
                uses.append(use)
            baseline_probe = self.invoke(RUNNER, folder, 'baseline-schema',
                {'commands': graph_commands(), 'queries': [{'id': 'baseline',
                 'cypher': preserve_match_boundaries(original_query()),
                 'parameters': {'tag': 'Music', 'delta': '0 hours'},
                 'parameter_types': {'tag': 'STRING', 'delta': 'INTERVAL'}}]})['queries'][0]
            self.assertTrue(baseline_probe['ok'], baseline_probe)
            automatic = render_query(original_query(), uses, accesses, {cid: candidate},
                                     output_columns=baseline_probe['columns'])
            self.assertEqual(automatic['status'], 'rewritten', automatic)
            self.assertEqual(automatic['requires'], [cid])
            self.assertNotIn('REPLYOF*', automatic['cypher'])
            self.assertIn('$`delta`', automatic['cypher'])
            self.assertIn('OPTIONAL MATCH', automatic['cypher'])
            manual = original_query()
            for number in (1, 2):
                manual = manual.replace(
                    f'(message{number})-[:REPLYOF*0..4294967295]->(post{number}:POST)<-[:CONTAINEROF]-(forum{number}:FORUM)',
                    f'(message{number})-[:ROOT_FORUM]->(forum{number}:FORUM)')
            # forum1 is already bound in the original second occurrence.
            manual = manual.replace('(message1)-[:REPLYOF*0..4294967295]->(post1:POST)<-[:CONTAINEROF]-(forum1)',
                                    '(message1)-[:ROOT_FORUM]->(forum1)')
            # The corrected manual policy uses this same shared renderer to
            # retain the actual baseline wire names. The baseline is untouched.
            manual_restored = render_query(manual, [], {}, {}, output_columns=baseline_probe['columns'])
            self.assertEqual(manual_restored['status'], 'rewritten', manual_restored)
            manual = manual_restored['cypher']
            commands = graph_commands() + builds[cid]['commands'] + [
                'CREATE REL TABLE ROOT_POST(FROM COMMENT TO POST,FROM POST TO POST,MANY_ONE)',
                'FILL ROOT_POST() FROM (MATCH(p:POST)<-[:REPLYOF*0..4294967295]-(m:COMMENT:POST) RETURN DISTINCT m.id,p.id)',
                'CREATE REL TABLE ROOT_FORUM(FROM COMMENT TO FORUM,FROM POST TO FORUM,MANY_ONE)',
                'FILL ROOT_FORUM() FROM (MATCH(m:COMMENT:POST)-[:ROOT_POST]->(p:POST)<-[:CONTAINEROF]-(f:FORUM) RETURN DISTINCT m.id,f.id)',
            ]
            cases = [('Music', 0, [[1, 1]]), ('Music', 168, [[1, 1]]),
                     ('Music', 240, []), ('missing', 0, [])]
            queries = []
            for i, (tag, hours, _) in enumerate(cases):
                for name, text in [('baseline', original_query()), ('manual', manual), ('automatic', automatic['cypher'])]:
                    queries.append({'id': f'{i}-{name}', 'cypher': preserve_match_boundaries(text),
                                    'parameters': {'tag': tag, 'delta': f'{hours} hours'},
                                    'parameter_types': {'tag': 'STRING', 'delta': 'INTERVAL'}})
            result = self.invoke(RUNNER, folder, 'execute', {'commands': commands, 'queries': queries})
        by_id = {row['id']: row for row in result['queries']}
        for i, (_, _, expected) in enumerate(cases):
            for name in ('baseline', 'manual', 'automatic'):
                row = by_id[f'{i}-{name}']
                self.assertTrue(row['ok'], row)
                self.assertEqual(row['rows'], expected, row)
            for name in ('manual', 'automatic'):
                for field in ('columns', 'types'):
                    self.assertEqual(by_id[f'{i}-{name}'][field], by_id[f'{i}-baseline'][field])

    def test_recursive_contract_is_required_for_unique_root_lookup(self):
        job = generator_job()
        job['constraints']['recursive_paths'] = []
        with tempfile.TemporaryDirectory() as temporary:
            result = self.invoke(ENGINE, Path(temporary), 'unproved', job)
        self.assertFalse(any(root_forum_candidate(c) for c in result['candidates']))


if __name__ == '__main__':
    unittest.main()
