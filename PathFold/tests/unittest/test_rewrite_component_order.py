"""Connectivity repair must not reorder MATCH graphs that remain connected."""
import json
import os
from pathlib import Path
import subprocess
import tempfile
import unittest

import yaml

from myscripts.index_runtime_batches import runner_environment
from tests.unittest import test_complete_filtered_group_rewrite as groups
from tests.unittest import test_endpoint_rewrite_metadata as endpoints


ROOT = Path(__file__).resolve().parents[2]
PROBE = Path(os.environ.get('NEUG_REWRITE_PROBE', ROOT / 'build/examples/cpp/check_index_rewrites'))
RUNNER = Path(os.environ.get('NEUG_REWRITE_FIXTURE', ROOT / 'build/tests/unittest/index_rewrite_fixture_runner'))
PREFIX = ("MATCH(p:Person)<-[:C]-(m:Message:Reply)-[:T]->(t:Tag) "
          "WHERE m.score>5 AND t.name='chosen' WITH p,t,count(DISTINCT m) AS n ")
OPTIONAL = ("OPTIONAL MATCH(p)-[:K]-(friend:Person)<-[:C]-(other:Message:Reply)-[:T]->(t) ")


def query(isolated=False):
    return (PREFIX + OPTIONAL + (',(o:Outer),(o2:Outer) ' if isolated else '') +
            'WHERE other.score>7 RETURN p.id AS person,t.id AS tag,n,'
            'count(DISTINCT friend) AS friends ORDER BY person,tag')


def schema():
    value = groups.schema()
    edges = value['schema']['edge_types']
    edges.append(dict(type_id=len(edges), type_name='K', properties=[],
        vertex_type_pair_relations=[dict(source_vertex='Person', destination_vertex='Person',
                                        relation='MANY_TO_MANY')]))
    return value


def trace_events(output):
    frames = {}
    for line in output.splitlines():
        if 'INDEX_REWRITE_SEARCH_TRACE_CAPTURE_ERROR' in line:
            raise AssertionError(line)
        if 'INDEX_REWRITE_SEARCH_TRACE_PART ' not in line:
            continue
        frame = json.loads(line.split('INDEX_REWRITE_SEARCH_TRACE_PART ', 1)[1])
        key = (frame['prepare_id'], frame['event_number'])
        parts = frames.setdefault(key, {})
        if frame['part'] in parts:
            raise AssertionError('duplicate trace fragment')
        parts[frame['part']] = frame
    result = []
    for key, parts in sorted(frames.items()):
        first = parts[0]
        if set(parts) != set(range(first['parts'])):
            raise AssertionError('incomplete trace')
        encoded = bytes.fromhex(''.join(parts[i]['payload_hex'] for i in range(first['parts'])))
        if len(encoded) != first['total_bytes']:
            raise AssertionError('truncated trace')
        event = json.loads(encoded)
        if (event['prepare_id'], event['event_number']) != key:
            raise AssertionError('trace identity mismatch')
        result.append(event)
    return result


def matches(event):
    return [clause for single in event['bound_statement']['single_queries']
            for part in single['parts'] for clause in part['reading_clauses']
            if clause['kind'] == 'MATCH']


def graph_order(clause):
    return [([node['uid'] for node in graph['nodes']],
             [edge['uid'] for edge in graph['relationships']])
            for graph in clause['graphs']]


