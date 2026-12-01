"""Automatic producer elimination on a non-BI graph, including real FILLs."""
import copy
import hashlib
import json
from pathlib import Path
import subprocess
import tempfile
import unittest

import yaml

from myscripts import automatic_index_pipeline as pipeline
from myscripts import estimate_joint_index_plans as joint
from myscripts import measure_index_runtime as runtime
from myscripts.index_candidate_refinements import assign_candidate_ids
from myscripts.index_native_materialization import native_realizations


ROOT = Path(__file__).resolve().parents[2]
ENGINE = ROOT / 'build/examples/cpp/enumerate_bi_history'
RUNNER = ROOT / 'build/examples/cpp/benchmark_index_queries'
PRODUCER = ('MATCH(a:STOP)-[:LINK]->(b:STOP) '
            'OPTIONAL MATCH(a)-[:SEES]->(o:OBSERVATION) '
            'WITH a,b,count(o) AS n RETURN a,b,cast(n+1,\'DOUBLE\') AS score')
UPDATE = ('MATCH(a:STOP)-[r:LINK]->(b:STOP) '
          'OPTIONAL MATCH(a)-[:SEES]->(o:OBSERVATION) '
          'WITH a,b,r,count(o) AS n SET r.score=cast(n+1,\'DOUBLE\')')
CONSUMER = ('MATCH(a:STOP {id:$start}),(b:STOP {id:$end}) '
            'OPTIONAL MATCH(a)-[p:LINK* WSHORTEST(score)(r,n | WHERE r.score<100.0)]-(b) '
            'RETURN CASE WHEN p IS NULL THEN -1.0 ELSE cost(p) END AS distance')


def fixture(folder):
    prop = {'property_id': 0, 'property_name': 'id',
            'property_type': {'primitive_type': 'DT_SIGNED_INT64'}}
    schema = {'name': 'producer_generic', 'schema': {
        'vertex_types': [{'type_id': i, 'type_name': name, 'properties': [prop], 'primary_keys': ['id']}
                         for i, name in enumerate(('STOP', 'OBSERVATION'))],
        'edge_types': [{'type_id': i, 'type_name': name, 'properties': [],
                        'vertex_type_pair_relations': [{'source_vertex': 'STOP', 'destination_vertex': target,
                                                        'relation': 'MANY_TO_MANY'}]}
                       for i, (name, target) in enumerate((('LINK', 'STOP'), ('SEES', 'OBSERVATION')))]}}
    path = folder / 'schema.yaml'
    path.write_text(yaml.safe_dump(schema, sort_keys=False))
    (folder / 'producer-update.cypher').write_text(UPDATE)
    source = {'id': 'compute-edge-score', 'role': 'computation_source', 'depends_on': [],
              'cypher': PRODUCER, 'parameter_types': {}, 'workload_query_ids': ['route-request'],
              'computation_source_spec': {'provenance': {'file': 'producer-update.cypher',
                  'sha256': hashlib.sha256(UPDATE.encode()).hexdigest()},
                  'catalog_projections': [{'kind': 'edge', 'relationship_type': 'LINK', 'property': 'score',
                                          'type': 'DOUBLE', 'key_columns': [0, 1], 'value_column': 2}]}}
    consumer = {'id': 'route-request', 'cypher': CONSUMER, 'parameter_types': {'start': 'INT64', 'end': 'INT64'},
                'computation_source_query_ids': [source['id']]}
    job = {'schema': str(path), 'queries': [source, consumer],
           'constraints': {'relationships': [{'types': ['LINK'], 'unique_endpoints': True}]},
           'limits': {'prefixes': True, 'columns': 4, 'views': 2},
           'carriers': [{'kind': 'edge', 'relationship_type': 'LINK', 'source_labels': ['STOP'],
                         'destination_labels': ['STOP'], 'unique_key': True, 'covers_all_keys': False,
                         'preserves_null': True, 'preserves_group_presence': True}]}
    ip, op = folder / 'input.json', folder / 'output.json'
    ip.write_text(json.dumps(job))
    result = subprocess.run([str(ENGINE), str(ip), str(op)], text=True, capture_output=True, timeout=30)
    if result.returncode:
        raise AssertionError(result.stdout + result.stderr)
    enumeration = assign_candidate_ids(json.loads(op.read_text()))
    enumeration['input'] = job
    native, accesses, builds, rejected = native_realizations(enumeration, {'STOP': 'id', 'OBSERVATION': 'id'})
    if rejected:
        raise AssertionError(rejected)
    candidates = {c['id']: c for c in native['candidates']}
    accepted = []
    for use in native['uses']:
        if use['source'].rsplit('/', 2)[0] != source['id']:
            continue
        try:
            rendered = pipeline.materialized_source_consumer(native, consumer, {source['id']: [use]},
                                                             candidates, accesses, [source['id']])
            accepted.append((use, rendered))
        except ValueError:
            pass
    if len(accepted) != 1:
        raise AssertionError('Expected exactly one complete native producer; got ' + str(len(accepted)))
    return native, accesses, builds, candidates, accepted[0][0], accepted[0][1]


