"""Exercise only the standalone compiler metadata probe; no graph execution."""
import json
import os
from pathlib import Path
import subprocess
import tempfile
import unittest

import yaml


PROBE = Path(__file__).resolve().parents[2] / 'build/examples/cpp/check_index_rewrites'
ENUMERATOR = PROBE.with_name('enumerate_bi_history')


def schema():
    vertices = []
    for index, label in enumerate(('Person', 'City', 'Restaurant')):
        properties = [dict(property_id=0, property_name='id',
                           property_type=dict(primitive_type='DT_SIGNED_INT64'))]
        if label == 'Person':
            properties += [dict(property_id=i + 1, property_name=name,
                                property_type=dict(primitive_type='DT_SIGNED_INT64'))
                           for i, name in enumerate(('iv_count', 'iv_other'))]
        vertices.append(dict(type_name=label, type_id=index, properties=properties,
                             primary_keys=['id']))
    edges = [dict(type_name=name, type_id=i, properties=[], vertex_type_pair_relations=[
        dict(source_vertex=source, destination_vertex=target, relation='MANY_TO_MANY')])
        for i, (name, source, target) in enumerate((
            ('LIVES_IN', 'Person', 'City'), ('HAS_RESTAURANT', 'City', 'Restaurant'),
            ('BLOCKS', 'Person', 'Restaurant'), ('LIKES', 'Person', 'Restaurant')))]
    return dict(schema=dict(vertex_types=vertices, edge_types=edges))


def candidate(identity='anti', property_name='iv_count', negative=True):
    predicate = ('NOT ' if negative else '') + 'EXISTS { MATCH (a)-[:BLOCKS]->(c) }'
    return dict(id=identity, fills=[
        f'FILL Person({property_name}) FROM (MATCH '
        '(a:Person)-[:LIVES_IN]->(b:City)-[:HAS_RESTAURANT]->(c:Restaurant) '
        f'WHERE {predicate} RETURN a.id, count(*))'],
        properties=[dict(table='Person', property=property_name)])


def query(identity='original', predicate='NOT EXISTS { MATCH (x)-[:BLOCKS]->(z) }'):
    return dict(id=identity, cypher='MATCH '
        '(x:Person)-[:LIVES_IN]->(y:City)-[:HAS_RESTAURANT]->(z:Restaurant) '
        + ('WHERE ' + predicate + ' ' if predicate else '')
        + 'RETURN x.id AS person, count(*) AS n')


