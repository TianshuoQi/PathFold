import copy
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from selection.hetionet_cost_storage_revision import (check_hashes, load_verified_measurement,
    revise_storage, validate_storage)
from selection.select import save


class StorageRevisionTests(unittest.TestCase):
    def setUp(self):
        self.problem = {'candidates': [{'id': 'a', 'size_bytes': 100000},
                                       {'id': 'b', 'size_bytes': 200000}],
                        'queries': [{'id': 'q', 'baseline_cost': 55,
                                     'plans': [{'id': 'p', 'requires': ['a'], 'cost': 7}]}],
                        'other_provenance': {'frozen': True}}

    def test_maximum_observation_raises_only_storage(self):
        original = copy.deepcopy(self.problem)
        updated, changes = revise_storage(self.problem, {'a': [{'value': 90000}, {'value': 110000}]})
        self.assertEqual(updated['candidates'][0]['size_bytes'], 126384)
        self.assertEqual(updated['candidates'][1], original['candidates'][1])
        updated['candidates'][0]['size_bytes'] = 100000
        self.assertEqual(updated, original)
        self.assertEqual(self.problem, original)
        self.assertEqual(len(changes), 1)

    def test_existing_reserve_is_not_compounded(self):
        first, _ = revise_storage(self.problem, {'a': [{'value': 110000}]})
        second, changes = revise_storage(first, {'a': [{'value': 110000}]})
        self.assertEqual(first, second)
        self.assertEqual(changes, [])

    def test_lower_observation_never_reduces_price(self):
        updated, changes = revise_storage(self.problem, {'a': [{'value': 1}]})
        self.assertEqual(updated, self.problem)
        self.assertEqual(changes, [])

    def test_unknown_candidate_is_rejected(self):
        with self.assertRaisesRegex(ValueError, 'unknown candidate'):
            revise_storage(self.problem, {'missing': [{'value': 1}]})

    def test_incomplete_or_noninteger_observation_is_rejected(self):
        for value in [0, -1, True, 1.5, '1000']:
            with self.subTest(value=value), self.assertRaises(ValueError):
                revise_storage(self.problem, {'a': [{'value': value}]})

    def test_storage_uses_positive_file_growth_and_per_ddl_allowance(self):
        row = {'unit': 'bytes', 'metadata_allowance_bytes': 8192,
               'allocated_file_growth_bytes': 12288,
               'file_growth_bytes': {'a': 4096, 'b': 8192}, 'value': 20480}
        commands = ['ALTER TABLE A ADD x INT64;', 'ALTER TABLE A ADD y INT64;', 'FILL A(x) FROM (...)']
        validate_storage(row, commands)
        row['value'] += 4096
        with self.assertRaises(ValueError):
            validate_storage(row, commands)

    def test_changed_evidence_is_rejected(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'evidence.json'
            path.write_text('{}')
            with self.assertRaisesRegex(ValueError, 'changed'):
                check_hashes({str(path): 'wrong'})

    def test_missing_old_checkpoint_never_executes_replacement(self):
        with tempfile.TemporaryDirectory() as directory:
            folder = Path(directory)
            save(folder / 'validated.json', {'database': str(folder / 'database')})
            save(folder / 'database-snapshot.json', [])
            cfg = {'runs': 5, 'warmup': 1, 'query_timeout_seconds': 600}
            workload = [{'id': 'q', 'cypher': 'RETURN 1', 'model_query_id': 'Q', 'count': 1}]
            guard = type('Guard', (), {'digest': 'engine'})()
            with patch('selection.hetionet_cost_storage_revision.campaign.require_snapshot'), \
                    patch('subprocess.Popen') as execute:
                with self.assertRaises(FileNotFoundError):
                    load_verified_measurement(cfg, folder, workload, guard, {})
                execute.assert_not_called()


if __name__ == '__main__':
    unittest.main()
