"""Validate explicit source-statistics requests before any database is opened.

All requests name a nonexistent path. Positive parser controls must reach only
the existing-directory check; negative controls must fail earlier. Graph counts,
resource boundaries and the fixed distinct-neighbor cap have separate C++ tests.
"""
import json
import os
from pathlib import Path
import subprocess
import tempfile
import unittest


ROOT = Path(__file__).resolve().parents[2]
BINARY = Path(os.environ.get('INDEX_QUERY_ESTIMATOR',
    ROOT / 'build/examples/cpp/estimate_index_queries'))


@unittest.skipUnless(BINARY.is_file(), 'Build estimate_index_queries first')
class SourceStatisticsCollectionInput(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.directory = Path(self.temporary.name)
        self.database = self.directory / 'database-must-not-exist'
        self.request = dict(database_path=str(self.database), queries=[],
                            statistics_collection_limits={})

    def assert_error(self, request, expected):
        source, output = self.directory / 'input.json', self.directory / 'output.json'
        source.write_text(request if isinstance(request, str) else json.dumps(request))
        result = subprocess.run([str(BINARY), str(source), str(output)],
            capture_output=True, text=True, timeout=20)
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertIn(expected, result.stderr)
        self.assertNotIn('Cannot open read-only database', result.stderr)
        self.assertFalse(output.exists())
        self.assertFalse(self.database.exists())

    def test_valid_uint64_limits_stop_at_missing_path_without_opening_database(self):
        for limits in ({}, {'vertex_slots': 0, 'edge_visits': 0, 'pair_vertex_visits': 0},
                       {'vertex_slots': 26109555, 'edge_visits': 44393352,
                        'pair_vertex_visits': 100293461},
                       {'vertex_slots': 2**64-1, 'edge_visits': 2**64-1,
                        'pair_vertex_visits': 2**64-1}):
            with self.subTest(limits=limits):
                self.assert_error(dict(self.request, statistics_collection_limits=limits),
                    'database_path must name an existing NeuG database')

    def test_limits_must_be_an_object_even_when_null(self):
        for value in (None, False, 0, [], 'limits'):
            with self.subTest(value=value):
                self.assert_error(dict(self.request, statistics_collection_limits=value),
                    'statistics_collection_limits must be an object')

    def test_only_unsigned_integer_limits_are_accepted(self):
        for name in ('vertex_slots', 'edge_visits', 'pair_vertex_visits',
                     'property_vertex_visits', 'property_max_distinct_values'):
            for value in (False, True, -1, 1.0, 0.5, '1', None, {}, [], 2**64):
                with self.subTest(name=name, value=value):
                    self.assert_error(dict(self.request,
                        statistics_collection_limits={name: value}),
                        f'statistics_collection_limits.{name} must be uint64')

    def test_fixed_caps_and_unknown_fields_cannot_be_overridden(self):
        for name in ('maximum_endpoints_per_vertex_type',
                     'maximum_distinct_neighbors_per_owner', 'edge_visit'):
            with self.subTest(name=name):
                self.assert_error(dict(self.request, statistics_collection_limits={name: 999999}),
                    'Unknown statistics_collection_limits field: ' + name)

    def test_duplicate_budget_and_top_level_fields_are_rejected(self):
        prefix = '{"database_path":' + json.dumps(str(self.database)) + ',"queries":[],'
        self.assert_error(prefix + '"statistics_collection_limits":{"edge_visits":1,"edge_visits":2}}',
            'Duplicate statistics_collection_limits field: edge_visits')
        self.assert_error(prefix + '"statistics_collection_limits":{},"statistics_collection_limits":{}}',
            'Duplicate statistics_collection_limits option')
        self.assert_error(prefix + '"statistics_collection_limits":{},"queries":[]}',
            'Duplicate source-statistics export field: queries')

    def test_explicit_collection_rejects_statistics_or_catalog_inputs_even_if_empty(self):
        for name, value in [('stats_path', None), ('schema', 'old-schema.yaml'),
                            ('catalog_properties', []), ('catalog_fills', []),
                            ('candidates', []), ('catalog_entries', []),
                            ('materialized_candidates', []), ('extra', True)]:
            with self.subTest(name=name):
                self.assert_error(dict(self.request, **{name: value}),
                    'requires source-only export; forbidden field: ' + name)

    def test_source_path_and_empty_query_list_are_required(self):
        self.assert_error(dict(self.request, queries=[dict(id='q', cypher='RETURN 1')]),
            'requires database_path and empty queries')
        for value in (None, '', False, 123):
            with self.subTest(database_path=value):
                self.assert_error(dict(self.request, database_path=value),
                    'requires database_path and empty queries')
        without = dict(self.request)
        without.pop('database_path')
        self.assert_error(without, 'requires database_path and empty queries')

    def test_invalid_export_paths_are_rejected_before_database_access(self):
        for name in ('schema_output', 'stats_output'):
            for value in (None, '', False, 123):
                with self.subTest(name=name, value=value):
                    self.assert_error(dict(self.request, **{name: value}),
                        f'Source-statistics {name} must be a nonempty path')


if __name__ == '__main__':
    unittest.main()
