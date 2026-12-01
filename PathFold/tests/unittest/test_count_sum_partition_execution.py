"""Execute generated COUNT-derived SUM partitions, including bag edge cases."""
import copy
import json
from pathlib import Path
import re
import subprocess
import tempfile
import unittest
import yaml

from myscripts.index_candidate_refinements import assign_candidate_ids
from myscripts.index_native_materialization import native_realizations
from myscripts.index_runtime_batches import runner_environment
from myscripts.rewrite_index_query import render_query

ROOT = Path(__file__).resolve().parents[2]
ENGINE = ROOT / 'build/examples/cpp/enumerate_bi_history'
RUNNER = ROOT / 'build/tests/unittest/index_rewrite_fixture_runner'
PROBE = ROOT / 'build/examples/cpp/check_index_rewrites'
BENCHMARK = ROOT / 'build/examples/cpp/benchmark_index_queries'
QUERY = ('MATCH (p:Person)-[:INTEREST]->(tag:Tag) WITH p,count(tag) AS n '
         'MATCH (a:Person)-[:KNOWS]-(b:Person)-[:KNOWS]-(p) '
         'WHERE id(a) <> id(p) RETURN sum(n) AS total')
OPTIONAL_QUERY = ('MATCH(p:Person) OPTIONAL MATCH(p)-[:INTEREST]->(tag:Tag) '
                  'WITH p,count(tag) AS n OPTIONAL MATCH(p)-[:KNOWS]->(q:Person) '
                  'RETURN sum(n) AS total')


def schema():
    return {'schema': {
        'vertex_types': [dict(type_name=name, type_id=i, primary_keys=['id'],
            properties=[dict(property_id=0, property_name='id',
                             property_type={'primitive_type': 'DT_SIGNED_INT64'})])
            for i, name in enumerate(('Person', 'Tag'))],
        'edge_types': [dict(type_name=name, type_id=i, properties=[],
            vertex_type_pair_relations=[dict(source_vertex='Person',
                destination_vertex=target, relation='MANY_TO_MANY')])
            for i, (name, target) in enumerate((('KNOWS', 'Person'), ('INTEREST', 'Tag')))]}}


def setup(*, edges=True, interests=True):
    commands = ['CREATE NODE TABLE Person(id INT64,PRIMARY KEY(id))',
                'CREATE NODE TABLE Tag(id INT64,PRIMARY KEY(id))',
                'CREATE REL TABLE KNOWS(FROM Person TO Person)',
                'CREATE REL TABLE INTEREST(FROM Person TO Tag)',
                'CREATE (:Person {id:1}),(:Person {id:2}),(:Person {id:3}),(:Person {id:4})',
                'CREATE (:Tag {id:1}),(:Tag {id:2})']
    if edges:
        # Parallel edges, reverse edges and self-loops prevent the manual
        # neighbor-minus-self shortcut from being an assumed algebraic proof.
        for a, b in ((1, 2), (1, 2), (2, 1), (2, 3), (2, 2), (3, 4)):
            commands.append(f'MATCH(a:Person),(b:Person) WHERE a.id={a} AND b.id={b} '
                            'CREATE(a)-[:KNOWS]->(b)')
    if interests:
        for a, b in ((1, 1), (1, 1), (3, 1), (3, 2)):
            commands.append(f'MATCH(a:Person),(b:Tag) WHERE a.id={a} AND b.id={b} '
                            'CREATE(a)-[:INTEREST]->(b)')
    return commands


