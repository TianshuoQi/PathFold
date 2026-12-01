"""Real generic graph equivalence checks, one execution and no warmup.

Only temporary, explicitly owned graphs are written. These assertions verify
semantics, result types and carrier multiplicity; they are not speed evidence.
"""
import hashlib
import json
from pathlib import Path
import tempfile
import unittest

from myscripts import automatic_index_pipeline as pipeline
from myscripts import estimate_joint_index_plans as joint
from myscripts import measure_index_runtime as runtime
from myscripts.index_online_request_costs import compile_terminal_edge_update
from tests.unittest.test_automatic_index_pipeline import ENGINE, RUNNER, UPDATE, fixture


@unittest.skipUnless(ENGINE.is_file() and RUNNER.is_file(), 'Build existing enumeration and benchmark runners')
class OnlineRequestExecutionTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.temporary = tempfile.TemporaryDirectory()
        cls.addClassCleanup(cls.temporary.cleanup)
        cls.root = Path(cls.temporary.name)
        cls.data = fixture(cls.root)

    def execute_case(self, *, empty):
        enumeration, accesses, builds, candidates, use, _rendered = self.data
        source, _consumer = enumeration['input']['queries']
        edges = [] if empty else [(1, 2), (2, 3), (1, 3), (3, 1), (2, 2)]
        compiled = compile_terminal_edge_update(source, UPDATE, {
            'relationship_type': 'LINK', 'source_label': 'STOP', 'destination_label': 'STOP',
            'unique_endpoints': True, 'carrier_count': len(edges),
            'statistics_sha256': hashlib.sha256(json.dumps(edges).encode()).hexdigest()})
        cid = use['candidate_ids'][0]
        commands = ['CREATE NODE TABLE STOP(id INT64,PRIMARY KEY(id))',
                    'CREATE NODE TABLE OBSERVATION(id INT64,PRIMARY KEY(id))',
                    'CREATE REL TABLE LINK(FROM STOP TO STOP,score DOUBLE,visits INT64)',
                    'CREATE REL TABLE SEES(FROM STOP TO OBSERVATION)',
                    'CREATE(:STOP {id:1}),(:STOP {id:2}),(:STOP {id:3}),(:STOP {id:4})',
                    'CREATE(:OBSERVATION {id:1}),(:OBSERVATION {id:2}),(:OBSERVATION {id:3})']
        for a, b in edges:
            commands.append(f'MATCH(a:STOP {{id:{a}}}),(b:STOP {{id:{b}}}) '
                            'CREATE(a)-[:LINK {score:-99.0,visits:0}]->(b)')
        for a, observation in ((1, 1), (1, 2), (2, 3)):
            commands.append(f'MATCH(a:STOP {{id:{a}}}),(o:OBSERVATION {{id:{observation}}}) CREATE(a)-[:SEES]->(o)')
        commands.extend(builds[cid]['commands'])
        # The exact compiled and normalized outputs include graph identities.
        # A scalar diagnostic additionally exposes their endpoint/value mapping.
        normalized_scalar = source['cypher'].replace('RETURN a,b,', 'RETURN a.id AS source,b.id AS target,')
        normalized_scalar = normalized_scalar.rstrip().rstrip(';') + ' ORDER BY source,target'
        values = 'MATCH(a:STOP)-[r:LINK]->(b:STOP) RETURN a.id AS source,b.id AS target,r.score AS score ORDER BY source,target'
        counter = UPDATE[:UPDATE.index(' SET ')] + ' SET r.visits=r.visits+1'
        queries = [
            {'id': 'compiled-read', 'cypher': compiled['read_cypher'], 'export_rows': True},
            {'id': 'normalized-read', 'cypher': source['cypher'], 'export_rows': True},
            {'id': 'normalized-scalar', 'cypher': normalized_scalar, 'export_rows': True},
            {'id': 'assignment-multiplicity', 'online_commands': [counter], 'export_rows': True,
             'cypher': 'MATCH(a:STOP)-[r:LINK]->(b:STOP) RETURN a.id,b.id,r.visits ORDER BY a.id,b.id'},
            {'id': 'original-update-values', 'online_commands': [UPDATE], 'cypher': values, 'export_rows': True},
        ]
        prepared = joint.prepare_joint_jobs(enumeration, candidates, accesses,
                                             {'compute-edge-score': {'work': 50}, 'route-request': {'work': 10}})
        proposal = prepared['unpriced_pipeline_proposals'][0]
        pairs = [(1, 4)] if empty else [(1, 3), (3, 1), (2, 2), (1, 4)]
        for a, b in pairs:
            request = pipeline.prepare_pipeline_request_jobs(enumeration, proposal, prepared['diagnostic_jobs'],
                {'start': a, 'end': b}, self.root, request_id=f'{a}-{b}')
            baseline, automatic = request['baseline'], request['automatic']
            self.assertEqual(baseline['online_commands'], [UPDATE])
            self.assertEqual(automatic['online_commands'], [])
            baseline['export_rows'] = automatic['export_rows'] = True
            queries.extend([baseline,
                {'id': f'{a}-{b}-invalidate-original-score',
                 'online_commands': ['MATCH(a:STOP)-[r:LINK]->(b:STOP) SET r.score=-99.0'],
                 'cypher': 'RETURN 1 AS reset_complete', 'export_rows': True},
                automatic])
        value, presence = accesses[cid]['value_properties'][0], accesses[cid]['presence_property']
        queries.append({'id': 'full-native-values', 'export_rows': True,
            'cypher': 'MATCH(a:STOP)-[r:LINK]->(b:STOP) RETURN a.id,b.id,r.' + pipeline.ident(value)
                      + ',r.' + pipeline.ident(presence) + ',r.score ORDER BY a.id,b.id'})
        folder = self.root / ('empty' if empty else 'nonempty')
        folder.mkdir()
        database = folder / 'database'
        database.mkdir()
        (database / '.index-runtime-sandbox').write_text('Owned online-request semantic regression graph')
        raw = runtime.run_batch(RUNNER, database, queries, folder, 'equivalence', commands=commands,
                                runs=1, warmup=0, timeout=45)
        self.assertEqual(raw['process_status'], 0, raw)
        result = {row['id']: row for row in raw['queries']}
        self.assertEqual(set(result), {query['id'] for query in queries})
        self.assertTrue(all(row['ok'] for row in result.values()), result)
        for row in result.values():
            self.assertEqual(len(row['samples']), 1, row)
            self.assertEqual(row['samples'][0]['phase'], 'timed')
        expected = [] if empty else [[1, 2, 3.0], [1, 3, 3.0], [2, 2, 2.0], [2, 3, 2.0], [3, 1, 1.0]]
        self.assertEqual(result['normalized-scalar']['rows'], expected)
        self.assertEqual(result['original-update-values']['rows'], expected)
        self.assertEqual(result['normalized-scalar']['types'], result['original-update-values']['types'])
        # Array oneof tags in proto/response.proto: INT64=3, DOUBLE=6,
        # VERTEX=20 and EDGE=21. Check actual engine result representations.
        self.assertEqual(result['compiled-read']['types'], [21, 6])
        self.assertEqual(result['normalized-read']['types'], [20, 20, 6])
        self.assertEqual(result['normalized-scalar']['types'], [3, 3, 6])
        self.assertEqual(result['compiled-read']['samples'][0]['row_count'], len(edges))
        self.assertEqual(result['normalized-read']['samples'][0]['row_count'], len(edges))
        self.assertEqual(result['compiled-read']['types'][-1], result['normalized-read']['types'][-1])
        self.assertEqual(sorted(row[-1] for row in result['compiled-read']['rows']), sorted(row[-1] for row in expected))
        self.assertEqual(len({json.dumps(row[0], sort_keys=True) for row in result['compiled-read']['rows']}), len(edges))
        self.assertEqual(result['assignment-multiplicity']['rows'], [[a, b, 1] for a, b, _ in expected])
        self.assertEqual(result['full-native-values']['rows'], [[a, b, score, True, -99.0] for a, b, score in expected])
        for a, b in pairs:
            baseline, automatic = result[f'{a}-{b}-baseline'], result[f'{a}-{b}-automatic']
            self.assertEqual(runtime.stable_signature(baseline), runtime.stable_signature(automatic))
            self.assertEqual(baseline['rows'], automatic['rows'])
            self.assertEqual(baseline['cost_scope'], 'sequential_complete_request')
        self.assertEqual(result['1-4-automatic']['rows'], [[-1.0]])
        self.execution_evidence = {'case': 'empty' if empty else 'nonempty', 'carriers': len(edges),
            'compiled_types': result['compiled-read']['types'], 'normalized_types': result['normalized-read']['types'],
            'scalar_types': result['normalized-scalar']['types'], 'scalar_rows': expected,
            'consumers': {f'{a}-{b}': result[f'{a}-{b}-automatic']['rows'] for a, b in pairs}}

    def test_original_read_normalization_and_fill_with_zero_one_multiple_optional_matches(self):
        self.execute_case(empty=False)

    def test_empty_carrier_domain_has_zero_assignments_and_same_disconnected_consumer(self):
        self.execute_case(empty=True)


if __name__ == '__main__':
    unittest.main()
