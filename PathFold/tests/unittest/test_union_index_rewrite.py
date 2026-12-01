"""UNION rewrite regressions using pure proofs and metadata-only planning."""

import copy
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

import yaml

from myscripts.estimate_joint_index_plans import prepare_joint_jobs
from myscripts.index_candidate_refinements import assign_candidate_ids
from myscripts.index_native_materialization import native_realizations
from myscripts.index_query_scopes import union_branches
from myscripts.index_rewrite_catalog_guard import ensure_catalog_isolation
from myscripts.rewrite_index_query import query_stages, render_query

sys.path.insert(0, str(Path(__file__).parent))
from test_complete_aggregate_rewrite import fixture
from test_rewrite_index_query import count_fixture

ROOT = Path(__file__).resolve().parents[2]
ENGINE = ROOT / 'build/examples/cpp/enumerate_bi_history'
PLANNER = ENGINE.with_name('estimate_index_queries')


class UnionRewriteTests(unittest.TestCase):
    def test_lexical_separators_ignore_literals_comments_properties_and_parameters(self):
        query = "RETURN 'UNION ALL', $UNION, p.UNION, `UNION` AS x /* UNION */ UNION /* keep */ ALL RETURN 1, 2, 3, 4"
        branches, operators = union_branches(query)
        self.assertEqual(len(branches), 2)
        self.assertEqual([o['all'] for o in operators], [True])
        self.assertEqual(query[operators[0]['begin']:operators[0]['end']], 'UNION /* keep */ ALL')
        self.assertEqual(query[branches[0]['begin']:branches[0]['end']], query[:query.index('UNION /* keep */')])
        self.assertEqual(len(union_branches('CALL { RETURN 1 UNION RETURN 2 } RETURN 1')[0]), 1)
        for malformed in ('UNION RETURN 1', 'RETURN 1 UNION', 'RETURN 1; UNION RETURN 2',
                          'RETURN (1] UNION RETURN 2'):
            with self.subTest(query=malformed), self.assertRaises(ValueError):
                union_branches(malformed)

    def test_catalog_domains_are_checked_in_every_branch_without_scope_leakage(self):
        for operator in ('UNION', 'UNION ALL'):
            query = f'MATCH(p:P) RETURN p {operator} MATCH(p:P)-[:R]->(q) RETURN q'
            proof = ensure_catalog_isolation(query)
            self.assertTrue(proof['safe'])
            self.assertEqual(len(proof['union_branches']), 2)
            for second in ('MATCH(p) RETURN p', 'MATCH(p:P)-->(q) RETURN q'):
                with self.assertRaises(ValueError):
                    ensure_catalog_isolation(f'MATCH(p:P) RETURN p {operator} {second}')

    def test_equal_part_numbers_from_different_branches_have_independent_uses(self):
        query, uses, accesses, candidates = fixture()
        for operator in ('UNION', 'UNION ALL'):
            both = uses + [dict(uses[0], source='query/1/0')]
            result = render_query(query + ' ' + operator + ' ' + query, both, accesses,
                                  candidates, stage_count=2)
            self.assertEqual(result['status'], 'rewritten', result)
            self.assertEqual(result['read_use_count'], 2)
            self.assertEqual(result['requires'], ['complete'])
            self.assertEqual([e['source'] for e in result['evidence']['stages']],
                             ['query/0/0', 'query/1/0'])
            self.assertEqual([e['branch'] for e in result['evidence']['stages']], [0, 1])
            self.assertEqual(result['evidence']['union_all'], [operator.endswith('ALL')])

    def test_later_branch_is_rewritten_without_rewriting_same_part_of_first_branch(self):
        query, uses, accesses, candidates = fixture()
        result = render_query(query + ' UNION ALL ' + query,
                              [dict(uses[0], source='query/1/0')], accesses, candidates)
        self.assertEqual(result['status'], 'rewritten', result)
        branches, _ = union_branches(result['cypher'])
        first, second = [result['cypher'][b['begin']:b['end']] for b in branches]
        self.assertIn('AVG(b.score)', first)
        self.assertNotIn('iv_value', first)
        self.assertEqual(first.strip(), query)
        self.assertIn('iv_value', second)
        self.assertEqual(result['evidence']['output_contract'], 'pending_baseline_wire_metadata')

    def test_multistage_branch_tails_and_wire_column_contract_are_retained(self):
        query, uses, accesses, candidates = count_fixture()
        choices = uses + [dict(use, source=use['source'].replace('/0/', '/1/')) for use in uses]
        columns = [{'name': name, 'type': 'INT64'} for name in ('wire_id', 'wire_likes', 'wire_replies')]
        result = render_query(query + ' UNION /* multiplicity */ ALL ' + query,
                              choices, accesses, candidates, stage_count=6, output_columns=columns)
        self.assertEqual(result['status'], 'rewritten', result)
        self.assertEqual(result['read_use_count'], 4)
        self.assertEqual(result['evidence']['output_contract'], 'supplied')
        self.assertIn('UNION /* multiplicity */ ALL', result['cypher'])
        branches, _ = union_branches(result['cypher'])
        for branch in branches:
            text = result['cypher'][branch['begin']:branch['end']]
            self.assertEqual(len(query_stages(text)), 3)
            self.assertIn('WITH person, message, likeCount,', text)
            self.assertIn('ORDER BY `wire_id`', text)
            self.assertEqual([item['alias'] for item in query_stages(text)[-1]['items']],
                             [column['name'] for column in columns])

    def test_invalid_source_coordinates_or_projection_contract_fail_closed(self):
        query, uses, accesses, candidates = fixture()
        whole = query + ' UNION ALL ' + query
        for source in ('query/2/0', 'query/1/1', 'query/pre/0', 'query/1/-1'):
            result = render_query(whole, [dict(uses[0], source=source)], accesses, candidates)
            self.assertEqual(result['status'], 'unsupported', (source, result))
        for kwargs in ({'stage_count': 1}, {'output_columns': ['only_one']}):
            self.assertEqual(render_query(whole, uses, accesses, candidates, **kwargs)['status'], 'unsupported')
        wrong = copy.deepcopy(uses[0])
        wrong['query_part']['source'] = 'other/0/0'
        self.assertEqual(render_query(whole, [wrong], accesses, candidates)['status'], 'unsupported')
        mixed = uses + [dict(uses[0], source='other/1/0')]
        self.assertEqual(render_query(whole, mixed, accesses, candidates)['status'], 'unsupported')
        self.assertEqual(render_query(query + ' UNION RETURN 1', uses, accesses, candidates)['status'], 'unsupported')


