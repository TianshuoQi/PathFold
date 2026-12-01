"""Execute generated direction-count reads with and without regrouping proof."""
import copy
import json
from pathlib import Path
import subprocess
import tempfile
import unittest

from myscripts.index_candidate_domains import enrich_demand_domains
from myscripts.index_candidate_domain_reads import enrich_domain_reads
from myscripts.index_native_materialization import native_realizations
from myscripts.rewrite_index_query import render_query
from test_index_candidate_domain_reads import fixture

RUNNER = Path(__file__).resolve().parents[2] / 'build/tests/unittest/index_rewrite_fixture_runner'


def example(no_self_loops):
    enumeration = fixture()
    use = enumeration['uses'][0]
    part = enumeration['query_parts']['example/0/2']
    origin = enumeration['query_parts']['example/0/0']
    part['relationships'] = origin['relationships'] + part['relationships']
    part['clauses'][0]['relationships'] = [1, 2]
    part['clauses'] = origin['clauses'] + part['clauses']
    part['input_bindings'] = []
    use['reads'][0]['covered_relationships'] = [1, 2]
    use['reads'][0]['clause'] = 1
    use['source'] = use['query_part_ref'] = 'example/0/0'
    use['remaining_relationships'] = [0]
    def variable(binding, datatype):
        return {'kind': 1, 'binding': binding, 'type': datatype, 'children': [], 'cypher': '`' + binding + '`'}
    group = [variable('_a', 'NODE'), variable('_b', 'NODE'), variable('_k', 'REL')]
    use['group_by'] = group
    use['outputs'] = group + [part['aggregates'][0]]
    part.update(group_by=group, outputs=use['outputs'], distinct=False)
    enumeration['query_parts'] = {'example/0/0': part}
    enumeration['input']['constraints']['relationships'][0]['no_self_loops'] = no_self_loops
    enriched = enrich_domain_reads(enrich_demand_domains(enumeration))
    for candidate in enriched['candidates']:
        candidate['validation']['source_binding'] = 'passed'
    native, accesses, builds, rejected = native_realizations(enriched, {'PERSON': 'id', 'POST': 'id', 'COMMENT': 'id'})
    if rejected:
        raise AssertionError(rejected)
    uses = [dict(u, query_part=part) for u in native['uses']
            if u.get('demand_domain_read') and len(u['candidate_ids']) == 2]
    if len(uses) != 1:
        raise AssertionError(uses)
    query = ('MATCH(a:PERSON)-[k:KNOWS]-(b:PERSON) '
        'OPTIONAL MATCH(a)-[:LIKES]->(m:COMMENT:POST)-[:CREATOR]->(b) '
        'WITH a,b,k,count(m) AS n WITH a,b,k,CASE WHEN n=0 THEN 0 ELSE 4 END AS score '
        'RETURN a.id AS sourceId,b.id AS targetId,score ORDER BY sourceId,targetId')
    rewritten = render_query(query, uses, accesses, {c['id']: c for c in native['candidates']})
    if rewritten['status'] != 'rewritten':
        raise AssertionError(rewritten)
    commands = [command for cid in uses[0]['candidate_ids'] for command in builds[cid]['commands']]
    return query, rewritten['cypher'], commands