class ScopedWeightReadTests(unittest.TestCase):
    def test_weight_and_path_filter_change_together_but_strings_and_comments_do_not(self):
        query = CONSUMER + " // score and r.score stay comments"
        result = pipeline.replace_weight_reads(query, 'LINK', 'score', 'auto')
        self.assertIn('WSHORTEST(`auto`)', result)
        self.assertIn('r.`auto`<100.0', result)
        self.assertTrue(result.endswith('// score and r.score stay comments'))

    def test_other_relationship_types_and_unscoped_property_reads_are_rejected(self):
        queries = [CONSUMER.replace(':LINK*', ':OTHER*'), CONSUMER.replace(':LINK*', ':LINK|OTHER*'),
                   CONSUMER.replace(':LINK*', '*'), CONSUMER.replace('r.score', 'n.score'),
                   CONSUMER + ' WITH 1 AS x MATCH(:STOP)-[other:OTHER]->(:STOP) RETURN other.score']
        for query in queries:
            with self.subTest(query=query), self.assertRaises(ValueError):
                pipeline.replace_weight_reads(query, 'LINK', 'score', 'auto')

    def test_maps_dynamic_lookups_and_graph_outputs_cannot_survive_producer_elimination(self):
        prefix = ('MATCH(a:STOP)-[x:LINK]->(b:STOP) '
                  'OPTIONAL MATCH(a)-[p:LINK* WSHORTEST(score)]-(b) ')
        queries = [prefix.replace('[x:LINK]', '[x:LINK {score:2.0}]') + 'RETURN cost(p)',
                   prefix.replace('[x:LINK]', "[x:LINK {'score':2.0}]") + 'RETURN cost(p)',
                   prefix.replace('[x:LINK]', '[x:LINK {`score`:2.0}]') + 'RETURN cost(p)',
                   prefix + "RETURN cost(p),x['score']",
                   prefix + 'RETURN cost(p),x[$property]',
                   prefix + 'RETURN cost(p),properties(x)',
                   prefix + 'RETURN cost(p),keys(x)',
                   prefix + 'RETURN cost(p),x', prefix + 'RETURN cost(p),p',
                   prefix + 'RETURN cost(p),collect(x)',
                   prefix + 'RETURN cost(p),relationships(p)',
                   prefix + 'WITH p,x AS saved RETURN cost(p),saved',
                   prefix + 'RETURN *']
        for query in queries:
            with self.subTest(query=query), self.assertRaises(ValueError):
                pipeline.replace_weight_reads(query, 'LINK', 'score', 'auto')


