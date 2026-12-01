"""Regression controls for immutable JSON metadata, without engine/DB calls."""
import copy
import json
import math
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from selection import hetionet_implicit_campaign as campaign
from selection.hetionet_cost_choice_experiment import reuse_materialization
from selection.select import digest, save


class ImmutableJsonTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)
        self.path = self.root / 'immutable.json'

    def test_nested_fractional_roundtrip_and_original_numeric_serialization(self):
        value = {'historical_build_wall_seconds': 648.576125,
                 'nested': [{'cost': 0.125, 'signed_zero': -0.0}, [1e-7, 7]],
                 'text': '0.125', 'complete': True}
        campaign.immutable(self.path, value)
        first = self.path.read_bytes()
        # Reproduce the caller's ordinary JSON loader versus select.read.
        loaded = json.loads(self.path.read_text())
        self.assertIsInstance(loaded['historical_build_wall_seconds'], float)
        self.assertIsInstance(campaign.read(self.path)['historical_build_wall_seconds'], str)
        campaign.immutable(self.path, loaded)
        campaign.immutable(self.path, copy.deepcopy(value))
        self.assertEqual(first, self.path.read_bytes())
        self.assertEqual(value, json.loads(self.path.read_text()))

    def test_real_nested_numeric_and_metadata_changes_are_rejected(self):
        value = {'time': {'seconds': 0.125}, 'budget_bytes': 2000000,
                 'selected': ['a', 'b'], 'engine_digest': 'frozen'}
        campaign.immutable(self.path, value)
        before = self.path.read_bytes()
        replacements = [
            {'time': {'seconds': math.nextafter(0.125, 1.0)}},
            {'budget_bytes': 2000001}, {'selected': ['b', 'a']},
            {'engine_digest': 'different'}, {'extra': 'field'}]
        for replacement in replacements:
            with self.subTest(replacement=replacement):
                with self.assertRaisesRegex(ValueError, 'Campaign inputs changed'):
                    campaign.immutable(self.path, {**value, **replacement})
                self.assertEqual(before, self.path.read_bytes())

    def test_numeric_strings_bool_integer_and_float_categories_do_not_collapse(self):
        pairs = [(1.5, '1.5'), ('1.5', 1.5), (True, 1), (1, True),
                 (1, 1.0), (1.0, 1), (-0.0, 0.0),
                 (1.5, ['decimal', '1.5']), (1, ['integer', '1'])]
        for index, (before, after) in enumerate(pairs):
            path = self.root / ('typed-' + str(index) + '.json')
            campaign.immutable(path, {'value': before})
            original = path.read_bytes()
            with self.subTest(before=before, after=after):
                with self.assertRaisesRegex(ValueError, 'Campaign inputs changed'):
                    campaign.immutable(path, {'value': after})
                self.assertEqual(original, path.read_bytes())

    def test_high_precision_persisted_decimal_does_not_round_to_new_float(self):
        self.path.write_text('{"value": 1.0000000000000001}\n')
        original = self.path.read_bytes()
        loaded = json.loads(self.path.read_text())
        self.assertEqual(1.0, loaded['value'])
        with self.assertRaisesRegex(ValueError, 'Campaign inputs changed'):
            campaign.immutable(self.path, loaded)
        self.assertEqual(original, self.path.read_bytes())

    def test_json_array_roundtrip_accepts_tuple_input_but_keeps_array_order(self):
        campaign.immutable(self.path, {'rows': [(1.25, 2), (3.5, 4)]})
        campaign.immutable(self.path, json.loads(self.path.read_text()))
        with self.assertRaisesRegex(ValueError, 'Campaign inputs changed'):
            campaign.immutable(self.path, {'rows': [(3.5, 4), (1.25, 2)]})

    def test_actual_reuse_materialization_is_idempotent_with_fractional_build_time(self):
        source, old, new = (self.root / name for name in ('source', 'old', 'new'))
        selected = ['a']
        builds = {'a': {'commands': ['FILL a() FROM (RETURN 1)']}}
        snapshot = [['graph', 100, 200], ['index', 10, 201]]
        config = {'database': '/original/source', 'database_snapshot': [['data', 1, 2]]}
        save(source / 'experiment.json', config)
        save(source / 'metadata-reserve/results.json', {
            'configuration': {**config, 'engine_digest': 'old-engine'},
            'results': [{'status': 'passed', 'selected': selected,
                         'actual_storage_bytes': 10, 'configuration_path': str(old)}]})
        save(old / 'selected.json', {'selected': selected, 'engine_digest': 'old-engine',
                                    'builds_sha256': digest(builds)})
        save(old / 'build-complete.json', {'selected': selected, 'storage_bytes': 10,
            'storage': {'a': {'value': 10, 'unit': 'bytes', 'allocated_file_growth_bytes': 8,
                             'metadata_allowance_bytes': 2, 'file_growth_bytes': {'index': 8}}},
            'database_snapshot': snapshot, 'build_wall_seconds': 648.576125})

        def clone(original, destination, expected):
            self.assertEqual(old / 'database', original)
            self.assertEqual(snapshot, expected)
            record = {'source': str(original), 'source_snapshot': expected, 'clone_snapshot': snapshot}
            save(destination.parent / 'clone-complete.json', record)
            return record

        with patch('selection.hetionet_cost_choice_experiment.clone_checked', side_effect=clone), \
             patch.object(campaign, 'database_snapshot', return_value=snapshot), \
             patch.object(campaign, 'materialize_native', side_effect=AssertionError('No DB build allowed')):
            first = reuse_materialization(source, selected, new, 10, builds, 'new-engine')
            before = {name: (new / name).read_bytes()
                      for name in ('reuse.json', 'selected.json', 'build-complete.json')}
            repeated = reuse_materialization(source, selected, new, 10, builds, 'new-engine')
            self.assertEqual(first, repeated)
            self.assertEqual(before, {name: (new / name).read_bytes() for name in before})
            result = json.loads((new / 'build-complete.json').read_text())
            self.assertEqual(648.576125, result['historical_build_wall_seconds'])
            self.assertEqual(0, result['build_wall_seconds'])
            self.assertFalse(json.loads((new / 'reuse.json').read_text())['timing_samples_reused'])
            with self.assertRaisesRegex(ValueError, 'Campaign inputs changed'):
                reuse_materialization(source, selected, new, 10, builds, 'another-engine')
            self.assertEqual(before, {name: (new / name).read_bytes() for name in before})
            self.assertFalse((new / 'measurements').exists())


if __name__ == '__main__':
    unittest.main()
