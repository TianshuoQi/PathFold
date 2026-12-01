"""Physical-source and allocation regressions using only Python metadata."""
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock, patch

import yaml

from myscripts.estimate_bi_index_costs import Statistics, estimate_storage
from myscripts.estimate_native_index_costs import estimate_native, estimate_native_storage
from myscripts.index_native_cost_catalog import hypothetical_native_catalog
from myscripts.index_native_materialization import native_realizations, physical_realization
from selection.budget import admit, estimate_candidates
from selection.select import digest
from tests.unittest.test_native_demand_counts import fixture as demand_fixture
from tests.unittest.test_native_recursive_path_cut import fixture as path_fixture
from tests.unittest.test_native_endpoint_pairs import endpoint_fixture


def prefix_candidate():
    return dict(id='I-prefix', kind=5, definition_key='prefix-logical',
        keys=['key_0', 'key_1'], predicates=[],
        nodes=[dict(binding='key_0', labels=['TAG']), dict(binding='key_1', labels=['PERSON'])],
        columns=[dict(kind=0, type='INT64')],
        storage=dict(kind='derived_edge', unique_key=True),
        source_query='MATCH (tag:TAG)<-[:HASTAG]-(message:COMMENT:POST)-[:HASCREATOR]->(person:PERSON)\n'
            'OPTIONAL MATCH (message)<-[:LIKES]-(other:PERSON)\n'
            'OPTIONAL MATCH (other)<-[:HASCREATOR]-(reply:COMMENT:POST)<-[liked:LIKES]-(third:PERSON)\n'
            'WITH person.id AS personId, count(DISTINCT liked) AS score, tag AS first, person AS last\n'
            'RETURN first AS key_0, last AS key_1, score AS value_0')


def candidates():
    return [demand_fixture()['candidates'][0], path_fixture()[0], prefix_candidate()]


def catalog(version=1):
    labels = ('PERSON', 'COMMENT', 'POST', 'TAG', 'Forum', 'Post', 'Message', 'Person')
    schema = dict(schema=dict(vertex_types=[dict(type_id=i, type_name=label,
        primary_keys=['id'], properties=[dict(property_id=0, property_name='id',
        property_type=dict(primitive_type='DT_SIGNED_INT64'))]) for i, label in enumerate(labels)],
        edge_types=[]))
    statistics = dict(vertex_type_statistics=[dict(type_id=i, type_name=label, count=10000)
        for i, label in enumerate(labels)], edge_type_statistics=[],
        total_vertex_count=10000 * len(labels), total_edge_count=0)
    if version:
        statistics['selection_statistics'] = dict(version=version)
    return schema, statistics


