"""Only mandatory source predicates on actual derived endpoints are redundant."""
import json
import os
from pathlib import Path
import subprocess
import tempfile
import unittest

import yaml

from myscripts.index_runtime_batches import runner_environment
from tests.unittest import test_complete_filtered_group_rewrite as groups
from tests.unittest import test_production_rewrite_probe as nodes


ROOT = Path(__file__).resolve().parents[2]
PROBE = Path(os.environ.get('NEUG_REWRITE_PROBE', ROOT / 'build/examples/cpp/check_index_rewrites'))
RUNNER = Path(os.environ.get('NEUG_REWRITE_FIXTURE', ROOT / 'build/tests/unittest/index_rewrite_fixture_runner'))
PREDICATE = "m.score>5 AND t.name='chosen'"


def schema():
    result = groups.schema()
    edges = result['schema']['edge_types']
    for label in ('Message', 'Reply'):
        edges.append(dict(type_id=len(edges), type_name='View' + label, properties=[],
            vertex_type_pair_relations=[dict(source_vertex='Tag', destination_vertex=label,
                                            relation='MANY_TO_MANY')]))
    return result


def candidate(family=False, missing=False, different=False):
    labels = ('Message', 'Reply') if family and not missing else ('Message',)
    fills = []
    for label in labels:
        predicate = PREDICATE.replace('>5', '>6') if different and label == 'Reply' else PREDICATE
        source = ('MATCH(m:' + ('Message:Reply' if family else 'Message') + ')-[:T]->(t:Tag) '
                  'WHERE ' + predicate + ' WITH DISTINCT t,m ')
        if family:
            source += "WHERE label(t)='Tag' AND label(m)='" + label + "' "
        fills.append('FILL View' + label + '() FROM (' + source + 'RETURN t,m)')
    return dict(id='endpoints', fills=fills, relations=['View' + label for label in labels])


def query(family=False, residual=''):
    return ('MATCH(p:Person)<-[:C]-(m:' + ('Message:Reply' if family else 'Message') +
            ')-[:T]->(t:Tag) WHERE ' + PREDICATE + residual +
            ' RETURN p.id AS person,t.id AS tag,count(DISTINCT m) AS n ORDER BY person,tag')


def matches(row, phase='after'):
    return [clause for single in row['bound_rewrite_trace'][phase]['single_queries']
            for part in single['parts'] for clause in part['reading_clauses']
            if clause['kind'] == 'MATCH']


def raw_predicates(row, phase='after'):
    return [clause['predicate']['raw'] for clause in matches(row, phase) if clause['predicate']]