@unittest.skipUnless(PROBE.is_file(), 'build check_index_rewrites first')
class RewriteComponentOrderMetadata(unittest.TestCase):
    def probe(self, declared, candidate, cypher):
        with tempfile.TemporaryDirectory(prefix='neug-component-order-') as directory:
            path = Path(directory)
            (path / 'schema.yaml').write_text(yaml.safe_dump(declared, sort_keys=False))
            (path / 'input.json').write_text(json.dumps(dict(candidates=[candidate],
                queries=[dict(id='original', cypher=cypher)])))
            env = runner_environment(implicit_rewrite=True)
            env['NEUG_INDEX_REWRITE_SEARCH_TRACE'] = '1'
            process = subprocess.run([str(PROBE), '--compile-only', '--schema',
                str(path / 'schema.yaml'), '--input', str(path / 'input.json'), '--output',
                str(path / 'output.json')], env=env, capture_output=True, text=True, timeout=60)
            self.assertEqual(process.returncode, 0, process.stderr)
            report = json.loads((path / 'output.json').read_text())
            self.assertTrue(report['candidates'][0]['registered'], report)
            checked = report['queries'][0]
            self.assertTrue(checked['planned'], checked)
            self.assertTrue(checked['index_rewrite_search']['complete'], checked)
            self.assertEqual(checked['index_rewrite_search']['failures'], 0, checked)
            self.assertEqual(checked['columns'], checked['baseline_columns'])
            branches = [event for event in trace_events(process.stdout + process.stderr)
                        if event['event'] == 'bound_branch']
            if not branches:
                # With no statistics, prepare takes the single rewrite route;
                # its typed before/after capture covers the same binder pass.
                self.assertTrue(checked['automatic_rewrite_success'],
                                checked.get('failure_stage'))
                trace = checked['bound_rewrite_trace']
                branches = [dict(prefix=[], bound_statement=trace['before']),
                            dict(prefix=['applied'], bound_statement=trace['after'])]
            self.assertTrue(any(event['prefix'] for event in branches))
            return branches

    def assert_optional_preserved(self, isolated):
        branches = self.probe(schema(), groups.candidate(), query(isolated))
        original = next(event for event in branches if not event['prefix'])
        optional = next(clause for clause in matches(original) if clause['optional'])
        self.assertEqual(len(optional['graphs']), 3 if isolated else 1)
        rewritten = [event for event in branches if event['prefix']]
        for event in rewritten:
            actual = next(clause for clause in matches(event) if clause['optional'])
            # These exact graph expressions were untouched by the earlier count
            # replacement. Keep their binding order as well as their filters.
            self.assertEqual(graph_order(actual), graph_order(optional), event['prefix'])
            self.assertEqual(actual['predicate'], optional['predicate'])

    def test_rewriting_earlier_count_preserves_unmodified_optional_order(self):
        self.assert_optional_preserved(False)

    def test_unmodified_optional_keeps_two_distinct_isolated_components(self):
        self.assert_optional_preserved(True)

    def test_removed_functional_edge_repairs_two_remaining_components(self):
        index = endpoints.endpoint_candidate('Person',
            '(p:Person)-[:Person_isLocatedIn_City]->(c:City)',
            'p.PersonId', ['c.CityId'])
        cypher = ('MATCH(f:Forum)-[:Forum_hasMember_Person]->(p:Person)'
                  '-[:Person_isLocatedIn_City]->(c:City)'
                  '-[:City_isPartOf_Country]->(country:Country) RETURN count(*) AS n')
        branches = self.probe(endpoints.endpoint_schema('Person'), index, cypher)
        original = next(event for event in branches if not event['prefix'])
        self.assertEqual(len(matches(original)[0]['graphs']), 1)
        checked = 0
        for event in branches:
            if not event['prefix']:
                continue
            clause = matches(event)[0]
            graphs = clause['graphs']
            self.assertEqual(len(graphs), 2)
            self.assertEqual({frozenset(node['raw'] for node in graph['nodes']) for graph in graphs},
                             {frozenset({'f', 'p'}), frozenset({'c', 'country'})})
            self.assertTrue(all(len(graph['relationships']) == 1 for graph in graphs))
            # The stored-key equality still joins the recovered boundary node.
            self.assertIn('iv_key0', json.dumps(clause['predicate']))
            checked += 1
        self.assertGreater(checked, 0)