@unittest.skipUnless(RUNNER.is_file(), 'Build index_rewrite_fixture_runner')
class DomainGroupExecutionTests(unittest.TestCase):
    def test_retained_edge_identity_and_zero_reverse_counts(self):
        commands = [
            'CREATE NODE TABLE PERSON(id INT64,PRIMARY KEY(id))',
            'CREATE NODE TABLE COMMENT(id INT64,PRIMARY KEY(id))',
            'CREATE NODE TABLE POST(id INT64,PRIMARY KEY(id))',
            'CREATE REL TABLE KNOWS(FROM PERSON TO PERSON)',
            'CREATE REL TABLE LIKES(FROM PERSON TO COMMENT,FROM PERSON TO POST)',
            'CREATE REL TABLE CREATOR(FROM COMMENT TO PERSON,FROM POST TO PERSON)',
            'CREATE (:PERSON {id:1}),(:PERSON {id:2}),(:PERSON {id:3}),(:COMMENT {id:10}),(:POST {id:11})',
            'MATCH(a:PERSON),(b:PERSON) WHERE a.id=1 AND b.id=2 CREATE(a)-[:KNOWS]->(b)',
            'MATCH(a:PERSON),(b:PERSON) WHERE a.id=3 AND b.id=2 CREATE(a)-[:KNOWS]->(b)',
            'MATCH(a:PERSON),(m:COMMENT) WHERE a.id=1 CREATE(a)-[:LIKES]->(m)',
            'MATCH(a:PERSON),(m:POST) WHERE a.id=2 CREATE(a)-[:LIKES]->(m)',
            'MATCH(m:COMMENT),(b:PERSON) WHERE b.id=2 CREATE(m)-[:CREATOR]->(b)',
            'MATCH(m:POST),(b:PERSON) WHERE b.id=1 CREATE(m)-[:CREATOR]->(b)']
        for declared in (False, True):
            with self.subTest(no_self_loops=declared), tempfile.TemporaryDirectory() as directory:
                original, rewritten, builds = example(declared)
                self.assertEqual('SUM(' not in rewritten, declared)
                self.assertNotIn('END_NODE(', rewritten)
                # Nullable SUM recovery repeats its argument text in CASE;
                # each recovered count still has one orientation test.
                self.assertEqual(rewritten.count('START_NODE('), 1 if declared else 2)
                p = Path(directory)
                (p/'input.json').write_text(json.dumps({'commands': commands + builds,
                    'queries': [{'id': 'baseline', 'cypher': original}, {'id': 'rewrite', 'cypher': rewritten}]}))
                result = subprocess.run([str(RUNNER), str(p/'input.json'), str(p/'output.json')], capture_output=True, text=True, timeout=45)
                self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                rows = json.loads((p/'output.json').read_text())['queries']
                self.assertTrue(all(q['ok'] for q in rows), rows)
                self.assertEqual(rows[0]['rows'], [[1, 2, 4], [2, 1, 4], [2, 3, 0], [3, 2, 0]])
                self.assertEqual(rows[0]['rows'], rows[1]['rows'])

    def test_compact_direction_test_keeps_self_loop_multiplicity(self):
        original, rewritten, builds = example(False)
        commands = [
            'CREATE NODE TABLE PERSON(id INT64,PRIMARY KEY(id))',
            'CREATE NODE TABLE COMMENT(id INT64,PRIMARY KEY(id))',
            'CREATE NODE TABLE POST(id INT64,PRIMARY KEY(id))',
            'CREATE REL TABLE KNOWS(FROM PERSON TO PERSON)',
            'CREATE REL TABLE LIKES(FROM PERSON TO COMMENT,FROM PERSON TO POST)',
            'CREATE REL TABLE CREATOR(FROM COMMENT TO PERSON,FROM POST TO PERSON)',
            'CREATE (:PERSON {id:1}),(:PERSON {id:2}),(:COMMENT {id:10})',
            'MATCH(a:PERSON) CREATE(a)-[:KNOWS]->(a)',
            'MATCH(a:PERSON),(m:COMMENT) WHERE a.id=1 CREATE(a)-[:LIKES]->(m)',
            'MATCH(m:COMMENT),(a:PERSON) WHERE a.id=1 CREATE(m)-[:CREATOR]->(a)']
        with tempfile.TemporaryDirectory() as directory:
            p = Path(directory)
            (p/'input.json').write_text(json.dumps({'commands': commands + builds,
                'queries': [{'id': 'baseline', 'cypher': original}, {'id': 'rewrite', 'cypher': rewritten}]}))
            result = subprocess.run([str(RUNNER), str(p/'input.json'), str(p/'output.json')],
                                    capture_output=True, text=True, timeout=45)
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            rows = json.loads((p/'output.json').read_text())['queries']
            self.assertTrue(all(q['ok'] for q in rows), rows)
            self.assertTrue(rows[0]['rows'])
            self.assertEqual(rows[0]['rows'], rows[1]['rows'])


if __name__ == '__main__':
    unittest.main()