@unittest.skipUnless(ENGINE.is_file() and PLANNER.is_file(), 'build metadata enumeration/planning tools first')
class EnumeratedUnionRewriteTests(unittest.TestCase):
    def test_generated_uses_compose_across_branches_and_plan_as_complete_unions(self):
        # Neither executable opens graph storage or executes DDL, FILL or read
        # queries. Synthetic catalog statistics are only planner inputs.
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            schema = {'name': 'union_metadata', 'id': '', 'description': '', 'schema': {
                'vertex_types': [dict(type_name=label, type_id=i, primary_keys=['id'], properties=[
                    dict(property_id=0, property_name='id', property_type={'primitive_type': 'DT_SIGNED_INT64'})])
                    for i, label in enumerate(('A', 'B'))],
                'edge_types': [dict(type_name='R', type_id=0, properties=[], vertex_type_pair_relations=[
                    dict(source_vertex='A', destination_vertex='B', relation='MANY_TO_MANY')])]}}
            schema_path = root / 'schema.yaml'
            schema_path.write_text(yaml.safe_dump(schema, sort_keys=False))
            branch = 'MATCH (a:A)-[:R]->(b:B) RETURN a.id AS key, count(*) AS result ORDER BY key LIMIT 5'
            queries = [dict(id=identifier, cypher=branch + ' ' + operator + ' ' + branch)
                       for identifier, operator in [('set', 'UNION'), ('bag', 'UNION ALL')]]
            job = dict(schema=str(schema_path), queries=queries, constraints={}, limits={'columns': 4},
                       carriers=[dict(kind='vertex', source_labels=['A'], unique_key=True,
                                      covers_all_keys=True, preserves_null=True, preserves_group_presence=True)])
            (root / 'input.json').write_text(json.dumps(job))
            run = subprocess.run([str(ENGINE), str(root / 'input.json'), str(root / 'output.json')],
                                 capture_output=True, text=True, timeout=90)
            self.assertEqual(run.returncode, 0, run.stderr)
            enumeration = json.loads((root / 'output.json').read_text())
            assign_candidate_ids(enumeration)
            native, accesses, builds, rejected = native_realizations(enumeration, {'A': 'id', 'B': 'id'})
            self.assertFalse(rejected)
            candidates = {c['id']: c for c in native['candidates']}
            prepared = prepare_joint_jobs(native, candidates, accesses, max_views=len(candidates),
                                          max_plans=128, max_combinations=256)
            owners, planning_queries = set(), []
            jobs = {job['id']: job for job in prepared['jobs']}
            for jid, record in prepared['job_records'].items():
                evidence = record['evidence']['stages']
                if {item.get('branch') for item in evidence} != {0, 1}:
                    continue
                owners.add(record['owner'])
                planning_queries.append(dict(jobs[jid], execution_plan=True, wire_columns=True))
            self.assertEqual(owners, {'set', 'bag'}, prepared['queries'])
            self.assertTrue(planning_queries)
            properties = schema['schema']['vertex_types'][0]['properties']
            for build in builds.values():
                for item in build['branches']:
                    for name, kind in [(name, 'DT_SIGNED_INT64') for name in item['value_columns']] + [
                            (item['presence_column'], 'DT_BOOL')]:
                        if name and all(p['property_name'] != name for p in properties):
                            properties.append(dict(property_id=len(properties), property_name=name,
                                                   property_type={'primitive_type': kind}))
            schema_path.write_text(yaml.safe_dump(schema, sort_keys=False))
            stats = dict(vertex_type_statistics=[dict(type_id=i, type_name=label, count=2)
                                                for i, label in enumerate(('A', 'B'))],
                         edge_type_statistics=[dict(type_id=0, type_name='R', vertex_type_pair_statistics=[
                             dict(source_vertex='A', destination_vertex='B', count=2)])])
            (root / 'stats.json').write_text(json.dumps(stats))
            planning_queries.extend(dict(q, execution_plan=True, wire_columns=True) for q in queries)
            (root / 'plan-input.json').write_text(json.dumps(dict(schema=str(schema_path),
                stats_path=str(root / 'stats.json'), queries=planning_queries)))
            planned = subprocess.run([str(PLANNER), str(root / 'plan-input.json'), str(root / 'plans.json')],
                                     capture_output=True, text=True, timeout=90)
            self.assertEqual(planned.returncode, 0, planned.stderr)
            plans = json.loads((root / 'plans.json').read_text())
            self.assertIs(plans['executes_queries'], False)
            for plan in plans['queries']:
                self.assertTrue(plan['ok'], plan)
                self.assertEqual(plan['columns'], [dict(name='key', type='INT64'), dict(name='result', type='INT64')])
                self.assertEqual(plan['wire_columns'], [dict(name='key', type='INT64'), dict(name='result', type='INT64')])


if __name__ == '__main__':
    unittest.main()
