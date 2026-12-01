"""Bound enumeration, native FILL and runtime-parameter reads of DISTINCT sets."""
import hashlib
import json
import os
from pathlib import Path
import subprocess
import tempfile
import unittest

from myscripts.index_native_materialization import native_realizations
from myscripts.index_runtime_batches import runner_environment
from myscripts.index_runtime_workload import bind_query_parameters
from myscripts.rewrite_index_query import render_query


ROOT = Path(__file__).resolve().parents[2]
ENGINE = Path(os.environ.get('NEUG_ENUMERATION_ENGINE', ROOT / 'build/examples/cpp/enumerate_bi_history'))
RUNNER = ROOT / 'build/tests/unittest/index_rewrite_fixture_runner'
BI6 = ('MATCH (tag:TAG {name:$tag})<-[:HASTAG]-(message1:COMMENT:POST)-[:HASCREATOR]->(person1:PERSON) '
       'OPTIONAL MATCH (message1)<-[:LIKES]-(person2:PERSON) '
       'OPTIONAL MATCH (person2)<-[:HASCREATOR]-(message2:COMMENT:POST)<-[like:LIKES]-(person3:PERSON) '
       'RETURN person1.id AS personId,count(DISTINCT like) AS authorityScore ORDER BY personId')


@unittest.skipUnless(ENGINE.is_file(), 'Build enumerate_bi_history')
class BoundPartitionTests(unittest.TestCase):
    def enumerate(self, query, parameter_types):
        job = json.loads((ROOT / 'examples/cpp/query_templates/ldbc-bi/enumeration/coverage-config.json').read_text())
        job['schema'] = str(ROOT / 'tests/resources/ldbc/configs/graph-bi.yaml')
        job['limits']['prefixes'] = False
        job['constraints']['relationships'].append({
            'types': ['HASCREATOR_COMMENT_PERSON', 'HASCREATOR_POST_PERSON'],
            'at_most_one_outgoing': True})
        job['queries'] = [{'id': 'example', 'cypher': query, 'parameter_types': parameter_types}]
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory)
            source, output = path / 'in.json', path / 'out.json'
            source.write_text(json.dumps(job))
            result = subprocess.run([str(ENGINE), str(source), str(output)], capture_output=True,
                                    text=True, timeout=30)
            self.assertEqual(result.returncode, 0, result.stderr)
            enumeration = json.loads(output.read_text())
            # Native realization uses the same declared constraints as enumeration.
            enumeration['input'] = job
        # The production CLI adds stable physical IDs to the raw engine JSON.
        ids = {candidate['definition_key']: 'I-' + hashlib.sha256(
            candidate['definition_key'].encode()).hexdigest()[:16]
            for candidate in enumeration['candidates']}
        for candidate in enumeration['candidates']:
            candidate['id'] = ids[candidate['definition_key']]
        for use in enumeration['uses']:
            use['candidate_ids'] = [ids[key] for key in use['definitions']]
            use['query_part'] = enumeration['query_parts'][use.get('query_part_ref', use['source'])]
        return enumeration

    def test_three_manual_summary_shapes_follow_from_bound_queries(self):
        cases = [
            ('MATCH(f:FORUM)-[:CONTAINEROF]->(:POST)<-[:REPLYOF*0..]-(m:COMMENT:POST)'
             '-[:HASTAG]->(:TAG)-[:HASTYPE]->(tc:TAGCLASS {name:$class}) '
             'RETURN f.id AS forumId,count(DISTINCT m) AS n', {'class': 'STRING'}, 'R2distinct'),
            ('MATCH(f:FORUM)-[:HASMEMBER]->(p:PERSON) OPTIONAL MATCH '
             '(f)-[:CONTAINEROF]->(:POST)<-[:REPLYOF*0..]-(m:COMMENT:POST)-[:HASCREATOR]->(p) '
             'RETURN p.id AS personId,count(DISTINCT m) AS n', {}, 'R2partition'),
            (BI6, {'tag': 'STRING'}, 'R2partition')]
        for query, types, rule in cases:
            with self.subTest(rule=rule, query=query):
                enumeration = self.enumerate(query, types)
                native, accesses, _, rejected = native_realizations(enumeration,
                    {label: 'id' for label in ('PERSON', 'PLACE', 'FORUM', 'COMMENT', 'POST', 'TAG', 'TAGCLASS')})
                candidates = {candidate['id']: candidate for candidate in native['candidates']}
                logical = [use for use in enumeration['uses']
                           if any(r['rule'] == rule for r in use['recoveries'])]
                self.assertTrue(logical, enumeration['coverage'])
                logical_ids = {tuple(use['candidate_ids']) for use in logical}
                uses = [use for use in native['uses']
                        if tuple(candidates[cid]['enumerated_candidate_id']
                                 for cid in use['candidate_ids']) in logical_ids
                        and (any(r['rule'] == rule for r in use['recoveries']) or
                             (rule == 'R2distinct' and use.get('native_recursive_path_cut', {}).get(
                                 'identity') == 'typed_original_counted_node'))]
                # A physical endpoint set keeps the counted node for the
                # final COUNT DISTINCT, including after the tag-class filter.
                self.assertTrue(uses, rejected)
                rendered = [render_query(query, [use], accesses, candidates) for use in uses]
                self.assertTrue(any(row['status'] == 'rewritten' for row in rendered), rendered)
                self.assertTrue(all('$' not in candidate['source_query'] for candidate in candidates.values()))

    @unittest.skipUnless(RUNNER.is_file(), 'Build index_rewrite_fixture_runner')
    def test_top_forum_alias_keeps_the_limit_and_does_not_rematch_all_forums(self):
        query = ('MATCH(forum:FORUM) WITH forum ORDER BY forum.id LIMIT 1 '
                 'WITH forum AS firstForum WITH firstForum AS topForum '
                 'MATCH(topForum)-[:HASMEMBER]->(person:PERSON) '
                 'OPTIONAL MATCH(topForum)-[:CONTAINEROF]->(:POST)'
                 '<-[:REPLYOF*0..]-(message:COMMENT:POST)-[:HASCREATOR]->(person) '
                 'RETURN person.id AS personId,count(DISTINCT message) AS n ORDER BY personId')
        enumeration = self.enumerate(query, {})
        native, accesses, builds, _ = native_realizations(enumeration,
            {label: 'id' for label in ('PERSON', 'PLACE', 'FORUM', 'COMMENT', 'POST', 'TAG', 'TAGCLASS')})
        candidates = {candidate['id']: candidate for candidate in native['candidates']}
        use = next(use for use in native['uses'] if any(r['rule'] == 'R2partition' for r in use['recoveries']))
        rewritten = render_query(query, [use], accesses, candidates)
        self.assertEqual(rewritten['status'], 'rewritten', rewritten)
        self.assertIn('MATCH (`topForum`:', rewritten['cypher'])
        commands = ['CREATE NODE TABLE FORUM(id INT64,PRIMARY KEY(id))',
                    'CREATE NODE TABLE PERSON(id INT64,PRIMARY KEY(id))',
                    'CREATE NODE TABLE POST(id INT64,PRIMARY KEY(id))',
                    'CREATE NODE TABLE COMMENT(id INT64,PRIMARY KEY(id))',
                    'CREATE REL TABLE HASMEMBER(FROM FORUM TO PERSON)',
                    'CREATE REL TABLE CONTAINEROF(FROM FORUM TO POST)',
                    'CREATE REL TABLE HASCREATOR(FROM POST TO PERSON,FROM COMMENT TO PERSON)',
                    'CREATE REL TABLE REPLYOF(FROM COMMENT TO POST,FROM COMMENT TO COMMENT)',
                    'CREATE(:FORUM {id:1}),(:FORUM {id:2}),(:PERSON {id:1}),(:PERSON {id:2})',
                    'CREATE(:POST {id:10}),(:POST {id:20}),(:POST {id:21}),(:COMMENT {id:30})',
                    'MATCH(f:FORUM),(p:PERSON) WHERE f.id=1 OR p.id=1 CREATE(f)-[:HASMEMBER]->(p)',
                    'MATCH(f:FORUM),(p:POST) WHERE (f.id=1 AND p.id=10) OR (f.id=2 AND p.id>=20) CREATE(f)-[:CONTAINEROF]->(p)',
                    'MATCH(m:POST),(p:PERSON) WHERE p.id=1 CREATE(m)-[:HASCREATOR]->(p)',
                    'MATCH(m:COMMENT),(p:PERSON) WHERE p.id=1 CREATE(m)-[:HASCREATOR]->(p)',
                    'MATCH(c:COMMENT),(p:POST) WHERE p.id=10 CREATE(c)-[:REPLYOF]->(p)']
        for cid in use['candidate_ids']:
            commands.extend(builds[cid]['commands'])
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory)
            source, output = path / 'in.json', path / 'out.json'
            source.write_text(json.dumps({'commands': commands, 'queries': [
                {'id': 'original', 'cypher': query}, {'id': 'indexed', 'cypher': rewritten['cypher']}]}))
            result = subprocess.run([str(RUNNER), str(source), str(output)], capture_output=True,
                                    text=True, timeout=45, env=runner_environment())
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            rows = json.loads(output.read_text())['queries']
        self.assertTrue(all(row['ok'] for row in rows), rows)
        self.assertEqual(rows[0]['rows'], [[1, 2], [2, 0]])
        self.assertEqual(rows[1]['rows'], rows[0]['rows'])

    @unittest.skipUnless(RUNNER.is_file(), 'Build index_rewrite_fixture_runner')
    def test_relationship_partition_survives_duplicate_witnesses_and_mixed_message_labels(self):
        enumeration = self.enumerate(BI6, {'tag': 'STRING'})
        native, accesses, builds, _ = native_realizations(enumeration,
            {label: 'id' for label in ('PERSON', 'PLACE', 'FORUM', 'COMMENT', 'POST', 'TAG', 'TAGCLASS')})
        candidates = {candidate['id']: candidate for candidate in native['candidates']}
        uses = [use for use in native['uses'] if any(r['rule'] == 'R2partition' for r in use['recoveries'])]
        self.assertTrue(uses)
        use = min(uses, key=lambda item: len(builds[item['candidate_ids'][0]]['commands']))
        rewritten = render_query(BI6, [use], accesses, candidates)
        self.assertEqual(rewritten['status'], 'rewritten', rewritten)
        commands = ['CREATE NODE TABLE PERSON(id INT64,PRIMARY KEY(id))',
                    'CREATE NODE TABLE FORUM(id INT64,PRIMARY KEY(id))',
                    'CREATE NODE TABLE POST(id INT64,PRIMARY KEY(id))',
                    'CREATE NODE TABLE COMMENT(id INT64,PRIMARY KEY(id))',
                    'CREATE NODE TABLE TAG(id INT64,name STRING,PRIMARY KEY(id))',
                    'CREATE REL TABLE HASCREATOR(FROM POST TO PERSON,FROM COMMENT TO PERSON)',
                    'CREATE REL TABLE LIKES(FROM PERSON TO POST,FROM PERSON TO COMMENT)',
                    'CREATE REL TABLE HASTAG(FROM POST TO TAG,FROM COMMENT TO TAG,FROM FORUM TO TAG)',
                    'CREATE(:PERSON {id:1}),(:PERSON {id:2}),(:PERSON {id:3}),(:PERSON {id:4})',
                    'CREATE(:POST {id:10}),(:POST {id:11}),(:POST {id:12}),(:POST {id:20}),(:POST {id:21})',
                    "CREATE(:COMMENT {id:20}),(:TAG {id:1,name:'selected'})"]
        for label, message, person in [('POST', 10, 1), ('POST', 11, 1), ('POST', 12, 4),
                                       ('COMMENT', 20, 2), ('POST', 20, 2), ('POST', 21, 2)]:
            commands.append(f'MATCH(m:{label}),(p:PERSON) WHERE m.id={message} AND p.id={person} CREATE(m)-[:HASCREATOR]->(p)')
        for message in (10, 11, 12):
            commands.append(f'MATCH(m:POST),(t:TAG) WHERE m.id={message} CREATE(m)-[:HASTAG]->(t)')
        for person, label, message in [(2, 'POST', 10), (2, 'POST', 11), (3, 'COMMENT', 20),
                                       (3, 'POST', 20), (3, 'POST', 21)]:
            commands.append(f'MATCH(p:PERSON),(m:{label}) WHERE p.id={person} AND m.id={message} CREATE(p)-[:LIKES]->(m)')
        for cid in use['candidate_ids']:
            commands.extend(builds[cid]['commands'])
        jobs = []
        for tag in ('selected', 'missing'):
            for name, text in [('baseline', BI6), ('index', rewritten['cypher'])]:
                jobs.append({'id': tag + '-' + name, 'cypher': bind_query_parameters(
                    text, {'parameter_types': {'tag': 'STRING'}}, {'tag': tag})})
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory)
            source, output = path / 'in.json', path / 'out.json'
            source.write_text(json.dumps({'commands': commands, 'queries': jobs}))
            result = subprocess.run([str(RUNNER), str(source), str(output)], capture_output=True,
                                    text=True, timeout=45, env=runner_environment())
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            rows = json.loads(output.read_text())['queries']
        self.assertTrue(all(row['ok'] for row in rows), rows)
        self.assertEqual(rows[0]['rows'], [[1, 3], [4, 0]])
        self.assertEqual(rows[1]['rows'], rows[0]['rows'])
        self.assertEqual(rows[2]['rows'], [])
        self.assertEqual(rows[3]['rows'], [])


if __name__ == '__main__':
    unittest.main()
