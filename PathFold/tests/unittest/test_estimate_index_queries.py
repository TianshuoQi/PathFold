"""Run the metadata-only probe against a tiny synthetic catalog.

Build estimate_index_queries first, or set INDEX_QUERY_ESTIMATOR to its binary.
No database is opened or mutated by these tests.
"""

import json
import os
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch


ROOT = Path(__file__).resolve().parents[2]
BINARY = Path(os.environ.get(
    "INDEX_QUERY_ESTIMATOR", ROOT / "build/examples/cpp/estimate_index_queries"))


@unittest.skipUnless(BINARY.is_file(), "build estimate_index_queries first")
class EstimateIndexQueriesTest(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.path = Path(self.directory.name)
        self.schema = {
            "name": "probe_test", "id": "", "description": "",
            "schema": {
                "vertex_types": [{
                    "type_id": 0, "type_name": "PERSON", "description": "",
                    "properties": [{"property_id": 0, "property_name": "id",
                                    "property_type": {"primitive_type": "DT_SIGNED_INT64"}}],
                    "primary_keys": ["id"],
                }],
                "edge_types": [{
                    "type_id": 0, "type_name": "KNOWS", "properties": [],
                    "vertex_type_pair_relations": [{
                        "source_vertex": "PERSON", "destination_vertex": "PERSON",
                        "relation": "MANY_TO_MANY",
                    }],
                }],
            },
        }
        self.stats = {
            "vertex_type_statistics": [{"type_id": 0, "type_name": "PERSON", "count": 10}],
            "edge_type_statistics": [{
                "type_id": 0, "type_name": "KNOWS", "vertex_type_pair_statistics": [{
                    "source_vertex": "PERSON", "destination_vertex": "PERSON", "count": 30,
                }],
            }],
        }
        # Catalog type matching expects block-style YAML type declarations.
        (self.path / "schema.yaml").write_text("""name: probe_test
id: ''
description: ''
schema:
  vertex_types:
    - type_id: 0
      type_name: PERSON
      description: ''
      properties:
        - property_id: 0
          property_name: id
          property_type:
            primitive_type: DT_SIGNED_INT64
      primary_keys: [id]
  edge_types:
    - type_id: 0
      type_name: KNOWS
      properties: []
      vertex_type_pair_relations:
        - source_vertex: PERSON
          destination_vertex: PERSON
          relation: MANY_TO_MANY
""")
        (self.path / "stats.json").write_text(json.dumps(self.stats))

    def run_probe(self, queries, **options):
        job = {"schema": str(self.path / "schema.yaml"),
               "stats_path": str(self.path / "stats.json"), "queries": queries}
        job.update(options)
        (self.path / "input.json").write_text(json.dumps(job))
        result = subprocess.run(
            [str(BINARY), str(self.path / "input.json"), str(self.path / "output.json")],
            capture_output=True, text=True, timeout=30)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertFalse((self.path / "output.json.tmp").exists())
        return json.loads((self.path / "output.json").read_text())

    def test_read_only_errors_do_not_stop_later_queries(self):
        queries = [
            {"id": "create", "cypher": "CREATE (:PERSON {id: 99})"},
            {"id": "set", "cypher": "MATCH (p:PERSON) SET p.id = 99 RETURN p"},
            {"id": "delete", "cypher": "MATCH (p:PERSON) DELETE p"},
            {"id": "missing", "cypher": "MATCH (p:MISSING) RETURN p"},
            {"id": "multiple", "cypher": "RETURN 1; RETURN 2"},
            {"id": "read", "cypher": "MATCH (p:PERSON) RETURN p"},
        ]
        output = self.run_probe(queries)
        self.assertTrue(output["complete"])
        self.assertEqual([q["ok"] for q in output["queries"]], [False] * 5 + [True])
        for q in output["queries"][:3]:
            self.assertIn("read-only", q["error"])
        read = output["queries"][-1]
        self.assertEqual(read["cardinality"], 10)
        self.assertIn("type", read["operators"])
        self.assertIn("children", read["operators"])
        self.assertFalse(output["executes_queries"])
        self.assertFalse(output["uses_fill_rewriter"])
        self.assertEqual(output["cost_unit"], "planner_cost_units")

    def test_parameters_and_virtual_properties_remain_metadata_only(self):
        before = (self.path / "schema.yaml").read_bytes()
        output = self.run_probe([
            {"id": "parameter", "cypher": "MATCH (p:PERSON) WHERE p.id=$id RETURN p",
             "parameter_types": {"id": "INT64"}},
            {"id": "virtual", "cypher": "MATCH (p:PERSON)-[k:KNOWS]->(q:PERSON) RETURN k.weight"},
        ], catalog_properties=[{"relationship_type": "KNOWS", "property": "weight", "type": "DOUBLE"}])
        self.assertTrue(all(q["ok"] for q in output["queries"]))
        self.assertEqual(output["queries"][0]["cardinality"], 1)
        self.assertEqual(output["queries"][1]["columns"][0]["type"], "DOUBLE")
        self.assertEqual(output["statistics"], self.stats)
        self.assertNotIn("weight", output["schema_yaml"])
        self.assertEqual((self.path / "schema.yaml").read_bytes(), before)
        # A later, independent catalog load must not acquire the virtual property.
        later = self.run_probe([{"id": "absent", "cypher":
                                "MATCH (p:PERSON)-[k:KNOWS]->(q:PERSON) RETURN k.weight"}])
        self.assertFalse(later["queries"][0]["ok"])

    def test_explicit_scalar_update_costing_is_metadata_only_and_bills_set(self):
        before = {name: (self.path / name).read_bytes()
                  for name in ('schema.yaml', 'stats.json')}
        statement = ('MATCH(p:PERSON)-[k:KNOWS]->(q:PERSON) '
                     "SET k.weight = CAST(p.id + q.id, 'DOUBLE')")
        output = self.run_probe([
            {'id': 'default', 'cypher': statement, 'execution_plan': True},
            {'id': 'update', 'cypher': statement, 'execution_plan': True,
             'allow_property_updates': True, 'wire_columns': True},
        ], catalog_properties=[{'relationship_type': 'KNOWS',
                                'property': 'weight', 'type': 'DOUBLE'}])
        self.assertFalse(output['queries'][0]['ok'])
        self.assertIn('read-only', output['queries'][0]['error'])
        update = output['queries'][1]
        self.assertTrue(update['ok'], update)
        self.assertTrue(update['has_property_updates'])
        self.assertTrue(update['execution_cost']['supported'], update)
        self.assertEqual(update['wire_columns'], [])
        writes = [row for row in update['execution_cost']['operators']
                  if row['type'] == 'SET_PROPERTY']
        self.assertEqual(len(writes), 1)
        self.assertGreater(writes[0]['input_rows'], 0)
        self.assertGreater(writes[0]['local_work'], writes[0]['input_rows'])
        self.assertFalse(update['index_rewrite_search']['compared'])
        self.assertEqual(update['index_rewrite_search']['alternatives'], 0)
        self.assertFalse(output['executes_queries'])
        self.assertFalse(output['executes_fills'])
        self.assertNotIn('database_path', output)
        self.assertTrue(update['no_dependent_fill_maintenance'])
        self.assertEqual(update['property_update_cost_contract'],
                         'scalar_updates_without_dependent_fill_maintenance')
        self.assertEqual(before, {name: (self.path / name).read_bytes() for name in before})

    def test_update_cost_gate_checks_bound_fill_property_dependencies(self):
        import yaml
        self.schema['schema']['vertex_types'][0]['properties'].append({
            'property_id': 1, 'property_name': 'n',
            'property_type': {'primitive_type': 'DT_SIGNED_INT64'}})
        (self.path / 'schema.yaml').write_text(yaml.safe_dump(self.schema))
        query = {'id': 'update', 'cypher':
                 'MATCH(p:PERSON)-[k:KNOWS]->(q:PERSON) SET k.weight=1.0',
                 'execution_plan': True, 'allow_property_updates': True}
        options = {'catalog_properties': [{'relationship_type': 'KNOWS',
                                          'property': 'weight', 'type': 'DOUBLE'}]}
        prefix = 'FILL PERSON(n) FROM (MATCH(p:PERSON)-[k:KNOWS]->(q:PERSON) '
        suffix = 'RETURN p.id,count(*))'
        unrelated = self.run_probe([query], catalog_fills=[prefix + suffix], **options)['queries'][0]
        self.assertTrue(unrelated['ok'], unrelated)
        self.assertTrue(unrelated['no_dependent_fill_maintenance'])
        dependent = self.run_probe([query], catalog_fills=[
            prefix + 'WHERE k.weight > 0.0 ' + suffix], **options)['queries'][0]
        self.assertFalse(dependent['ok'])
        self.assertFalse(dependent['no_dependent_fill_maintenance'])
        self.assertIn('FILL maintenance', dependent['error'])
        entries = dependent['property_update_maintenance_dependencies']
        self.assertEqual(len(entries), 1)
        self.assertEqual(entries[0]['target_table'], 'PERSON')
        self.assertIn('n', entries[0]['target_columns'])
        self.assertTrue(all(name == 'n' or name.startswith('__neug_fill_state_')
                            for name in entries[0]['target_columns']))
        self.assertEqual(entries[0]['dependency_status'], 'dependent')

    def test_property_update_option_does_not_admit_other_mutations(self):
        cases = [
            ('create', 'CREATE (:PERSON {id:99})'),
            ('delete', 'MATCH(p:PERSON) DELETE p'),
            ('primary-key', 'MATCH(p:PERSON) SET p.id=99'),
        ]
        output = self.run_probe([
            {'id': identity, 'cypher': query, 'execution_plan': True,
             'allow_property_updates': True} for identity, query in cases
        ] + [{'id': 'bad-option', 'cypher': 'RETURN 1',
              'allow_property_updates': 'true'}])
        self.assertTrue(all(not row['ok'] for row in output['queries']), output)
        self.assertIn('only scalar property SET', output['queries'][0]['error'])
        self.assertIn('only scalar property SET', output['queries'][1]['error'])
        self.assertIn('primary-key', output['queries'][2]['error'])
        self.assertIn('must be a boolean', output['queries'][3]['error'])

    def test_update_costing_rejects_database_input_before_open(self):
        (self.path / 'input.json').write_text(json.dumps({
            'database_path': str(self.path / 'absent-database'),
            'queries': [{'id': 'update', 'cypher': 'RETURN 1',
                         'allow_property_updates': True}]}))
        result = subprocess.run([str(BINARY), str(self.path / 'input.json'),
                                 str(self.path / 'output.json')],
                                capture_output=True, text=True, timeout=30)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn('requires metadata-only', result.stderr)
        self.assertFalse((self.path / 'absent-database').exists())

    @patch.dict(os.environ, {'NEUG_CARDINALITY_ESTIMATOR': 'selection'})
    def test_explicit_count_column_uses_registered_source_statistics_without_rewriting(self):
        import yaml
        self.schema['schema']['vertex_types'][0]['properties'].append({
            'property_id': 1, 'property_name': 'out_count',
            'property_type': {'primitive_type': 'DT_SIGNED_INT64'}})
        (self.path / 'schema.yaml').write_text(yaml.safe_dump(self.schema))
        self.stats['degree_statistics'] = {'version': 1, 'endpoints': [{
            'relationship': 'KNOWS', 'source_vertex': 'PERSON',
            'destination_vertex': 'PERSON', 'direction': 'OUT',
            'vertex_count': 10, 'edge_count': 30, 'nonzero_vertex_count': 2,
        }], 'pairs': []}
        (self.path / 'stats.json').write_text(json.dumps(self.stats))
        before = {name: (self.path / name).read_bytes()
                  for name in ('schema.yaml', 'stats.json')}
        query = {'id': 'presence', 'cypher':
                 'MATCH(p:PERSON) WHERE p.out_count <> 0 RETURN p.id',
                 'execution_plan': True}
        without = self.run_probe([query])['queries'][0]
        with patch.dict(os.environ, {'NEUG_DISABLE_INDEX_REWRITE': '0'}):
            registered = self.run_probe([query, {'id': 'original', 'cypher':
                'MATCH(p:PERSON)-[:KNOWS]->(q:PERSON) RETURN count(*) AS n',
                'execution_plan': True}], catalog_fills=[
                'FILL PERSON(out_count) FROM (MATCH(p:PERSON)-[:KNOWS]->(q:PERSON) '
                'RETURN p.id,count(*))'])
        self.assertTrue(all(q['ok'] for q in registered['queries']), registered)
        self.assertEqual(without['cardinality'], 5)
        self.assertEqual(registered['queries'][0]['cardinality'], 2)
        self.assertTrue(registered['implicit_rewrite_disabled'])
        self.assertFalse(registered['uses_fill_rewriter'])
        self.assertFalse(registered['executes_queries'])
        self.assertFalse(registered['executes_fills'])
        self.assertEqual(len(registered['registered_catalog_entries']), 1)
        for query in registered['queries']:
            self.assertFalse(query['index_rewrite_search']['compared'])
            self.assertEqual(query['index_rewrite_search']['alternatives'], 0)
        original = registered['queries'][1]
        self.assertIn('KNOWS', json.dumps(original['operators']))
        self.assertNotIn('out_count', json.dumps(original['operators']))
        self.assertEqual(before, {name: (self.path / name).read_bytes() for name in before})

    @patch.dict(os.environ, {'NEUG_CARDINALITY_ESTIMATOR': 'selection'})
    def test_explicit_grouped_relationship_uses_its_nonempty_count_contract(self):
        import yaml
        self.schema['schema']['edge_types'].append({
            'type_id': 1, 'type_name': 'PairCount', 'properties': [{
                'property_id': 0, 'property_name': 'n',
                'property_type': {'primitive_type': 'DT_SIGNED_INT64'}}],
            'vertex_type_pair_relations': [{'source_vertex': 'PERSON',
                'destination_vertex': 'PERSON', 'relation': 'MANY_TO_MANY'}]})
        self.stats['edge_type_statistics'].append({
            'type_id': 1, 'type_name': 'PairCount', 'vertex_type_pair_statistics': [{
                'source_vertex': 'PERSON', 'destination_vertex': 'PERSON', 'count': 30}]})
        (self.path / 'schema.yaml').write_text(yaml.safe_dump(self.schema))
        (self.path / 'stats.json').write_text(json.dumps(self.stats))
        query = {'id': 'grouped', 'cypher':
                 'MATCH(a:PERSON)-[r:PairCount]->(b:PERSON) WHERE r.n <> 0 RETURN r.n',
                 'execution_plan': True}
        ordinary = self.run_probe([query])['queries'][0]
        registered = self.run_probe([query], catalog_fills=[
            'FILL PairCount(n) FROM (MATCH(a:PERSON)-[:KNOWS]->(b:PERSON) '
            'RETURN a.id,b.id,count(*))'])['queries'][0]
        self.assertTrue(ordinary['ok'], ordinary)
        self.assertTrue(registered['ok'], registered)
        self.assertEqual(ordinary['cardinality'], 15)
        self.assertEqual(registered['cardinality'], 30)
        self.assertFalse(registered['index_rewrite_search']['compared'])
        self.assertEqual(registered['index_rewrite_search']['alternatives'], 0)

    def test_catalog_definitions_reject_non_fill_and_duplicate_statements(self):
        cases = [
            ({'fills': []}, 'catalog_fills must be an array'),
            (['CREATE NODE TABLE Other(id INT64, PRIMARY KEY(id))'], 'one FILL statement'),
            (["COPY PERSON FROM '/tmp/not-a-real-source.csv'"], 'Ordinary COPY'),
            (['FILL KNOWS() FROM (MATCH(a:PERSON)-[:KNOWS]->(b:PERSON) RETURN a.id,b.id)'] * 2,
             'Duplicate catalog_fills'),
        ]
        for definitions, message in cases:
            with self.subTest(definitions=definitions):
                (self.path / 'input.json').write_text(json.dumps({
                    'schema': str(self.path / 'schema.yaml'),
                    'stats_path': str(self.path / 'stats.json'), 'queries': [],
                    'catalog_fills': definitions}))
                result = subprocess.run([str(BINARY), str(self.path / 'input.json'),
                    str(self.path / 'invalid-output.json')], capture_output=True, text=True, timeout=30)
                self.assertNotEqual(result.returncode, 0)
                self.assertIn(message, result.stderr)
                if isinstance(definitions, list):
                    position = len(definitions) - 1
                    self.assertIn(f'catalog_fills[{position}] (item {position + 1})', result.stderr)
                    self.assertIn('Definition: ' + definitions[position], result.stderr)

    def test_staged_count_is_proven_nonnull_for_canonical_fill_registration(self):
        import yaml
        self.schema['schema']['vertex_types'][0]['properties'].append({
            'property_id': 1, 'property_name': 'total',
            'property_type': {'primitive_type': 'DT_SIGNED_INT64'}})
        (self.path / 'schema.yaml').write_text(yaml.safe_dump(self.schema))
        for count in ('count(q)', 'count(*)'):
            with self.subTest(count=count), patch.dict(os.environ, {'NEUG_ALLOW_LEGACY_FILL_EXPRESSIONS': '0'}):
                fill = ('FILL PERSON(total) FROM (MATCH(p:PERSON)-[:KNOWS]->(q:PERSON) '
                        f'WITH p,{count} AS stageCount '
                        'MATCH(p)-[:KNOWS]->(r:PERSON) RETURN p.id,sum(stageCount))')
                result = self.run_probe([], catalog_fills=[fill])
                self.assertTrue(result['registered_catalog_entries'])
                self.assertFalse(result['executes_fills'])

    def test_staged_nullable_sum_is_not_assumed_nonnull(self):
        import yaml
        self.schema['schema']['vertex_types'][0]['properties'].append({
            'property_id': 1, 'property_name': 'total',
            'property_type': {'primitive_type': 'DT_SIGNED_INT64'}})
        (self.path / 'schema.yaml').write_text(yaml.safe_dump(self.schema))
        fill = ('FILL PERSON(total) FROM (MATCH(p:PERSON)-[:KNOWS]->(q:PERSON) '
                "WITH p,sum(CASE WHEN q.id > 0 THEN CAST(NULL,'INT64') ELSE q.id END) AS stageSum "
                'MATCH(p)-[:KNOWS]->(r:PERSON) RETURN p.id,sum(stageSum))')
        (self.path / 'input.json').write_text(json.dumps({
            'schema': str(self.path / 'schema.yaml'),
            'stats_path': str(self.path / 'stats.json'), 'queries': [], 'catalog_fills': [fill]}))
        environment = dict(os.environ, NEUG_ALLOW_LEGACY_FILL_EXPRESSIONS='0')
        result = subprocess.run([str(BINARY), str(self.path / 'input.json'),
                                 str(self.path / 'invalid-output.json')],
                                env=environment, capture_output=True, text=True, timeout=30)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn('provably non-NULL', result.stderr)
        self.assertIn('catalog_fills[0] (item 1)', result.stderr)
        self.assertIn('Definition: ' + fill, result.stderr)

    def test_wire_column_contract_matches_execution_without_changing_logical_names(self):
        runner = ROOT / 'build/tests/unittest/index_rewrite_fixture_runner'
        if not runner.is_file():
            self.skipTest('Build index_rewrite_fixture_runner for wire-contract comparison')
        from myscripts.index_runtime_batches import runner_environment
        queries = [
            {'id': 'implicit', 'cypher': 'MATCH(p:PERSON) RETURN p.id,p.id+1 ORDER BY p.id'},
            {'id': 'shared-aliases', 'cypher': 'MATCH(p:PERSON) WITH count(p) AS total '
             'WITH total AS a,total AS b RETURN a,b'},
            {'id': 'mixed', 'cypher': 'MATCH(p:PERSON) RETURN p.id AS named,p.id+1 ORDER BY named'},
            {'id': 'parameterized', 'cypher':
             'MATCH(p:PERSON {id:$id}) RETURN p.id,p.id+1 ORDER BY p.id',
             'parameter_types': {'id': 'INT64'}, 'parameters': {'id': 1}},
        ]
        metadata = self.run_probe([dict(query, wire_columns=True) for query in queries])
        source, target = self.path / 'execution.json', self.path / 'execution-output.json'
        source.write_text(json.dumps({'commands': [
            'CREATE NODE TABLE PERSON(id INT64,PRIMARY KEY(id))',
            'CREATE(:PERSON {id:1}),(:PERSON {id:2})'], 'queries': queries}))
        process = subprocess.run([str(runner), str(source), str(target)],
            capture_output=True, text=True, timeout=30, env=runner_environment())
        self.assertEqual(process.returncode, 0, process.stdout + process.stderr)
        actual = {query['id']: query for query in json.loads(target.read_text())['queries']}
        self.assertFalse(metadata['executes_queries'])
        for record in metadata['queries']:
            self.assertTrue(record['ok'], record)
            self.assertTrue(actual[record['id']]['ok'], actual[record['id']])
            self.assertEqual(record['wire_column_source'], 'GResultSchema_alias_contract')
            self.assertEqual([column['name'] for column in record['wire_columns']],
                             actual[record['id']]['columns'])
            self.assertEqual([column['type'] for column in record['wire_columns']],
                             ['INT64', 'INT64'])
        self.assertEqual(metadata['queries'][0]['columns'][0]['name'], 'p.id')
        self.assertNotEqual(metadata['queries'][0]['columns'][0]['name'],
                            metadata['queries'][0]['wire_columns'][0]['name'])

    def test_missing_database_is_rejected_without_creating_it(self):
        missing = self.path / "missing-db"
        (self.path / "input.json").write_text(json.dumps({
            "database_path": str(missing), "queries": [],
        }))
        result = subprocess.run(
            [str(BINARY), str(self.path / "input.json"), str(self.path / "output.json")],
            capture_output=True, text=True, timeout=30)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("existing NeuG database", result.stderr)
        self.assertFalse(missing.exists())

    def test_execution_plan_uses_optimized_tree_and_requires_bound_values(self):
        output = self.run_probe([
            {'id': 'optimized', 'cypher': 'MATCH(p:PERSON)-[:KNOWS]->(q:PERSON) RETURN p.id,q.id',
             'execution_plan': True},
            {'id': 'unbound', 'cypher': 'MATCH(p:PERSON) WHERE p.id=$id RETURN p.id',
             'parameter_types': {'id': 'INT64'}, 'execution_plan': True},
            {'id': 'bound', 'cypher': 'MATCH(p:PERSON) WHERE p.id=CAST(2,"INT64") RETURN p.id',
             'execution_plan': True},
        ])
        optimized, unbound, bound = output['queries']
        self.assertTrue(optimized['ok'], optimized)
        self.assertEqual(optimized['logical_plan_stage'], 'execution_preparation')
        self.assertTrue(bound['ok'], bound)
        self.assertFalse(unbound['ok'])
        self.assertIn('explicitly bound', unbound['error'])
        def types(node):
            return [node['type']] + [x for c in node['children'] for x in types(c)]
        self.assertNotIn('FLATTEN', types(optimized['operators']))
        self.assertFalse(output['executes_queries'])

    def large_hypothetical_catalog(self):
        import yaml
        self.schema['schema']['vertex_types'][0]['properties'].append({
            'property_id': 1, 'property_name': 'cached_count',
            'property_type': {'primitive_type': 'DT_SIGNED_INT64'}})
        edges, statistics = [], []
        for identifier in range(300):
            name = 'KNOWS' if identifier == 0 else f'CANDIDATE_{identifier}'
            edges.append(dict(type_id=identifier, type_name=name, properties=[],
                vertex_type_pair_relations=[dict(source_vertex='PERSON',
                    destination_vertex='PERSON', relation='MANY_TO_MANY')]))
            statistics.append(dict(type_id=identifier, type_name=name,
                vertex_type_pair_statistics=[dict(source_vertex='PERSON',
                    destination_vertex='PERSON', count=30 + identifier)]))
        self.schema['schema']['edge_types'] = edges
        self.stats['edge_type_statistics'] = statistics
        (self.path / 'schema.yaml').write_text(yaml.safe_dump(self.schema))
        (self.path / 'stats.json').write_text(json.dumps(self.stats))

    def test_large_hypothetical_catalog_preserves_high_ids_for_cost_and_set(self):
        self.large_hypothetical_catalog()
        read = 'MATCH(p:PERSON)-[e:CANDIDATE_299]->(q:PERSON) RETURN p.id,q.id'
        output = self.run_probe([
            dict(id='first', cypher=read.replace('CANDIDATE_299', 'KNOWS')),
            dict(id='last', cypher=read),
            dict(id='priced', cypher=read, execution_plan=True, wire_columns=True),
            dict(id='set', cypher='MATCH(p:PERSON)-[e:CANDIDATE_299]->(q:PERSON) SET e.weight=1.0',
                 allow_property_updates=True, execution_plan=True, wire_columns=True),
        ], catalog_properties=[dict(relationship_type='CANDIDATE_299', property='weight', type='DOUBLE')],
           catalog_fills=['FILL PERSON(cached_count) FROM (MATCH(p:PERSON)-[:CANDIDATE_299]->(q:PERSON) RETURN p.id,count(*))'],
           include_statistics_output=False)
        self.assertTrue(output['complete'])
        self.assertEqual(len(output['registered_catalog_entries']), 1)
        self.assertTrue(all(row['ok'] for row in output['queries']), output)
        first, last, priced, update = output['queries']
        self.assertEqual(first['cardinality'], 30)
        self.assertEqual(last['cardinality'], 329)
        self.assertEqual(priced['cardinality'], 329)
        self.assertEqual(priced['logical_plan_stage'], 'execution_preparation')
        self.assertIn('execution_cost', priced)
        self.assertFalse(priced['index_rewrite_search']['compared'])
        self.assertEqual(priced['index_rewrite_search']['alternatives'], 0)
        self.assertTrue(update['no_dependent_fill_maintenance'])
        self.assertTrue(update['has_property_updates'])
        writes = [op for op in update['execution_cost']['operators'] if op['type'] == 'SET_PROPERTY']
        self.assertEqual(len(writes), 1)
        self.assertEqual(writes[0]['input_rows'], 329)
        self.assertGreater(writes[0]['local_work'], 0)
        self.assertEqual(update['wire_columns'], [])
        self.assertFalse(output['executes_queries'])
        self.assertFalse(output['executes_fills'])

    def test_oversized_physical_trace_does_not_block_later_logical_costing(self):
        self.large_hypothetical_catalog()
        query = 'MATCH(p:PERSON)-[:CANDIDATE_299]->(q:PERSON) RETURN p.id,q.id'
        output = self.run_probe([
            dict(id='physical', cypher=query, physical_features=True),
            dict(id='logical', cypher=query, execution_plan=True),
        ], include_statistics_output=False)
        physical, logical = output['queries']
        self.assertTrue(output['complete'])
        self.assertFalse(physical['ok'])
        self.assertIn('physical_features', physical['error'])
        self.assertIn('label_t capacity', physical['error'])
        self.assertTrue(logical['ok'], logical)
        self.assertEqual(logical['cardinality'], 329)
        self.assertNotIn('physical_features', logical)

    def test_actual_physical_builder_trace_is_opt_in_and_never_executes(self):
        query = 'MATCH(p:PERSON) RETURN p.id AS id LIMIT 3'
        output = self.run_probe([
            {'id': 'legacy', 'cypher': query},
            {'id': 'physical', 'cypher': query, 'physical_features': True},
        ])
        legacy, physical = output['queries']
        self.assertTrue(physical['ok'], physical)
        self.assertNotIn('physical_features', legacy)
        self.assertEqual(physical['logical_plan_stage'], 'execution_preparation')
        trace = physical['physical_features']
        self.assertTrue(trace['complete'], trace)
        self.assertEqual(trace['source'], 'successful_operator_builders')
        self.assertFalse(trace['executes_queries'])
        self.assertFalse(trace['runtime_capabilities_verified'])
        consumed = [node for operator in trace['operators'] for node in operator['consumed_node_ids']]
        self.assertEqual(sorted(consumed), list(range(trace['node_count'])))
        self.assertEqual(len(consumed), len(set(consumed)))
        self.assertIn('ScanWithGPredOpr', [operator['operator'] for operator in trace['operators']])
        self.assertTrue(all('input_slots' in operator and 'output_slots' in operator
                            for operator in trace['operators']))

    def test_actual_scan_property_pipeline_has_automatic_physical_cost(self):
        from myscripts.estimate_bi_index_costs import Statistics, estimate_plan
        from myscripts.index_physical_cost_model import COST_UNIT, MODEL_VERSION
        query = 'MATCH(p:PERSON) RETURN p.id AS id LIMIT 3'
        plan = self.run_probe([{'id': 'physical', 'cypher': query,
                               'physical_features': True}])['queries'][0]
        self.assertTrue(plan['ok'], plan)
        data = dict(self.stats, selection_statistics={'cost_model_version': MODEL_VERSION})
        result = estimate_plan(plan, query, Statistics(data))
        self.assertEqual(result['rows'], 3)
        self.assertGreater(result['work'], 0)
        self.assertEqual(result['cost_unit'], COST_UNIT)
        self.assertEqual(result['model_version'], MODEL_VERSION)
        self.assertEqual(result['statistics_provenance']['method'], 'structural_scan_projection_limit_v1')
        self.assertEqual(result['unknown'], [])

    def test_sort_builder_does_not_claim_runtime_topn_was_observed(self):
        query = 'MATCH(p:PERSON) RETURN p.id AS id ORDER BY id LIMIT 3'
        plan = self.run_probe([{'id': 'sort', 'cypher': query,
                               'physical_features': True}])['queries'][0]
        self.assertTrue(plan['ok'], plan)
        sorts = [entry for entry in plan['physical_features']['operators']
                 if entry['operator'] in ('ProjectOrderByOprBeta', 'OrderByOpr')]
        self.assertTrue(sorts, plan)
        for entry in sorts:
            self.assertEqual(entry['features']['upper'], 3)
            self.assertEqual(entry['features']['topn_dispatch'], 'runtime_dependent')

    def test_physical_trace_rejects_unbound_runtime_parameters(self):
        plan = self.run_probe([{'id': 'parameter',
                               'cypher': 'MATCH(p:PERSON) WHERE p.id=$id RETURN p.id',
                               'parameter_types': {'id': 'INT64'},
                               'physical_features': True}])['queries'][0]
        self.assertFalse(plan['ok'])
        self.assertIn('explicitly bound', plan['error'])

    def test_fused_builder_records_real_consumed_span_and_respects_disable_switch(self):
        import yaml
        schema = dict(self.schema, schema={'vertex_types': [], 'edge_types': []})
        for i, label in enumerate(('A', 'B', 'C')):
            properties = [{'property_id': 0, 'property_name': 'id',
                           'property_type': {'primitive_type': 'DT_SIGNED_INT64'}}]
            if label == 'C':
                properties.append({'property_id': 1, 'property_name': 'score',
                                   'property_type': {'primitive_type': 'DT_SIGNED_INT64'}})
            schema['schema']['vertex_types'].append(
                {'type_id': i, 'type_name': label, 'properties': properties, 'primary_keys': ['id']})
        relations = [('AB', 'A', 'B', 10), ('BC', 'B', 'C', 100000)]
        for i, (relation, source, destination, _) in enumerate(relations):
            schema['schema']['edge_types'].append({
                'type_id': i, 'type_name': relation, 'properties': [],
                'vertex_type_pair_relations': [{'source_vertex': source, 'destination_vertex': destination,
                                               'relation': 'MANY_TO_MANY'}]})
        stats = {
            'vertex_type_statistics': [{'type_id': i, 'type_name': label, 'count': count}
                                       for i, (label, count) in enumerate((('A', 2), ('B', 100), ('C', 10000)))],
            'edge_type_statistics': [{'type_id': i, 'type_name': relation,
                                     'vertex_type_pair_statistics': [{'source_vertex': source,
                                                                      'destination_vertex': destination,
                                                                      'count': count}]}
                                    for i, (relation, source, destination, count) in enumerate(relations)]}
        (self.path / 'schema.yaml').write_text(yaml.safe_dump(schema))
        (self.path / 'stats.json').write_text(json.dumps(stats))
        query = {'id': 'fused', 'cypher':
                 'MATCH(a:A)-[:AB]->(b:B)-[:BC]->(c:C) WHERE c.score>1 RETURN a,c,count(b)',
                 'physical_features': True}
        with patch.dict(os.environ, {'NEUG_DISABLE_NEIGHBOR_PAIR_COUNT': '0'}):
            result = self.run_probe([query])['queries'][0]
        self.assertTrue(result['ok'], result)
        entries = result['physical_features']['operators']
        fused = [entry for entry in entries if entry['operator'] == 'FilteredNeighborPairCountOpr']
        self.assertEqual(len(fused), 1)
        self.assertEqual(len(fused[0]['consumed_node_ids']), 4)
        self.assertEqual(fused[0]['features']['target_filter_domain'], 'C')
        self.assertEqual(fused[0]['features']['adjacency_direction'], 'outgoing')
        self.assertFalse(fused[0]['features']['materializes_expanded_rows'])
        nodes = [node for entry in entries for node in entry['consumed_node_ids']]
        self.assertEqual(nodes, list(range(result['physical_features']['node_count'])))
        with patch.dict(os.environ, {'NEUG_DISABLE_NEIGHBOR_PAIR_COUNT': '1'}):
            disabled = self.run_probe([query])['queries'][0]
        self.assertTrue(disabled['ok'], disabled)
        self.assertNotIn('FilteredNeighborPairCountOpr',
                         [entry['operator'] for entry in disabled['physical_features']['operators']])

    def test_nested_pipeline_is_explicitly_opaque_to_physical_costing(self):
        from myscripts.estimate_bi_index_costs import Statistics, estimate_plan
        query = 'MATCH(p:PERSON) MATCH(q:PERSON) RETURN p.id,q.id'
        result = self.run_probe([{'id': 'join', 'cypher': query,
                                 'physical_features': True}])['queries'][0]
        self.assertTrue(result['ok'], result)
        self.assertTrue(any(entry['has_opaque_nested_pipeline']
                            for entry in result['physical_features']['operators']))
        stats = Statistics(dict(self.stats, selection_statistics={'cost_model_version': 'physical-work-v1'}))
        with self.assertRaisesRegex(ValueError, 'opaque nested pipeline'):
            estimate_plan(result, query, stats)

    def test_empty_result_matches_execution_short_circuit(self):
        from myscripts.estimate_bi_index_costs import Statistics, estimate_plan
        query = 'MATCH(p:PERSON) WHERE false RETURN p.id'
        result = self.run_probe([{'id': 'empty', 'cypher': query,
                                 'physical_features': True}])['queries'][0]
        self.assertTrue(result['ok'], result)
        self.assertEqual(result['physical_features']['node_count'], 0)
        self.assertEqual(result['physical_features']['operators'], [])
        stats = Statistics(dict(self.stats, selection_statistics={'cost_model_version': 'physical-work-v1'}))
        estimate = estimate_plan(result, query, stats)
        self.assertEqual(estimate['rows'], 0)
        self.assertEqual(estimate['work'], 0)

    def test_batched_checkpoint_flushes_tail_and_rejects_invalid_batch_sizes(self):
        queries = [{"id": str(i), "cypher": "MATCH (p:PERSON) RETURN p"} for i in range(5)]
        output = self.run_probe(queries, checkpoint_every=3)
        self.assertEqual(output["checkpoint_every"], 3)
        self.assertTrue(output["complete"])
        self.assertEqual(len(output["queries"]), 5)
        self.assertTrue(all(query["ok"] for query in output["queries"]))
        for value in (0, -1, True, 1.5, "2"):
            (self.path / "input.json").write_text(json.dumps({
                "queries": [], "checkpoint_every": value,
            }))
            result = subprocess.run(
                [str(BINARY), str(self.path / "input.json"), str(self.path / "output.json")],
                capture_output=True, text=True, timeout=30)
            self.assertNotEqual(result.returncode, 0)
            self.assertIn("checkpoint_every must be a positive integer", result.stderr)


if __name__ == "__main__":
    unittest.main()