@unittest.skipUnless(ENGINE.is_file() and RUNNER.is_file(), 'Build enumeration and execution runners')
class CountSumPrefixExecutionTests(unittest.TestCase):
    def invoke(self, engine, folder, name, job, *, implicit=False):
        ip, op = folder / (name + '.input.json'), folder / (name + '.output.json')
        ip.write_text(json.dumps(job))
        process = subprocess.run([str(engine), str(ip), str(op)], text=True,
            capture_output=True, timeout=60,
            env=runner_environment(implicit_rewrite=implicit))
        self.assertEqual(process.returncode, 0, process.stdout + process.stderr)
        return json.loads(op.read_text())

    def generate(self, folder, query):
        schema_path = folder / 'schema.yaml'
        schema_path.write_text(yaml.safe_dump(schema(), sort_keys=False))
        carrier = dict(kind='vertex', source_labels=['Person', 'Tag'],
                       unique_key=True, covers_all_keys=True, preserves_null=True,
                       preserves_group_presence=True, scalar_types=['INT64'])
        pair = dict(carrier, kind='derived_edge', destination_labels=['Person', 'Tag'],
                    relationship_type='SUMMARY_PAIR')
        enumeration = assign_candidate_ids(self.invoke(ENGINE, folder, 'enumerate', {
            'schema': str(schema_path), 'constraints': {'exact_arithmetic': False},
            'carriers': [carrier, pair], 'limits': {'prefixes': True, 'path': 3},
            'queries': [{'id': 'sum-count', 'cypher': query}]}))
        native, accesses, builds, rejected = native_realizations(enumeration,
                                                                {'Person': 'id', 'Tag': 'id'})
        selected = [c for c in native['candidates']
                    if c['logical_definition_key'].startswith('COUNT_SUM_PARTITION:')]
        queries, commands = [], []
        for candidate in selected:
            cid = candidate['id']
            use = next(copy.deepcopy(u) for u in native['uses'] if u['candidate_ids'] == [cid])
            use['query_part'] = native['query_parts'][use['query_part_ref']]
            rewritten = render_query(query, [use], accesses, {cid: candidate})
            self.assertEqual(rewritten['status'], 'rewritten', rewritten)
            queries.append({'id': cid, 'cypher': rewritten['cypher']})
            commands.extend(builds[cid]['commands'])
        return selected, queries, commands, builds

    def probe(self, folder, selected, commands, queries):
        declared = schema()
        properties = []
        for command in commands:
            match = re.fullmatch(r'ALTER TABLE `Person` ADD IF NOT EXISTS `([^`]+)` (INT64|BOOL)(?: DEFAULT false)?;?', command)
            if match:
                name, type_name = match.groups()
                properties.append({'table': 'Person', 'property': name})
                declared['schema']['vertex_types'][0]['properties'].append({
                    'property_id': len(declared['schema']['vertex_types'][0]['properties']),
                    'property_name': name, 'property_type': {'primitive_type':
                        'DT_BOOL' if type_name == 'BOOL' else 'DT_SIGNED_INT64'}})
        self.assertEqual(len(properties), 2, commands)
        (folder / 'probe-schema.yaml').write_text(yaml.safe_dump(declared, sort_keys=False))
        (folder / 'probe-input.json').write_text(json.dumps({'candidates': [{
            'id': selected[0]['id'], 'fills': [c for c in commands if c.startswith('FILL ')],
            'properties': properties}], 'queries': [
                {'id': name, 'cypher': query} for name, query in queries.items()]}))
        process = subprocess.run([str(PROBE), '--schema', str(folder / 'probe-schema.yaml'),
            '--input', str(folder / 'probe-input.json'), '--output', str(folder / 'probe-output.json'),
            '--compile-only'], capture_output=True, text=True, timeout=60,
            env=runner_environment(implicit_rewrite=True))
        self.assertEqual(process.returncode, 0, process.stdout + process.stderr)
        report = json.loads((folder / 'probe-output.json').read_text())
        self.assertFalse(report['opens_database'])
        self.assertTrue(all(c['registered'] for c in report['candidates']), report)
        return {row['id']: row for row in report['queries']}

    def test_generated_single_and_pair_partitions_preserve_bags_and_empty_sum(self):
        with tempfile.TemporaryDirectory(prefix='count-sum-prefix-') as temporary:
            folder = Path(temporary)
            selected, queries, commands, _ = self.generate(folder, QUERY)
            self.assertEqual(len(selected), 6)
            for name, edges, interests in (('bags', True, True), ('no-paths', False, True),
                                           ('no-counts', True, False)):
                with self.subTest(case=name):
                    fixture = setup(edges=edges, interests=interests)
                    baseline = self.invoke(RUNNER, folder, name + '-baseline', {
                        'commands': fixture, 'queries': [{'id': 'baseline', 'cypher': QUERY}]})['queries'][0]
                    self.assertTrue(baseline['ok'], baseline)
                    rows = self.invoke(RUNNER, folder, name + '-rewritten', {
                        'commands': fixture + commands, 'queries': queries})['queries']
                    for row in rows:
                        self.assertTrue(row['ok'], row)
                        for field in ('columns', 'types', 'rows'):
                            self.assertEqual(row[field], baseline[field], (name, row))

    def test_optional_expansion_keeps_unmatched_count_groups(self):
        query = OPTIONAL_QUERY
        with tempfile.TemporaryDirectory(prefix='count-sum-optional-') as temporary:
            folder = Path(temporary)
            selected, queries, builds, _ = self.generate(folder, query)
            self.assertEqual(len(selected), 1)
            self.assertEqual(len(selected[0]['keys']), 1)
            for name, edges, interests in (('bags', True, True), ('unmatched', False, True),
                                           ('zero', True, False), ('empty', False, False)):
                fixture = setup(edges=edges, interests=interests)
                if name == 'empty':
                    fixture = fixture[:4]
                baseline = self.invoke(RUNNER, folder, name + '-baseline', {
                    'commands': fixture, 'queries': [{'id': 'baseline', 'cypher': query}]})['queries'][0]
                self.assertTrue(baseline['ok'], baseline)
                rewritten = self.invoke(RUNNER, folder, name + '-rewritten', {
                    'commands': fixture + builds, 'queries': queries})['queries'][0]
                self.assertTrue(rewritten['ok'], rewritten)
                for field in ('columns', 'types', 'rows'):
                    self.assertEqual(rewritten[field], baseline[field], (name, rewritten))
                implicit = self.invoke(RUNNER, folder, name + '-implicit', {
                    'commands': fixture + builds,
                    'queries': [{'id': 'original', 'cypher': query}]}, implicit=True)['queries'][0]
                self.assertTrue(implicit['ok'], implicit)
                for field in ('columns', 'types', 'rows'):
                    self.assertEqual(implicit[field], baseline[field], (name, implicit))

    @unittest.skipUnless(PROBE.is_file(), 'Build check_index_rewrites')
    def test_optional_generated_catalog_matches_typed_pipeline_and_rejects_changed_semantics(self):
        with tempfile.TemporaryDirectory(prefix='count-sum-optional-metadata-') as temporary:
            folder = Path(temporary)
            selected, _, builds, _ = self.generate(folder, OPTIONAL_QUERY)
            queries = {'original': OPTIONAL_QUERY,
                'renamed': ('MATCH(x:Person) OPTIONAL MATCH(x)-[:INTEREST]->(t:Tag) '
                    'WITH x,count(t) AS c OPTIONAL MATCH(x)-[:KNOWS]->(y:Person) RETURN sum(c) AS total'),
                'grouped': OPTIONAL_QUERY.replace('RETURN sum(n)', 'RETURN p.id AS id,sum(n)'),
                'merged-groups': OPTIONAL_QUERY.replace('RETURN sum(n)', 'RETURN p.id%2 AS bucket,sum(n)'),
                'first-mandatory': OPTIONAL_QUERY.replace('OPTIONAL MATCH', 'MATCH', 1),
                'second-mandatory': OPTIONAL_QUERY.replace('OPTIONAL MATCH(p)-[:KNOWS]', 'MATCH(p)-[:KNOWS]'),
                'count-star': OPTIONAL_QUERY.replace('count(tag)', 'count(*)'),
                'count-distinct': OPTIONAL_QUERY.replace('count(tag)', 'count(DISTINCT tag)'),
                'optional-predicate': OPTIONAL_QUERY.replace('WITH p,count(tag)', 'WHERE tag.id=1 WITH p,count(tag)'),
                'post-count-predicate': OPTIONAL_QUERY.replace('AS n OPTIONAL', 'AS n WHERE n>0 OPTIONAL')}
            rows = self.probe(folder, selected, builds, queries)
            for name, row in rows.items():
                self.assertTrue(row['planned'], (name, row))
                self.assertEqual(row['columns'], row['baseline_columns'], (name, row))
                expected = name in ('original', 'renamed', 'grouped')
                self.assertEqual(row['automatic_rewrite_success'], expected, (name, row))
                if expected:
                    relationships = {r['table'] for r in row['semantic_reads'] if r['kind'] == 'relationship'}
                    self.assertFalse({'KNOWS', 'INTEREST'} & relationships, (name, row))

    def test_optional_group_presence_keeps_zero_count_people_and_empty_graph_has_no_groups(self):
        query = OPTIONAL_QUERY.replace('RETURN sum(n)', 'RETURN p.id AS id,sum(n)')
        with tempfile.TemporaryDirectory(prefix='count-sum-optional-groups-') as temporary:
            folder = Path(temporary)
            _, _, builds, _ = self.generate(folder, OPTIONAL_QUERY)
            for name, fixture, expected in [('bags', setup(), [[1, 4], [2, 0], [3, 2], [4, 0]]),
                ('zero', setup(interests=False), [[1, 0], [2, 0], [3, 0], [4, 0]]),
                ('empty', setup(edges=False, interests=False)[:4], [])]:
                with self.subTest(case=name):
                    baseline = self.invoke(RUNNER, folder, name + '-baseline', {
                        'commands': fixture, 'queries': [{'id': name, 'cypher': query}]})['queries'][0]
                    implicit = self.invoke(RUNNER, folder, name + '-implicit', {
                        'commands': fixture + builds, 'queries': [{'id': name, 'cypher': query}]},
                        implicit=True)['queries'][0]
                    self.assertTrue(baseline['ok'], baseline)
                    self.assertTrue(implicit['ok'], implicit)
                    self.assertEqual(sorted(baseline['rows']), expected)
                    self.assertEqual(sorted(implicit['rows']), expected)
                    for field in ('columns', 'types'):
                        self.assertEqual(implicit[field], baseline[field], (name, implicit))

    @unittest.skipUnless(BENCHMARK.is_file(), 'Build benchmark_index_queries')
    def test_optional_pipeline_reopened_catalog_rebinds_source_and_reads_materialized_value(self):
        with tempfile.TemporaryDirectory(prefix='count-sum-optional-persisted-') as temporary:
            folder = Path(temporary)
            _, _, builds, _ = self.generate(folder, OPTIONAL_QUERY)
            database = folder / 'database'
            database.mkdir()
            (database / '.index-runtime-sandbox').write_text('disposable unit fixture\n')
            reports = []
            queries = [dict(id='original', cypher=OPTIONAL_QUERY),
                dict(id='grouped', cypher=OPTIONAL_QUERY.replace(
                    'RETURN sum(n)', 'RETURN p.id AS id,sum(n)'))]
            for name, commands, implicit in [('baseline', setup(), False),
                                             ('build', builds, False), ('reopened', [], True)]:
                report = self.invoke(BENCHMARK, folder, name, {'database': str(database),
                    'commands': commands, 'runs': 1, 'warmup': 0, 'max_rows': 100,
                    'queries': [dict(query, capture_logical_plan=True, export_rows=True)
                                for query in queries]}, implicit=implicit)
                self.assertTrue(report['complete'], report)
                rows = {row['id']: row for row in report['queries']}
                for row in rows.values():
                    self.assertTrue(row['ok'], row)
                    self.assertTrue(row['plan_capture_ok'], row)
                reports.append(rows)
            for query in queries:
                key = query['id']
                for rows in reports[1:]:
                    row, baseline = rows[key], reports[0][key]
                    for field in ('columns', 'types'):
                        self.assertEqual(row[field], baseline[field], (field, row))
                    self.assertEqual(sorted(row['rows']), sorted(baseline['rows']), row)
                    self.assertEqual(row['samples'][0]['result_sha256'],
                                     baseline['samples'][0]['result_sha256'])
                plan = reports[-1][key]['logical_plan']
                self.assertIn('iv_', plan)
                self.assertNotIn('EXTEND', plan)
                self.assertNotIn('Join Type: LEFT', plan)


if __name__ == '__main__':
    unittest.main()