class NativePhysicalCostTests(unittest.TestCase):
    def test_budget_uses_declared_scalar_layout_and_invalidates_bag_estimates(self):
        enumeration, _ = endpoint_fixture(scalar=True)
        original = enumeration['candidates'][0]
        original['source_query'] = original['source_query'].replace('RETURN DISTINCT', 'RETURN')
        constraints = dict(relationships=[dict(types=['Link'], at_most_one_outgoing=True)])
        enumeration['input']['constraints'] = constraints
        bag, _ = physical_realization(original)
        scalar, proof = physical_realization(original, constraints=constraints)
        self.assertEqual(proof['kind'], 'declared_functional_projection_v1')
        self.assertEqual(scalar['storage']['kind'], 'vertex')
        native, _, _, rejected = native_realizations(enumeration, {'Source': 'id', 'Target': 'id'})
        self.assertFalse(rejected)
        self.assertEqual(native['candidates'][0]['physical_definition_key'], scalar['physical_definition_key'])

        def estimate(physical):
            return dict(source_query_sha256=digest(original['source_query']),
                        definition_key=original['definition_key'], status='estimated',
                        estimated_bytes=10, physical_source_query=physical['source_query'],
                        physical_definition_key=physical['physical_definition_key'])

        with self.assertRaisesRegex(ValueError, 'predates the native physical'):
            admit(enumeration, {original['id']: estimate(bag)}, 100)
        kept, _ = admit(enumeration, {original['id']: estimate(scalar)}, 100)
        self.assertEqual(len(kept['candidates']), 1)
        enumeration['input']['constraints'] = {}
        with self.assertRaisesRegex(ValueError, 'predates the native physical'):
            admit(enumeration, {original['id']: estimate(scalar)}, 100)

    def test_count_private_maintenance_state_is_charged_in_all_statistics_modes(self):
        for version in (None, 1):
            for label_counts in (False, True):
                with self.subTest(version=version, label_counts=label_counts):
                    schema, raw_statistics = catalog(version)
                    statistics = Statistics(raw_statistics)
                    original = demand_fixture(label_counts=label_counts)['candidates'][0]
                    physical, _ = physical_realization(original)
                    size = estimate_native_storage(physical, {'rows': 10000}, statistics, schema)
                    self.assertEqual(size['maintenance_layout']['internal_columns'],
                                     [dict(type='INT64', role='group_row_count')])
                    self.assertEqual(size['row_width_assumptions']['internal_state_bytes'], 8)
                    self.assertEqual(size['physical_estimate']['internal_columns'],
                                     [dict(type='INT64', role='group_row_count')])
                    if version == 1:
                        public_only = estimate_storage(physical, {'rows': 10000}, statistics)
                        # A single public INT64 previously lived inline. The
                        # private column splits both values into column files
                        # and creates a 4-KiB table statistics file. A public
                        # multi-column table already had that split layout.
                        self.assertEqual(size['estimated_bytes'] - public_only['estimated_bytes'],
                                         98304 if label_counts else 2*98304+4096)

    def test_endpoint_set_and_prefix_bag_do_not_gain_aggregate_state(self):
        schema, raw_statistics = catalog()
        statistics = Statistics(raw_statistics)
        for original in candidates()[1:]:
            with self.subTest(candidate=original['id']):
                physical, proof = physical_realization(original)
                self.assertIsNotNone(proof)
                self.assertEqual(physical['columns'], [])
                size = estimate_native_storage(physical, {'rows': 12000}, statistics, schema)
                self.assertEqual(size['maintenance_layout']['internal_columns'], [])
                self.assertEqual(size['row_width_assumptions']['internal_state_bytes'], 0)
                self.assertEqual(size['physical_estimate']['internal_columns'], [])
                self.assertTrue(all(not component['exact_empty_batch'] and
                                    component['capacity_route'] == 'transactional_fresh_bundled_empty'
                                    for component in size['physical_estimate']['components']))
        physical, _ = physical_realization(prefix_candidate())
        size = estimate_native_storage(physical, {'rows': 10**9}, statistics, schema)
        self.assertEqual(size['estimated_materialized_rows'], 10**9)
        self.assertFalse(size['group_domain_cap_applied'])

    def test_budget_row_bounds_preserve_point_cardinality_and_native_state_layout(self):
        for version in (None, 1):
            schema, raw_statistics = catalog(version)
            for original in candidates():
                with self.subTest(version=version, candidate=original['id']):
                    physical, _ = physical_realization(original)
                    source = {'rows': 12000}
                    expected = estimate_native_storage(physical, source, Statistics(raw_statistics), schema)
                    enumeration = dict(input=dict(queries=[]), candidates=[original], uses=[])
                    planned = dict(complete=True, executes_queries=False, queries=[dict(id='candidate:' + original['id'],
                        ok=True, columns=[dict(type='NODE') for _ in physical['keys']] +
                        [dict(type=column['type']) for column in physical['columns']])])
                    with tempfile.TemporaryDirectory() as directory:
                        folder = Path(directory)
                        (folder / 'schema.yaml').write_text(yaml.safe_dump(schema))
                        (folder / 'statistics.json').write_text(json.dumps(raw_statistics))
                        with patch('selection.budget.run_probe', return_value=planned) as probe, \
                             patch('selection.budget.estimate_plan', return_value=source):
                            actual = estimate_candidates(enumeration, folder / 'schema.yaml',
                                folder / 'statistics.json', folder / 'unused-probe', folder)[original['id']]
                        self.assertEqual(probe.call_args.args[1]['queries'][0]['cypher'], physical['source_query'])
                    if not physical['storage'].get('unique_key'):
                        # This fixture intentionally supplies no relationship
                        # statistics. Its bag cannot use the key-domain bound.
                        self.assertEqual(actual['status'], 'unknown')
                        self.assertIn('No metadata row bound for native bag', actual['reason'])
                        continue
                    self.assertEqual(actual['status'], 'estimated')
                    # Both endpoint domains have 10,000 vertices. Space is
                    # admitted at the unique-pair bound, while query pricing
                    # retains its independent 12,000-row point estimate.
                    self.assertEqual(actual['storage_budget_rows'], 10000 * 10000)
                    self.assertTrue(actual['storage_row_bound']['is_proven_row_bound'])
                    self.assertFalse(actual['storage_row_bound']['changes_query_cost_cardinality'])
                    self.assertGreater(actual['estimated_bytes'], expected['estimated_bytes'])
                    for field in ('bytes_per_record', 'estimated_materialized_rows',
                                  'row_width_assumptions', 'maintenance_layout'):
                        self.assertEqual(actual[field], expected[field], field)
                    self.assertEqual(actual['physical_estimate']['internal_columns'],
                                     expected['physical_estimate']['internal_columns'])
                    self.assertEqual(actual['physical_source_query'], physical['source_query'])
                    self.assertEqual(actual['physical_definition_key'], physical['physical_definition_key'])

    def test_hypothetical_catalog_rejects_old_scalar_and_mismatched_physical_costs(self):
        schema, statistics = catalog()
        for original in candidates():
            with self.subTest(candidate=original['id']):
                physical, _ = physical_realization(original)
                enumeration = dict(input=dict(queries=[]), candidates=[original], uses=[])
                correct = dict(estimated_materialized_rows=12000,
                    physical_source_query=physical['source_query'],
                    physical_definition_key=physical['physical_definition_key'])
                invalid = [dict(estimated_materialized_rows=1),
                           dict(correct, physical_source_query=original['source_query']),
                           dict(correct, physical_definition_key=original['definition_key'])]
                for estimate in invalid:
                    result = hypothetical_native_catalog(enumeration, schema, statistics,
                                                         {original['id']: estimate})
                    self.assertFalse(result['accesses'])
                    self.assertIn(original['id'] + '-native', result['failures'])
                    self.assertEqual(len(result['enumeration']['candidates']), 1)
                result = hypothetical_native_catalog(enumeration, schema, statistics,
                                                     {original['id']: correct})
                self.assertFalse(result['failures'])
                self.assertEqual(sum(value['count'] for value in
                                     result['evidence']['derived_cardinalities'].values()), 12000)

    def test_budget_rejects_old_scalar_sizes_even_when_raw_identity_matches(self):
        for original in candidates():
            with self.subTest(candidate=original['id']):
                physical, _ = physical_realization(original)
                enumeration = dict(input=dict(queries=[]), candidates=[original], uses=[])
                old = dict(source_query_sha256=digest(original['source_query']),
                           definition_key=original['definition_key'], status='estimated', estimated_bytes=1)
                with self.assertRaisesRegex(ValueError, 'predates the native physical'):
                    admit(enumeration, {original['id']: old}, 100)
                fresh = dict(old, physical_source_query=physical['source_query'],
                             physical_definition_key=physical['physical_definition_key'])
                retained, _ = admit(enumeration, {original['id']: fresh}, 100)
                self.assertEqual([candidate['id'] for candidate in retained['candidates']], [original['id']])

    def test_costing_and_rendering_select_identical_sources_and_definition_keys(self):
        schema, _ = catalog()
        primary = {node['type_name']: 'id' for node in schema['schema']['vertex_types']}
        for original in candidates():
            with self.subTest(candidate=original['id']):
                enumeration = dict(input=dict(queries=[]), candidates=[original], uses=[])
                physical, _ = physical_realization(original)
                native, _, _, rejected = native_realizations(enumeration, primary)
                self.assertFalse(rejected)
                self.assertEqual(native['candidates'][0]['source_query'], physical['source_query'])
                self.assertEqual(native['candidates'][0]['physical_definition_key'], physical['physical_definition_key'])

    def test_batch_entry_point_publishes_complete_physical_storage_costs(self):
        schema, statistics = catalog()
        enumeration = dict(input=dict(queries=[], history_metadata=dict(
            arrival_summary=dict(window_count=1, window_seconds=1))), candidates=candidates(), uses=[])
        physical = [physical_realization(candidate)[0] for candidate in enumeration['candidates']]
        planned = dict(complete=True, executes_queries=False, queries=[dict(
            id='candidate:' + candidate['id'], ok=True,
            columns=[dict(type='NODE') for _ in candidate['keys']] +
                    [dict(type=column['type']) for column in candidate['columns']]) for candidate in physical])
        source = dict(rows=10000, work=1)
        with tempfile.TemporaryDirectory() as directory:
            folder = Path(directory)
            (folder / 'schema.yaml').write_text(yaml.safe_dump(schema))
            (folder / 'statistics.json').write_text(json.dumps(statistics))
            with patch('myscripts.estimate_native_index_costs.EngineGuard',
                       return_value=Mock(digest='metadata-only-test', stats={})), \
                 patch('myscripts.estimate_native_index_costs.run_probe', return_value=planned) as probe, \
                 patch('myscripts.estimate_native_index_costs.estimate_plan', return_value=source):
                _, profile, _, coverage = estimate_native(enumeration, folder / 'schema.yaml',
                    folder / 'statistics.json', folder / 'unused-probe', folder / 'output')
            self.assertEqual(probe.call_count, 1)
            self.assertEqual([job['cypher'] for job in probe.call_args.args[1]['queries']],
                             [candidate['source_query'] for candidate in physical])
            self.assertFalse(coverage['source_estimation_failures'])
            evidence = json.loads((folder / 'output/cost-evidence.json').read_text())['candidate_storage']
            for candidate in physical:
                expected = estimate_native_storage(candidate, source, Statistics(statistics), schema)
                cid = candidate['id']
                self.assertEqual(int(profile['candidate_costs'][cid + '-native']['storage']['value']),
                                 expected['estimated_bytes'])
                self.assertEqual(evidence[cid]['physical_source_query'], candidate['source_query'])
                self.assertEqual(evidence[cid]['maintenance_layout'], expected['maintenance_layout'])


if __name__ == '__main__':
    unittest.main()