@unittest.skipUnless(ENGINE.is_file(), 'Build enumerate_bi_history')
class AutomaticPipelineTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        cls.addClassCleanup(cls.tmp.cleanup)
        cls.folder = Path(cls.tmp.name)
        cls.data = fixture(cls.folder)

    def prepare(self, data=None):
        enumeration, accesses, _, candidates, use, _ = data or self.data
        source, consumer = enumeration['input']['queries']
        return pipeline.materialized_source_consumer(enumeration, consumer, {source['id']: [use]},
                                                     candidates, accesses, [source['id']])

    def test_automatic_final_source_has_one_complete_consumer_and_no_online_handoff(self):
        enumeration, access, _, candidates, use, rendered = self.data
        prepared = joint.prepare_joint_jobs(enumeration, candidates, access,
                                            {'compute-edge-score': {'work': 50}, 'route-request': {'work': 10}})
        self.assertEqual(prepared['pending_plans'], [], prepared['queries'])
        self.assertEqual(len(prepared['unpriced_pipeline_proposals']), 1, prepared['queries'])
        proposal = prepared['unpriced_pipeline_proposals'][0]
        self.assertEqual(proposal['requires'], use['candidate_ids'])
        self.assertNotIn('baseline', proposal)
        self.assertNotIn('cost', proposal)
        self.assertEqual(len(proposal['evidence']['components']), 1)
        component = proposal['evidence']['components'][0]
        self.assertEqual(component['owner'], 'route-request')
        job = next(j for j in prepared['diagnostic_jobs'] if j['id'] == component['job_id'])
        self.assertEqual(job['cypher'], rendered['cypher'])
        self.assertEqual(proposal['cost_scope'], 'unknown_until_complete_physical_request_measurement')
        raw = {'queries': [{'id': job['id'], 'ok': True}]}
        priced = joint.price_joint_jobs(prepared, raw, {}, None, lambda *_: {'work': 7})
        self.assertEqual(priced['alternatives'], [])
        self.assertEqual(priced['unpriced_pipeline_proposals'], prepared['unpriced_pipeline_proposals'])
        # A caller cannot promote diagnostic text by merely moving its record.
        changed = copy.deepcopy(prepared)
        changed['pending_plans'] = [copy.deepcopy(proposal)]
        rejected = joint.price_joint_jobs(changed, raw, {}, None, lambda *_: {'work': 7})
        self.assertEqual(rejected['alternatives'], [])
        self.assertIn('costs are unknown', rejected['failed_plans'][0]['reasons'][0])

    def test_producer_proof_cannot_be_reused_after_source_or_domain_mutation(self):
        for mutation in ('partial_prefix', 'changed_computation', 'keys', 'uniqueness', 'pending', 'parameter', 'orientation'):
            with self.subTest(mutation=mutation):
                data = copy.deepcopy(self.data)
                enumeration, _, _, candidates, use, _ = data
                source = enumeration['input']['queries'][0]
                candidate = candidates[use['candidate_ids'][0]]
                if mutation == 'partial_prefix':
                    use['replaced_through_part'] -= 1
                elif mutation == 'changed_computation':
                    candidate['source_query'] = candidate['source_query'].replace('n+1', 'n+2')
                elif mutation == 'keys':
                    source['computation_source_spec']['catalog_projections'][0]['key_columns'] = [1, 0]
                elif mutation == 'uniqueness':
                    enumeration['input']['constraints']['relationships'][0]['unique_endpoints'] = False
                elif mutation == 'pending':
                    candidate['validation']['source_binding'] = 'pending'
                elif mutation == 'parameter':
                    candidate['source_query'] = candidate['source_query'].replace('n+1', 'n+$value')
                else:
                    use['aliases'] = {binding: 'wrong' for binding in use['aliases']}
                with self.assertRaises(ValueError):
                    self.prepare(data)

    def test_original_update_is_loaded_only_from_hash_bound_provenance(self):
        enumeration = self.data[0]
        self.assertEqual(pipeline.original_producer_commands(enumeration, ['compute-edge-score'], self.folder), [UPDATE])
        changed = copy.deepcopy(enumeration)
        changed['input']['queries'][0]['computation_source_spec']['provenance']['sha256'] = 'wrong'
        with self.assertRaisesRegex(ValueError, 'hash mismatch'):
            pipeline.original_producer_commands(changed, ['compute-edge-score'], self.folder)

    def test_partial_typed_relationship_domain_cannot_supply_unrestricted_weight_reads(self):
        changed = copy.deepcopy(self.data)
        enumeration = changed[0]
        schema = yaml.safe_load(Path(enumeration['input']['schema']).read_text())
        schema['schema']['edge_types'][0]['vertex_type_pair_relations'].append(
            {'source_vertex': 'STOP', 'destination_vertex': 'OBSERVATION', 'relation': 'MANY_TO_MANY'})
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'branched-schema.yaml'
            path.write_text(yaml.safe_dump(schema))
            enumeration['input']['schema'] = str(path)
            with self.assertRaisesRegex(ValueError, 'typed endpoint branch'):
                self.prepare(changed)

    @unittest.skipUnless(RUNNER.is_file(), 'Build benchmark_index_queries')
    def test_real_native_fill_matches_original_online_producer_for_multiple_requests(self):
        enumeration, accesses, builds, _, use, rendered = self.data
        cid = use['candidate_ids'][0]
        commands = ['CREATE NODE TABLE STOP(id INT64,PRIMARY KEY(id))',
                    'CREATE NODE TABLE OBSERVATION(id INT64,PRIMARY KEY(id))',
                    'CREATE REL TABLE LINK(FROM STOP TO STOP,score DOUBLE)',
                    'CREATE REL TABLE SEES(FROM STOP TO OBSERVATION)',
                    'CREATE(:STOP {id:1}),(:STOP {id:2}),(:STOP {id:3}),(:STOP {id:4})',
                    'CREATE(:OBSERVATION {id:1}),(:OBSERVATION {id:2}),(:OBSERVATION {id:3})']
        for a, b in ((1, 2), (2, 3), (1, 3), (3, 1), (2, 2)):
            commands.append(f'MATCH(a:STOP {{id:{a}}}),(b:STOP {{id:{b}}}) CREATE(a)-[:LINK]->(b)')
        for a, observation in ((1, 1), (1, 2), (2, 3)):
            commands.append(f'MATCH(a:STOP {{id:{a}}}),(o:OBSERVATION {{id:{observation}}}) CREATE(a)-[:SEES]->(o)')
        commands += builds[cid]['commands']
        queries = []
        prepared = joint.prepare_joint_jobs(enumeration, self.data[3], accesses,
                                            {'compute-edge-score': {'work': 50}, 'route-request': {'work': 10}})
        proposal = prepared['unpriced_pipeline_proposals'][0]
        for a, b in ((1, 3), (3, 1), (2, 2), (1, 4)):
            params = {'start': a, 'end': b}
            request = pipeline.prepare_pipeline_request_jobs(enumeration, proposal, prepared['diagnostic_jobs'],
                        params, self.folder, request_id=f'{a}-{b}')
            for arm in ('baseline', 'automatic'):
                request[arm]['export_rows'] = True
                queries.append(request[arm])
        value, presence = accesses[cid]['value_properties'][0], accesses[cid]['presence_property']
        queries.append({'id': 'all-values', 'cypher': 'MATCH(a:STOP)-[r:LINK]->(b:STOP) RETURN a.id,b.id,r.score,r.'
                         + pipeline.ident(value) + ',r.' + pipeline.ident(presence) + ' ORDER BY a.id,b.id', 'export_rows': True})
        with tempfile.TemporaryDirectory() as directory:
            folder = Path(directory)
            database = folder / 'db'
            database.mkdir()
            (database / '.index-runtime-sandbox').write_text('owned generic pipeline fixture')
            raw = runtime.run_batch(RUNNER, database, queries, folder, 'requests', commands=commands,
                                    runs=2, warmup=1, timeout=45)
            self.assertEqual(raw['process_status'], 0, raw)
            result = {row['id']: row for row in raw['queries']}
            self.assertTrue(all(row['ok'] for row in result.values()), result)
            for a, b in ((1, 3), (3, 1), (2, 2), (1, 4)):
                baseline, automatic = result[f'{a}-{b}-baseline'], result[f'{a}-{b}-automatic']
                self.assertEqual(baseline['rows'], automatic['rows'])
                self.assertEqual(baseline['cost_scope'], 'sequential_complete_request')
                self.assertEqual(runtime.stable_signature(baseline), runtime.stable_signature(automatic))
            self.assertEqual(result['1-4-automatic']['rows'], [[-1.0]])
            self.assertEqual(len(result['all-values']['rows']), 5)
            self.assertTrue(all(row[2] == row[3] and row[4] for row in result['all-values']['rows']))


if __name__ == '__main__':
    unittest.main()