@unittest.skipUnless(PROBE.is_file(), 'build check_index_rewrites first')
class DerivedEndpointPredicateMetadata(unittest.TestCase):
    def check(self, declared, index, queries):
        with tempfile.TemporaryDirectory(prefix='neug-derived-predicate-') as directory:
            path = Path(directory)
            (path / 'schema.yaml').write_text(yaml.safe_dump(declared, sort_keys=False))
            (path / 'input.json').write_text(json.dumps(dict(candidates=[index],
                queries=[dict(id=k, cypher=v) for k, v in queries.items()])))
            process = subprocess.run([str(PROBE), '--compile-only', '--schema',
                str(path / 'schema.yaml'), '--input', str(path / 'input.json'), '--output',
                str(path / 'output.json')], env=runner_environment(implicit_rewrite=True),
                capture_output=True, text=True, timeout=60)
            self.assertEqual(process.returncode, 0, process.stderr)
            report = json.loads((path / 'output.json').read_text())
            self.assertTrue(report['candidates'][0]['registered'], report)
            for row in report['queries']:
                self.assertTrue(row['planned'], row)
                self.assertTrue(row['index_rewrite_search']['complete'], row)
                self.assertEqual(row['index_rewrite_search']['failures'], 0, row)
                self.assertEqual(row['columns'], row['baseline_columns'])
            return {row['id']: row for row in report['queries']}

    def test_mandatory_endpoint_conditions_removed_but_stronger_filter_retained(self):
        rows = self.check(schema(), candidate(), dict(exact=query(),
            stronger=query(residual=' AND m.score>6'),
            null=query(residual=' AND m.score IS NULL')))
        for row in rows.values():
            self.assertTrue(row['automatic_rewrite_success'], row)
            self.assertIn('ViewMessage', {r['table'] for r in row['introduced_reads']})
        self.assertEqual(raw_predicates(rows['exact']), [])
        self.assertEqual(raw_predicates(rows['stronger']), ['GREATER_THAN(m.score,6)'])
        self.assertEqual(raw_predicates(rows['null']), ['IS_NULL(m.score)'])

    def test_typed_family_proves_every_physical_branch(self):
        row = self.check(schema(), candidate(family=True), dict(original=query(True)))['original']
        self.assertTrue(row['automatic_rewrite_success'], row)
        self.assertEqual({r['table'] for r in row['introduced_reads']}, {'ViewMessage', 'ViewReply'})
        self.assertEqual(raw_predicates(row), [])
        for index in (candidate(family=True, missing=True), candidate(family=True, different=True)):
            with self.subTest(index=index):
                rejected = self.check(schema(), index, dict(original=query(True)))['original']
                self.assertFalse(rejected['automatic_rewrite_success'], rejected)
                self.assertIn('GREATER_THAN(m.score,5)', ' '.join(raw_predicates(rejected)))
                self.assertIn('EQUALS(t.name,chosen)', ' '.join(raw_predicates(rejected)))

    def test_optional_query_keeps_its_endpoint_condition(self):
        original = ('MATCH(t:Tag),(p:Person) WITH t,p OPTIONAL MATCH ' + groups.PATTERN +
                    'RETURN t.id,p.id,count(DISTINCT m) AS n')
        row = self.check(groups.schema(), groups.candidate(), dict(original=original))['original']
        self.assertTrue(row['automatic_rewrite_success'], row)
        optional = [clause for clause in matches(row) if clause['optional']]
        self.assertEqual(len(optional), 1)
        self.assertEqual(optional[0]['predicate']['raw'], 'EQUALS(t.name,chosen)')

    def test_optional_source_condition_does_not_prove_emitted_zero_group(self):
        source = ('MATCH(p:Person)-[:I]->(t:Tag) OPTIONAL MATCH(w:Message:Reply)-[:T]->(t),'
                  "(w)-[:C]->(p) WHERE w.score>5 AND t.name='chosen' "
                  'RETURN t.id,p.id,count(DISTINCT w)')
        original = ('MATCH(p:Person)-[:I]->(t:Tag) MATCH ' + groups.PATTERN +
                    'RETURN t.id,p.id,count(DISTINCT m)')
        row = self.check(groups.schema(), groups.candidate(source), dict(original=original))['original']
        # This staged source produces groups for 'other' tags too. Its flattened
        # OPTIONAL predicate cannot justify dropping a mandatory query filter.
        self.assertFalse(row['automatic_rewrite_success'], row)
        self.assertEqual(raw_predicates(row), raw_predicates(row, 'before'))

    def test_node_default_carrier_keeps_endpoint_filter(self):
        source = ('MATCH(a:Person)-[:LIVES_IN]->(b:City)-[:HAS_RESTAURANT]->(c:Restaurant) '
                  'WHERE a.id>0 RETURN a.id,count(*)')
        index = dict(id='node', fills=['FILL Person(iv_count) FROM (' + source + ')'],
                     properties=[dict(table='Person', property='iv_count')])
        row = self.check(nodes.schema(), index, dict(original=source))['original']
        self.assertTrue(row['automatic_rewrite_success'], row)
        self.assertIn('GREATER_THAN(a.id,0)', ' '.join(raw_predicates(row)))

    def test_existing_relation_carrier_keeps_endpoint_filter(self):
        declared = groups.schema()
        next(edge for edge in declared['schema']['edge_types'] if edge['type_name'] == 'I')[
            'properties'] = [dict(property_id=0, property_name='v',
                                 property_type={'primitive_type': 'DT_SIGNED_INT64'})]
        source = ("MATCH(p:Person)-[e:I]->(t:Tag),(m:Message:Reply)-[:C]->(p),(m)-[:T]->(t) "
                  "WHERE t.name='chosen' RETURN p.id,t.id,count(DISTINCT m)")
        index = dict(id='carrier', fills=['FILL I(v) FROM (' + source + ')'],
                     properties=[dict(table='I', property='v')])
        row = self.check(declared, index, dict(original=source))['original']
        self.assertIn('EQUALS(t.name,chosen)', ' '.join(raw_predicates(row)))