@unittest.skipUnless(PROBE.is_file(), 'build check_index_rewrites first')
class ProductionRewriteProbeTests(unittest.TestCase):
    def run_probe(self, candidates, queries, environment=None, compile_only=True,
                  declared_schema=None):
        with tempfile.TemporaryDirectory(prefix='pathfold-metadata-rewrite-') as folder:
            root = Path(folder)
            (root / 'schema.yaml').write_text(yaml.safe_dump(
                declared_schema if declared_schema is not None else schema(), sort_keys=False))
            (root / 'input.json').write_text(json.dumps(dict(candidates=candidates, queries=queries)))
            args = [str(PROBE), '--schema', str(root / 'schema.yaml'), '--input',
                    str(root / 'input.json'), '--output', str(root / 'output.json')]
            if compile_only:
                args.append('--compile-only')
            env = {k: v for k, v in os.environ.items() if k not in (
                'NEUG_DISABLE_INDEX_REWRITE', 'NEUG_INDEX_REWRITE_ALLOW_TARGETS')}
            env.update(environment or {})
            result = subprocess.run(args, env=env, text=True, capture_output=True)
            output = root / 'output.json'
            report = json.loads(output.read_text()) if output.exists() else None
            # No catalog checkpoint, BUILDING sidecar or graph files may appear.
            self.assertEqual(set(p.name for p in root.iterdir()),
                             {'schema.yaml', 'input.json'} | ({'output.json'} if report else set()))
            return result, report

    def test_original_query_is_discovered_and_contract_is_preserved(self):
        result, report = self.run_probe([candidate()], [query()])
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertTrue(report['complete'])
        self.assertTrue(report['all_candidates_covered'])
        self.assertEqual(report['covered_candidate_count'], report['raw_candidate_count'])
        self.assertFalse(report['opens_database'])
        self.assertFalse(report['executes_queries'])
        self.assertFalse(report['executes_fills'])
        checked = report['queries'][0]
        self.assertTrue(checked['automatic_rewrite_success'], checked)
        self.assertEqual(checked['candidate_ids'], ['anti'])
        self.assertEqual(checked['columns'], checked['baseline_columns'])
        self.assertIn('iv_count', {r.get('property') for r in checked['introduced_reads']})
        self.assertEqual(report['candidates'][0]['witness_queries'], ['original'])

    def test_polarity_unfiltered_and_hidden_filters_do_not_falsely_pass(self):
        queries = [query('opposite', 'EXISTS { MATCH (x)-[:BLOCKS]->(z) }'),
                   query('unfiltered', ''), query('hidden',
                   'NOT EXISTS { MATCH (x)-[:BLOCKS]->(z) } AND z.id > 10')]
        result, report = self.run_probe([candidate()], queries)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(report['covered_candidate_count'], 0)
        for checked in report['queries']:
            self.assertTrue(checked['planned'], checked)
            self.assertFalse(checked['automatic_rewrite_success'], checked)
            self.assertEqual(checked['failure_stage'], 'no_index_read')

    def test_explicit_property_reads_and_names_are_not_discovery_witnesses(self):
        queries = [dict(id='direct', cypher='MATCH (x:Person) RETURN x.iv_count AS n'),
                   dict(id='text', cypher="RETURN 'iv_count' AS iv_count"),
                   dict(id='join', cypher='MATCH (x:Person), (y:City) '
                        'WHERE x.iv_count = y.id RETURN count(*) AS n')]
        result, report = self.run_probe([candidate()], queries)
        self.assertEqual(result.returncode, 0, result.stderr)
        for checked in report['queries']:
            self.assertFalse(checked['automatic_rewrite_success'], checked)
            self.assertEqual(checked['failure_stage'], 'no_index_read')
        self.assertIn('iv_count', {read.get('property')
                                  for read in report['queries'][0]['baseline_semantic_reads']})
        self.assertIn('iv_count', {read.get('property')
                                  for read in report['queries'][2]['baseline_semantic_reads']})

    def test_whole_node_payload_does_not_hide_new_semantic_index_reads(self):
        # LSQB q6 / I-0e8b153b193181ac retains person3 across WITH. Its
        # baseline node payload contains every schema property, although only
        # the automatic rewrite evaluates the stored interest count.
        declared = dict(schema=dict(vertex_types=[dict(
            type_id=i, type_name=label, primary_keys=[label + 'Id'], properties=[dict(
                property_id=0, property_name=label + 'Id',
                property_type=dict(primitive_type='DT_SIGNED_INT64'))] + ([dict(
                    property_id=1, property_name='iv_count',
                    property_type=dict(primitive_type='DT_SIGNED_INT64'))]
                if label == 'Person' else []))
            for i, label in enumerate(('Person', 'Tag'))], edge_types=[dict(
                type_id=i, type_name=label, properties=[], vertex_type_pair_relations=[dict(
                    source_vertex='Person', destination_vertex=destination,
                    relation='MANY_TO_MANY')])
                for i, (label, destination) in enumerate((
                    ('Person_hasInterest_Tag', 'Tag'), ('Person_knows_Person', 'Person')))]))
        index = dict(id='interest', fills=[
            'FILL Person(iv_count) FROM ('
            'MATCH (n1:Person)-[:Person_hasInterest_Tag]->(n0:Tag) '
            'RETURN n1.PersonId, COUNT(n0))'],
            properties=[dict(table='Person', property='iv_count')])
        original = dict(id='q6', cypher=
            'MATCH (person3:Person)-[:Person_hasInterest_Tag]->(tag:Tag) '
            'WITH person3, count(tag) AS interestCount '
            'MATCH (person1:Person)-[:Person_knows_Person]-(person2:Person)'
            '-[:Person_knows_Person]-(person3) '
            'WHERE id(person1) <> id(person3) RETURN sum(interestCount) AS count')
        direct = dict(id='direct', cypher='MATCH (person3:Person) WITH person3 '
                      'RETURN sum(person3.iv_count) AS count')
        payload = dict(id='payload', cypher='MATCH (person3:Person) WITH person3 RETURN person3')
        result, report = self.run_probe([index], [original, direct, payload],
                                        declared_schema=declared)
        self.assertEqual(result.returncode, 0, result.stderr)
        checked = report['queries'][0]
        self.assertTrue(checked['automatic_rewrite_success'], checked)
        self.assertEqual(checked['requires'], ['interest'])
        self.assertEqual(checked['columns'], checked['baseline_columns'])
        self.assertNotIn('Person_hasInterest_Tag', checked['logical_plan'])
        properties = lambda reads: {read.get('property') for read in reads}
        self.assertIn('iv_count', properties(checked['baseline_reads']))
        self.assertNotIn('iv_count', properties(checked['baseline_semantic_reads']))
        self.assertIn('iv_count', properties(checked['semantic_reads']))
        self.assertIn('iv_count', properties(checked['introduced_reads']))
        for checked in report['queries'][1:]:
            self.assertTrue(checked['planned'], checked)
            self.assertFalse(checked['automatic_rewrite_success'], checked)
            self.assertEqual(checked['failure_stage'], 'no_index_read')
            self.assertEqual(checked['introduced_reads'], [])
        self.assertIn('iv_count', properties(report['queries'][1]['baseline_semantic_reads']))
        self.assertNotIn('iv_count', properties(report['queries'][2]['baseline_semantic_reads']))

    def test_multimatch_late_vertex_property_read_is_counted(self):
        # Reduced schema for the real Hetionet candidate I-4b2d07676acd760a.
        # The remaining CAUSES edge produces se as a graph handle; the index
        # value is fetched by PROJECTION, not by a scan/getV property list.
        declared = dict(schema=dict(vertex_types=[dict(
            type_id=i, type_name=label, primary_keys=['id'], properties=[dict(
                property_id=0, property_name='id',
                property_type=dict(primitive_type='DT_SIGNED_INT64'))] + ([dict(
                    property_id=1, property_name='iv_count',
                    property_type=dict(primitive_type='DT_SIGNED_INT64'))]
                if label == 'SideEffect' else []))
            for i, label in enumerate(('Compound', 'SideEffect', 'Disease'))], edge_types=[dict(
                type_id=i, type_name=label, properties=[], vertex_type_pair_relations=[dict(
                    source_vertex='Compound', destination_vertex=destination, relation='MANY_TO_MANY')])
                for i, (label, destination) in enumerate((
                    ('CAUSES_CcSE', 'SideEffect'), ('TREATS_CtD', 'Disease')))]))
        index = dict(id='late_count', fills=[
            'FILL SideEffect(iv_count) FROM ('
            'MATCH (n0:SideEffect)-[:CAUSES_CcSE]-(n1:Compound) '
            'MATCH (n1)-[:TREATS_CtD]-(n2:Disease) RETURN n0.id, count(*))'],
            properties=[dict(table='SideEffect', property='iv_count')])
        original = dict(id='original', cypher=
            'MATCH (c1:Compound)-[:CAUSES_CcSE]-(se:SideEffect) '
            'MATCH (se)-[:CAUSES_CcSE]-(c2:Compound) '
            'MATCH (c2)-[:TREATS_CtD]-(d:Disease) RETURN count(*) AS count')
        direct = dict(id='direct', cypher='MATCH (c1:Compound)-[:CAUSES_CcSE]-(se:SideEffect) '
                      'RETURN sum(se.iv_count) AS count')
        case_direct = dict(id='case_direct', cypher=
            'MATCH (c1:Compound)-[:CAUSES_CcSE]-(se:SideEffect) '
            'RETURN CASE WHEN se.id > 0 THEN se.iv_count ELSE 0 END AS count')
        result, report = self.run_probe([index], [original, direct, case_direct],
                                        declared_schema=declared)
        self.assertEqual(result.returncode, 0, result.stderr)
        checked = report['queries'][0]
        self.assertTrue(checked['automatic_rewrite_success'], checked)
        self.assertEqual(checked['requires'], ['late_count'])
        self.assertEqual(checked['columns'], checked['baseline_columns'])
        self.assertIn('EXTEND[', checked['logical_plan'])
        self.assertNotIn('TREATS_CtD', checked['logical_plan'])
        self.assertTrue(any(line.startswith('PROJECTION[') and 'se.iv_count' in line
                            for line in checked['logical_plan'].splitlines()), checked)
        # The implicit plan may start at the count predicate. The explicit
        # query below instead reads the same property after extending to se.
        direct_plan = report['queries'][1]['logical_plan'].splitlines()
        self.assertTrue(any('se.iv_count' in line for line in direct_plan if line.startswith('PROJECTION[')))
        self.assertFalse(any('iv_count' in line for line in direct_plan if line.startswith('SCAN_NODE_TABLE[')))
        self.assertIn('iv_count', {read.get('property') for read in checked['introduced_reads']})
        for checked in report['queries'][1:]:
            self.assertTrue(checked['planned'], checked)
            self.assertFalse(checked['automatic_rewrite_success'], checked)
            self.assertEqual(checked['failure_stage'], 'no_index_read')
            self.assertIn('iv_count', {read.get('property') for read in checked['baseline_reads']})

    def test_partial_branch_registration_rolls_back_and_keeps_denominator(self):
        broken = candidate()
        broken['fills'].append('FILL Missing(iv_count) FROM (MATCH (a:Person) RETURN a.id, count(*))')
        result, report = self.run_probe([broken], [query()])
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(report['raw_candidate_count'], 1)
        self.assertEqual(report['registered_candidate_count'], 0)
        self.assertEqual(report['covered_candidate_count'], 0)
        self.assertEqual(report['candidates'][0]['failure_stage'], 'register')
        self.assertEqual(report['candidates'][0]['index_entries'], [])
        self.assertEqual(report['queries'][0]['failure_stage'], 'no_index_read')
        self.assertNotIn('iv_count', report['queries'][0]['logical_plan'])

    def test_mapping_must_belong_to_newly_registered_fill(self):
        wrong = candidate()
        wrong['properties'][0]['property'] = 'id'
        result, report = self.run_probe([wrong], [query()])
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertFalse(report['candidates'][0]['registered'])
        self.assertIn('not owned', report['candidates'][0]['error'])
        self.assertFalse(report['queries'][0]['automatic_rewrite_success'])

    def test_duplicate_physical_ownership_cannot_certify_two_candidates(self):
        result, report = self.run_probe([candidate('first'), candidate('duplicate')], [query()])
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(report['raw_candidate_count'], 2)
        self.assertEqual(report['registered_candidate_count'], 1)
        self.assertEqual(report['covered_candidate_count'], 1)
        self.assertEqual(report['candidates'][1]['failure_stage'], 'register')
        self.assertFalse(report['candidates'][1]['covered'])
        self.assertEqual(report['queries'][0]['candidate_ids'], ['first'])

    def test_composite_read_keeps_all_witness_dependencies(self):
        first = query()['cypher']
        second = query(predicate='EXISTS { MATCH (x)-[:BLOCKS]->(z) }')['cypher']
        result, report = self.run_probe(
            [candidate('anti'), candidate('semi', 'iv_other', False)],
            [dict(id='both', cypher=first + ' UNION ALL ' + second)])
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertTrue(report['queries'][0]['automatic_rewrite_success'], report)
        self.assertEqual(report['queries'][0].get('requires'), ['anti', 'semi'], report)
        for registered in report['candidates']:
            self.assertEqual(registered['witness_contexts'], [dict(
                query_id='both', requires=['anti', 'semi'], catalog_candidate_ids=['anti', 'semi'])])

    def test_failed_candidate_does_not_hide_a_valid_candidate(self):
        broken = candidate('bad')
        broken['fills'].append('not a query')
        result, report = self.run_probe([broken, candidate('good')], [query()])
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(report['raw_candidate_count'], 2)
        self.assertEqual(report['registered_candidate_count'], 1)
        self.assertEqual(report['covered_candidate_count'], 1)
        self.assertFalse(report['all_candidates_covered'])
        self.assertEqual(report['queries'][0]['candidate_ids'], ['good'])

    def test_rewrite_environment_controls_cannot_produce_false_success(self):
        for env in ({'NEUG_DISABLE_INDEX_REWRITE': '1'},
                    {'NEUG_INDEX_REWRITE_ALLOW_TARGETS': 'Person.iv_count'}):
            with self.subTest(env=env):
                result, report = self.run_probe([candidate()], [query()], env)
                self.assertEqual(result.returncode, 1)
                self.assertFalse(report['complete'])
                self.assertEqual(report['failure_stage'], 'environment')
                self.assertEqual(report['raw_candidate_count'], 1)

    def test_compile_only_opt_in_is_required(self):
        result, report = self.run_probe([candidate()], [query()], compile_only=False)
        self.assertEqual(result.returncode, 2)
        self.assertIsNone(report)

    def test_parameter_types_bind_runtime_parameters_without_null_substitution(self):
        parameterized = query(predicate='NOT EXISTS { MATCH (x)-[:BLOCKS]->(z) } AND x.id > $min_id')
        parameterized['parameter_types'] = {'min_id': 'INT64'}
        unresolved = dict(parameterized, id='any', parameter_types={'min_id': 'ANY'})
        result, report = self.run_probe([candidate()], [parameterized, unresolved])
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(report['parameter_binding_mode'], 'runtime_type_declarations_without_values')
        for checked, expected in zip(report['queries'], ('INT64', 'ANY')):
            self.assertTrue(checked['automatic_rewrite_success'], checked)
            self.assertEqual(checked['inferred_parameter_types'], {'min_id': expected})
            self.assertIn('$min_id', checked['logical_plan'])
            self.assertIn('GREATER_THAN', checked['logical_plan'])
            self.assertEqual(checked['runtime_parameters'], checked['baseline_runtime_parameters'])
            self.assertTrue(checked['runtime_parameters'])
            self.assertTrue(all(p['name'] == 'min_id' and not p['has_compile_time_value']
                                for p in checked['runtime_parameters']))

    def test_parameter_declarations_reject_unused_and_incompatible_types(self):
        unused = dict(query(), parameter_types={'typo': 'INT64'})
        wrong = dict(query('wrong', 'NOT EXISTS { MATCH (x)-[:BLOCKS]->(z) } AND $condition'),
                     parameter_types={'condition': 'INT64'})
        result, report = self.run_probe([candidate()], [unused, wrong])
        self.assertEqual(result.returncode, 0, result.stderr)
        for checked in report['queries']:
            self.assertFalse(checked['planned'], checked)
            self.assertFalse(checked['automatic_rewrite_success'], checked)
        self.assertIn('does not occur', report['queries'][0]['error'])
        self.assertTrue(any(term in report['queries'][1]['error'] for term in ('BOOL', 'BOOLEAN')),
                        report['queries'][1])

    def test_parameter_expressions_keep_arithmetic_case_and_list_runtime_values(self):
        queries = [dict(id='expression', cypher='RETURN $value + 1',
                        parameter_types={'value': 'INT64'}),
                   dict(id='case', cypher='RETURN CASE WHEN $flag THEN $value ELSE 0 END',
                        parameter_types={'flag': 'BOOL', 'value': 'INT64'}),
                   dict(id='list', cypher='RETURN 1 IN $values',
                        parameter_types={'values': 'INT64[]'})]
        result, report = self.run_probe([], queries)
        self.assertEqual(result.returncode, 0, result.stderr)
        for checked, original in zip(report['queries'], queries):
            self.assertTrue(checked['planned'], checked)
            self.assertEqual(checked['failure_stage'], 'no_index_read')
            self.assertEqual(checked['columns'], checked['baseline_columns'])
            self.assertEqual(checked['inferred_parameter_types'], original['parameter_types'])
            expected = [dict(name=name, type=type_name, has_compile_time_value=False)
                        for name, type_name in sorted(original['parameter_types'].items())]
            self.assertEqual(checked['runtime_parameters'], expected)
            self.assertEqual(checked['baseline_runtime_parameters'], expected)

    def test_update_is_rejected_before_preparation_and_does_not_change_catalog(self):
        result, report = self.run_probe([candidate()], [dict(id='update',
            cypher='MATCH (p:Person) SET p.iv_count = 100 RETURN p.id'), query()])
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(report['queries'][0]['failure_stage'], 'plan')
        self.assertFalse(report['queries'][0]['planned'])
        self.assertTrue(report['queries'][1]['automatic_rewrite_success'])


