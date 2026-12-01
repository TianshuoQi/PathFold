"""Recursive endpoint sets may cross transparent stages to a set consumer.

The source contains duplicate recursive witnesses. Tests require both typed
branches, keep OPTIONAL anti-join semantics, and reject multiplicity observers.
"""
import json
import os
from pathlib import Path
import subprocess
import tempfile
import unittest

from tests.unittest import test_production_rewrite_probe as probe_tests
from myscripts.index_runtime_batches import runner_environment

ROOT = Path(__file__).resolve().parents[2]
PROBE = Path(os.environ.get('NEUG_REWRITE_PROBE', ROOT / 'build/examples/cpp/check_index_rewrites'))
RUNNER = Path(os.environ.get('NEUG_REWRITE_FIXTURE', ROOT / 'build/tests/unittest/index_rewrite_fixture_runner'))
PATTERN = 'MATCH (x:A)-[:R]->(hidden:B)<-[:P*0..]-(y:B:C) '
TAIL = ('WITH x,y OPTIONAL MATCH(x)-[blocked:E]->(y) '
        'WITH x,y,blocked WHERE blocked IS NULL '
        'RETURN x.id AS a,count(DISTINCT y) AS n ORDER BY a')


def schema():
    vertices = [dict(type_id=i, type_name=name, primary_keys=['id'], properties=[dict(
        property_id=0, property_name='id', property_type=dict(primitive_type='DT_SIGNED_INT64'))])
        for i, name in enumerate(('A', 'B', 'C', 'Outer'))]
    triples = [('R', 'A', 'B'), ('P', 'C', 'B'), ('P', 'C', 'C'),
               ('E', 'A', 'B'), ('E', 'A', 'C'),
               ('ShortcutAB', 'A', 'B'), ('ShortcutAC', 'A', 'C')]
    edges = []
    for name in dict.fromkeys(t[0] for t in triples):
        edges.append(dict(type_id=len(edges), type_name=name, properties=[],
            vertex_type_pair_relations=[dict(source_vertex=s, destination_vertex=t, relation='MANY_TO_MANY')
                                        for n,s,t in triples if n == name]))
    return dict(schema=dict(vertex_types=vertices, edge_types=edges))


def candidate(branches=('B', 'C')):
    return dict(id='recursive-set', relations=['ShortcutA'+t for t in branches], properties=[],
        fills=[f'FILL ShortcutA{t}() FROM (MATCH(a:A)-[:R]->(h:B), '
               '(c:B:C)-[:P*0..]->(h) WITH a AS source,c AS target '
               f"WHERE label(source)='A' AND label(target)='{t}' RETURN source,target)"
               for t in branches])


@unittest.skipUnless(PROBE.is_file(), 'build metadata rewrite probe first')
class RecursiveDeferredSetMetadata(unittest.TestCase):
    def check(self, query, branches=('B','C')):
        with tempfile.TemporaryDirectory(prefix='neug-deferred-set-metadata-') as folder:
            folder = Path(folder)
            import yaml
            (folder/'schema.yaml').write_text(yaml.safe_dump(schema(), sort_keys=False))
            (folder/'input.json').write_text(json.dumps(dict(candidates=[candidate(branches)],
                queries=[dict(id='original',cypher=query)])))
            env=runner_environment(implicit_rewrite=True)
            proc=subprocess.run([str(PROBE),'--schema',str(folder/'schema.yaml'),
                '--input',str(folder/'input.json'),'--output',str(folder/'output.json'),'--compile-only'],
                env=env,capture_output=True,text=True,timeout=60)
            self.assertEqual(proc.returncode,0,proc.stderr)
            output=json.loads((folder/'output.json').read_text())
            row=output['queries'][0]
            self.assertTrue(row['planned'],row)
            self.assertEqual(row['columns'],row['baseline_columns'])
            return row

    def test_optional_filter_then_distinct_count_reads_complete_recursive_family(self):
        row=self.check(PATTERN+TAIL)
        self.assertTrue(row['automatic_rewrite_success'],row)
        self.assertEqual({r['table'] for r in row['introduced_reads']},{'ShortcutAB','ShortcutAC'})

    def test_multiple_transparent_projections_and_duplicate_outer_inputs(self):
        row=self.check('MATCH (outer:Outer) WITH outer '+PATTERN+
            'WITH x,y,outer WITH x,y,outer.id AS k '
            'RETURN x.id AS a,count(DISTINCT y) AS n ORDER BY a')
        self.assertTrue(row['automatic_rewrite_success'],row)

    def test_nonlocal_distinct_projection_is_a_set_consumer(self):
        row=self.check(PATTERN+'WITH x,y WITH x,y.id AS b RETURN DISTINCT x.id,b')
        self.assertTrue(row['automatic_rewrite_success'],row)

    def test_bag_observers_and_hidden_witnesses_do_not_acquire_the_proof(self):
        tails=[
            'WITH x,y RETURN x.id,count(y) AS n',
            'WITH x,y LIMIT 1 RETURN x.id,count(DISTINCT y) AS n',
            'WITH x,y ORDER BY y.id RETURN x.id,count(DISTINCT y) AS n',
            'WITH x,count(y) AS n RETURN DISTINCT x.id,n',
            'WITH x,y,hidden RETURN DISTINCT x.id,hidden.id',
            'WITH x,y UNWIND [1,2] AS k RETURN x.id,count(DISTINCT y) AS n',
            'WITH x,y RETURN x.id,sum(DISTINCT y.id) AS n',
        ]
        for tail in tails:
            with self.subTest(tail=tail):
                self.assertFalse(self.check(PATTERN+tail)['automatic_rewrite_success'])

    def test_incomplete_typed_family_and_optional_source_still_decline(self):
        self.assertFalse(self.check(PATTERN+TAIL,branches=('C',))['automatic_rewrite_success'])
        query='MATCH(x:A) OPTIONAL MATCH(x)-[:R]->(hidden:B)<-[:P*0..]-(y:B:C) '+TAIL
        self.assertFalse(self.check(query)['automatic_rewrite_success'])