@unittest.skipUnless(RUNNER.is_file(), 'build index_rewrite_fixture_runner first')
class RewriteComponentOrderExecution(unittest.TestCase):
    execute = groups.CompleteFilteredGroupExecution.execute

    def test_presence_filter_keeps_only_qualified_residual_group_identities(self):
        commands = [
            'CREATE NODE TABLE A(id INT64,present BOOL DEFAULT false,PRIMARY KEY(id))',
            'CREATE NODE TABLE B(id INT64,name STRING,PRIMARY KEY(id))',
            'CREATE NODE TABLE C(id INT64,PRIMARY KEY(id))',
            'CREATE REL TABLE S(FROM A TO B)',
            'CREATE REL TABLE T(FROM A TO C)',
            'CREATE(:A{id:1}),(:A{id:2}),(:A{id:3}),(:A{id:4})',
            "CREATE(:B{id:1,name:'Country'}),(:B{id:2,name:'Other'})",
            'CREATE(:C{id:1}),(:C{id:2})',
            'MATCH(a:A),(b:B) WHERE a.id=b.id CREATE(a)-[:S]->(b)',
        ]
        for person, item in [(1, 1), (1, 1), (2, 1), (2, 2), (3, 1), (3, 2), (4, 2)]:
            commands.append(f'MATCH(a:A),(c:C) WHERE a.id={person} AND c.id={item} '
                            'CREATE(a)-[:T]->(c)')
        prefix = "MATCH(x:A)-[:S]->(y:B),(x)-[:T]->(m:C) WHERE y.name='Country' "
        queries = {
            'anchor': prefix + 'RETURN x.id AS id,count(DISTINCT m) AS n ORDER BY id',
            'residual': prefix + 'MATCH(returned:A)-[:T]->(m) '
                        'RETURN returned.id AS id,count(DISTINCT m) AS n ORDER BY id',
        }
        baseline = self.execute(commands, queries, False)
        actual = self.execute(commands + [
            "FILL A(present) FROM (MATCH(a:A)-[:S]->(b:B) WHERE b.name='Country' "
            'RETURN DISTINCT a.id,true)',
        ], queries, True)
        self.assertEqual(actual, baseline)
        self.assertEqual(actual['anchor']['rows'], [[1, 1]])
        self.assertEqual(actual['residual']['rows'], [[1, 1], [2, 1], [3, 1]])

    def test_optional_nulls_duplicate_paths_typed_ids_and_outer_rows(self):
        commands = groups.graph() + ['CREATE REL TABLE K(FROM Person TO Person)',
            'MATCH(a:Person),(b:Person) WHERE a.id=1 AND b.id=2 CREATE(a)-[:K]->(b)',
            'MATCH(a:Person),(b:Person) WHERE a.id=1 AND b.id=2 CREATE(a)-[:K]->(b)',
            'CREATE(:Message{id:13,score:9})',
            'MATCH(m:Message),(p:Person) WHERE m.id=13 AND p.id=3 CREATE(m)-[:C]->(p)',
            'MATCH(m:Message),(t:Tag) WHERE m.id=13 AND t.id=1 CREATE(m)-[:T]->(t)']
        queries = {'optional': query(), 'isolated-outer': query(True),
                   'stronger-filter': query().replace('other.score>7', 'other.score>50'),
                   'empty': query().replace("t.name='chosen'", "t.name='absent'")}
        baseline = self.execute(commands, queries, False)
        actual = self.execute(commands + ['CREATE REL TABLE Pair(FROM Tag TO Person,v INT64)'] +
                              groups.candidate()['fills'], queries, True)
        self.assertEqual(actual, baseline)
        self.assertEqual(actual['optional']['rows'], [[1, 1, 2, 1], [2, 1, 1, 1], [3, 1, 1, 0]])
        self.assertEqual(actual['isolated-outer']['rows'], actual['optional']['rows'])
        self.assertEqual(actual['stronger-filter']['rows'],
                         [[1, 1, 2, 0], [2, 1, 1, 0], [3, 1, 1, 0]])
        self.assertEqual(actual['empty']['rows'], [])


if __name__ == '__main__':
    unittest.main()