@unittest.skipUnless(PROBE.is_file() and ENUMERATOR.is_file(),
                     'build check_index_rewrites and enumerate_bi_history first')
class EnumeratedProductionRewriteTests(unittest.TestCase):
    def test_complete_aggregates_are_discovered_from_original_queries(self):
        from myscripts.index_candidate_refinements import assign_candidate_ids
        from selection.check_automatic_rewrites import audit

        with tempfile.TemporaryDirectory(prefix='pathfold-generated-production-rewrite-') as folder:
            root = Path(folder)
            declared = dict(schema=dict(vertex_types=[dict(
                type_name=label, type_id=index, primary_keys=['id'], properties=[
                    dict(property_id=0, property_name='id',
                         property_type=dict(primitive_type='DT_SIGNED_INT64')),
                    dict(property_id=1, property_name='score',
                         property_type=dict(primitive_type='DT_DOUBLE'))])
                for index, label in enumerate(('A', 'B'))], edge_types=[dict(
                    type_name='R', type_id=0, properties=[], vertex_type_pair_relations=[
                        dict(source_vertex='A', destination_vertex='B', relation='MANY_TO_MANY')])]))
            schema_path = root / 'schema.yaml'
            schema_path.write_text(yaml.safe_dump(declared, sort_keys=False))
            queries = [dict(id=identity, cypher='MATCH (a:A)-[:R]->(b:B) '
                'RETURN a.id AS key, ' + aggregate + ' AS result', parameter_types={})
                for identity, aggregate in [('avg', 'avg(b.score)'),
                    ('avg_distinct', 'avg(DISTINCT b.score)'),
                    ('sum_distinct', 'sum(DISTINCT b.score)')]]
            request = dict(schema=str(schema_path), queries=queries, constraints={},
                limits=dict(complete=True, columns=8), carriers=[dict(kind='vertex',
                    source_labels=['A'], unique_key=True, covers_all_keys=True,
                    preserves_null=True, preserves_group_presence=True)])
            input_path, output_path = root / 'enumerate-input.json', root / 'enumeration.json'
            input_path.write_text(json.dumps(request))
            process = subprocess.run([str(ENUMERATOR), str(input_path), str(output_path)],
                                     capture_output=True, text=True)
            self.assertEqual(process.returncode, 0, process.stderr)
            enumeration = json.loads(output_path.read_text())
            assign_candidate_ids(enumeration)
            # The low-level enumerator reports definitions and Usage scheduling
            # identities. Keep all its raw candidates and attach the original
            # request exactly as the selection enumeration wrapper does.
            enumeration['input'] = request
            raw_ids = [candidate['id'] for candidate in enumeration['candidates']]
            complete_ids = {candidate['id'] for candidate in enumeration['candidates']
                            if candidate['kind'] == 2}
            self.assertTrue(complete_ids)
            report = audit(enumeration, declared, root / 'audit', probe=PROBE)
            self.assertEqual(report['raw_candidate_count'], len(raw_ids))
            self.assertEqual(report['raw_candidate_ids'], raw_ids)
            self.assertTrue(report['attempted_all_raw_candidates'])
            self.assertEqual(len(report['candidates']), len(raw_ids))
            witnessed_queries = set()
            for record in report['candidates']:
                if record['id'] not in complete_ids:
                    continue
                self.assertTrue(record['automatic_witness'], record)
                self.assertTrue(record['complete_request_witness'], record)
                witnessed_queries.update(record['witness_queries'])
                self.assertEqual(record['status'], 'complete_request_rewrite_witness')
                probe_input = json.loads((Path(record['artifacts']) / 'input.json').read_text())
                originals = {query['id']: query for query in queries}
                self.assertTrue(probe_input['queries'])
                for query in probe_input['queries']:
                    self.assertEqual(query, originals[query['id']])
                    self.assertNotIn('bindings', query)
                    self.assertNotIn('uses', query)
                for checked in record['query_results']:
                    if checked.get('verified_automatic_witness'):
                        self.assertTrue(checked['introduced_reads'])
                        self.assertEqual(checked['columns'], checked['baseline_columns'])
                        self.assertEqual(checked['columns'][-1], dict(name='result', type='DOUBLE'))
                        self.assertNotIn('EXTEND[', checked['logical_plan'])
            self.assertEqual(witnessed_queries, {query['id'] for query in queries})
            self.assertFalse(report['opens_database'])
            self.assertFalse(report['executes_queries'])
            self.assertFalse(report['executes_fills'])
            self.assertFalse(report['executes_ddl'])


if __name__ == '__main__':
    unittest.main()