@unittest.skipUnless(RUNNER.is_file(), 'build index_rewrite_fixture_runner first')
class DerivedEndpointPredicateExecution(unittest.TestCase):
    execute = groups.CompleteFilteredGroupExecution.execute

    def test_typed_ids_parallel_paths_nulls_and_stronger_residual_values(self):
        commands = groups.graph() + [
            'CREATE(:Message{id:20,score:6}),(:Message{id:21,score:NULL})',
            'MATCH(m:Message),(p:Person),(t:Tag) WHERE m.id=20 AND p.id=3 AND t.id=1 '
                'CREATE(m)-[:C]->(p),(m)-[:T]->(t)',
            'MATCH(m:Message),(p:Person),(t:Tag) WHERE m.id=21 AND p.id=3 AND t.id=1 '
                'CREATE(m)-[:C]->(p),(m)-[:T]->(t)']
        queries = dict(ordinary=query(True), stronger=query(True, ' AND m.score>6'),
            null=query(True, ' AND m.score IS NULL'),
            empty=query(True).replace("t.name='chosen'", "t.name='absent'"))
        baseline = self.execute(commands, queries, False)
        ddl = ['CREATE REL TABLE ViewMessage(FROM Tag TO Message)',
               'CREATE REL TABLE ViewReply(FROM Tag TO Reply)']
        actual = self.execute(commands + ddl + candidate(family=True)['fills'], queries, True)
        self.assertEqual(actual, baseline)
        self.assertEqual(actual['ordinary']['rows'], [[1, 1, 2], [2, 1, 1], [3, 1, 1]])
        self.assertEqual(actual['stronger']['rows'], [[1, 1, 2], [2, 1, 1]])
        self.assertEqual(actual['null']['rows'], [])
        self.assertEqual(actual['empty']['rows'], [])

    def test_optional_source_really_emits_unqualified_zero_groups(self):
        source = ('MATCH(p:Person)-[:I]->(t:Tag) OPTIONAL MATCH(w:Message:Reply)-[:T]->(t),'
                  "(w)-[:C]->(p) WHERE w.score>5 AND t.name='chosen' "
                  'RETURN t.id,p.id,count(DISTINCT w)')
        original = ('MATCH(p:Person)-[:I]->(t:Tag) MATCH ' + groups.PATTERN +
                    'RETURN t.id AS tag,p.id AS person,count(DISTINCT m) AS n ORDER BY tag,person')
        commands = groups.graph() + [
            'MATCH(p:Person),(t:Tag) WHERE p.id=3 AND t.id=2 CREATE(p)-[:I]->(t)']
        baseline = self.execute(commands, dict(original=original), False)
        actual = self.execute(commands + ['CREATE REL TABLE Pair(FROM Tag TO Person,v INT64)'] +
            groups.candidate(source)['fills'], dict(original=original,
            unqualified="MATCH(t:Tag)-[v:Pair]->(p:Person) WHERE t.name='other' "
                        'RETURN t.id AS tag,p.id AS person,v.v AS n ORDER BY person'), True)
        self.assertEqual(actual['original'], baseline['original'])
        self.assertEqual(actual['original']['rows'], [[1, 1, 2], [1, 2, 1]])
        self.assertEqual(actual['unqualified']['rows'], [[2, 3, 0]])

    def test_nonzero_node_default_cannot_replace_mandatory_endpoint_filter(self):
        commands = ['CREATE NODE TABLE Person(id INT64,iv_count INT64 DEFAULT 99,PRIMARY KEY(id))',
            'CREATE NODE TABLE City(id INT64 PRIMARY KEY)',
            'CREATE NODE TABLE Restaurant(id INT64 PRIMARY KEY)',
            'CREATE REL TABLE LIVES_IN(FROM Person TO City)',
            'CREATE REL TABLE HAS_RESTAURANT(FROM City TO Restaurant)',
            'CREATE(:Person{id:-1}),(:Person{id:1}),(:Person{id:2}),(:City{id:1}),(:Restaurant{id:1})',
            'MATCH(p:Person),(c:City) WHERE p.id<>2 CREATE(p)-[:LIVES_IN]->(c)',
            'MATCH(c:City),(r:Restaurant) CREATE(c)-[:HAS_RESTAURANT]->(r)']
        source = ('MATCH(a:Person)-[:LIVES_IN]->(b:City)-[:HAS_RESTAURANT]->(c:Restaurant) '
                  'WHERE a.id>0 RETURN a.id,count(*)')
        original = source.replace('RETURN a.id,count(*)',
                                  'RETURN a.id AS person,count(*) AS n ORDER BY person')
        queries = dict(original=original,
            total=source.replace('RETURN a.id,count(*)', 'RETURN count(*)'),
            optional=('MATCH(a:Person) OPTIONAL MATCH(a)-[:LIVES_IN]->(:City)'
                      '-[:HAS_RESTAURANT]->(r:Restaurant) WHERE a.id>0 '
                      'RETURN a.id,count(r) ORDER BY a.id'))
        baseline = self.execute(commands, queries, False)
        actual = self.execute(commands + ['FILL Person(iv_count) FROM (' + source + ')'],
            dict(queries, defaults='MATCH(a:Person) RETURN a.id AS person,a.iv_count AS n ORDER BY person'), True)
        for name in queries:
            self.assertEqual(actual[name], baseline[name])
        self.assertEqual(actual['original']['rows'], [[1, 1]])
        self.assertEqual(actual['total']['rows'], [[1]])
        self.assertEqual(actual['optional']['rows'], [[-1, 0], [1, 1], [2, 0]])
        self.assertEqual(actual['defaults']['rows'], [[-1, 99], [1, 1], [2, 99]])

    def test_existing_relation_default_is_not_a_source_predicate_guarantee(self):
        commands = [command.replace('CREATE REL TABLE I(FROM Person TO Tag)',
                                    'CREATE REL TABLE I(FROM Person TO Tag,v INT64 DEFAULT 99)')
                    for command in groups.graph()]
        commands += ['MATCH(p:Person),(t:Tag) WHERE p.id=3 AND t.id=2 CREATE(p)-[:I]->(t)']
        source = ("MATCH(p:Person)-[e:I]->(t:Tag),(m:Message:Reply)-[:C]->(p),(m)-[:T]->(t) "
                  "WHERE t.name='chosen' RETURN p.id,t.id,count(DISTINCT m)")
        original = source.replace('RETURN p.id,t.id,count(DISTINCT m)',
            'RETURN p.id AS person,t.id AS tag,count(DISTINCT m) AS n ORDER BY person,tag')
        baseline = self.execute(commands, dict(original=original), False)
        actual = self.execute(commands + ['FILL I(v) FROM (' + source + ')'],
            dict(original=original, unqualified="MATCH(p:Person)-[e:I]->(t:Tag) WHERE t.name='other' "
                                                'RETURN p.id AS person,t.id AS tag,e.v AS n'), True)
        self.assertEqual(actual['original'], baseline['original'])
        self.assertEqual(actual['original']['rows'], [[1, 1, 3], [2, 1, 1]])
        self.assertEqual(actual['unqualified']['rows'], [[3, 2, 99]])

    def test_optional_query_keeps_null_and_duplicate_outer_groups(self):
        original = ('MATCH(o:Outer),(t:Tag),(p:Person) WITH o,t,p OPTIONAL MATCH ' + groups.PATTERN +
                    'RETURN t.id AS tag,p.id AS person,count(DISTINCT m) AS n ORDER BY tag,person')
        baseline = self.execute(groups.graph(), dict(original=original), False)
        actual = self.execute(groups.graph() + ['CREATE REL TABLE Pair(FROM Tag TO Person,v INT64)'] +
                              groups.candidate()['fills'], dict(original=original), True)
        self.assertEqual(actual, baseline)
        self.assertEqual(actual['original']['rows'],
            [[1, 1, 2], [1, 2, 1], [1, 3, 0], [2, 1, 0], [2, 2, 0], [2, 3, 0],
             [3, 1, 0], [3, 2, 0], [3, 3, 0]])


if __name__ == '__main__':
    unittest.main()