def graph():
    commands=['CREATE NODE TABLE '+t+'(id INT64 PRIMARY KEY)' for t in ('A','B','C','Outer')]
    commands += ['CREATE REL TABLE R(FROM A TO B)',
        'CREATE REL TABLE P(FROM C TO B,FROM C TO C)',
        'CREATE REL TABLE E(FROM A TO B,FROM A TO C)',
        'CREATE(:A{id:1}),(:A{id:2}),(:B{id:10}),(:C{id:10}),(:C{id:11}),(:C{id:99})',
        'CREATE(:Outer{id:1}),(:Outer{id:2})',
        'MATCH(a:A),(b:B) WHERE a.id=1 AND b.id=10 CREATE(a)-[:R]->(b)',
        'MATCH(a:C),(b:B) WHERE a.id=10 AND b.id=10 CREATE(a)-[:P]->(b)',
        'MATCH(a:C),(b:B) WHERE a.id=10 AND b.id=10 CREATE(a)-[:P]->(b)',
        'MATCH(a:C),(b:C) WHERE a.id=11 AND b.id=10 CREATE(a)-[:P]->(b)',
        'MATCH(a:A),(b:C) WHERE a.id=1 AND b.id=11 CREATE(a)-[:E]->(b)']
    return commands


@unittest.skipUnless(RUNNER.is_file(), 'build execution fixture runner first')
class RecursiveDeferredSetExecution(unittest.TestCase):
    def run_fixture(self, commands, queries, implicit):
        with tempfile.TemporaryDirectory(prefix='neug-deferred-set-rows-') as folder:
            p=Path(folder);(p/'input.json').write_text(json.dumps(dict(commands=commands,queries=queries)))
            proc=subprocess.run([str(RUNNER),str(p/'input.json'),str(p/'output.json')],
                env=runner_environment(implicit_rewrite=implicit),capture_output=True,text=True,timeout=60)
            self.assertEqual(proc.returncode,0,proc.stderr)
            result=json.loads((p/'output.json').read_text())['queries']
            self.assertTrue(all(r['ok'] for r in result),result)
            return result

    def test_original_rows_keep_parallel_paths_null_extension_and_typed_equal_ids(self):
        queries=[dict(id='optional',cypher=PATTERN+TAIL),
            dict(id='duplicate-outer',cypher='MATCH(outer:Outer) WITH outer '+PATTERN+TAIL),
            dict(id='bag',cypher=PATTERN+'WITH x,y RETURN x.id AS a,count(y) AS n ORDER BY a')]
        baseline=self.run_fixture(graph(),queries,False)
        commands=graph()+['CREATE REL TABLE ShortcutAB(FROM A TO B)',
                          'CREATE REL TABLE ShortcutAC(FROM A TO C)']+candidate()['fills']
        actual=self.run_fixture(commands,queries,True)
        self.assertEqual(baseline,actual)
        self.assertEqual(actual[0]['rows'],[[1,2]])
        self.assertEqual(actual[1]['rows'],[[1,2]])
        self.assertEqual(actual[2]['rows'],[[1,5]])


if __name__=='__main__':unittest.main()
