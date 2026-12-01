import json
from pathlib import Path
import tempfile
import unittest

from selection.select import digest
from selection.storage_bound_prices import SOURCE_FILES, export
from selection.tests.test_storage_row_bounds import candidate, statistics


class StorageBoundPriceExport(unittest.TestCase):
    def make_source(self, folder):
        source = Path(folder) / 'source'
        c = candidate('MATCH (a:A)-[:R]->(b:B) RETURN a,b,COUNT(*)')
        data = statistics({'A':10, 'B':10}, [('R','A','B',i,i) for i in range(8)])
        native = dict(c, id='I-test-native', enumerated_candidate_id='I-test')
        files = {name: {} for name in SOURCE_FILES}
        files.update({
            'enumeration/result.json': dict(input={'queries':[]}, candidates=[c]),
            'enumeration/budget/storage-estimates.json': {'I-test': dict(
                source_query_sha256=digest(c['source_query']), definition_key=c['definition_key'],
                estimated_source_rows=1, estimated_materialized_rows=1)},
            'plans/native-enumeration.json': dict(candidates=[native]),
            'prepare/statistics.json': data,
            'catalog/completed.json': dict(storage={'I-test-native': dict(unit='bytes', value=1)})})
        for name, value in files.items():
            path = source / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(json.dumps(value))
        return source

    def test_export_preserves_source_and_has_complete_identity(self):
        with tempfile.TemporaryDirectory() as folder:
            source = self.make_source(folder)
            before = {str(path):path.read_bytes() for path in source.rglob('*') if path.is_file()}
            output = Path(folder) / 'prices.json'
            result = export(source, output)
            self.assertEqual(before, {str(path):path.read_bytes() for path in source.rglob('*') if path.is_file()})
            self.assertEqual(result['comparison']['candidate_count'], 1)
            self.assertEqual(result['comparison']['unchanged_point_cardinalities'], 1)
            row = result['storage']['I-test-native']
            self.assertEqual(row['source_point_rows'], 1)
            self.assertEqual(row['storage_budget_rows'], 8)
            self.assertEqual(row['value'], row['physical_estimate']['estimated_bytes']+16384)
            provenance = result['provenance']
            self.assertEqual(set(provenance['source_sha256']), {str(source / name) for name in SOURCE_FILES})
            self.assertIn(str(Path(__file__).resolve().parents[1] / 'storage_bound_prices.py'), provenance['implementation_sha256'])
            self.assertFalse(provenance['changes_query_cost_cardinality'])
            self.assertFalse(provenance['uses_measured_candidate_rows'])
            self.assertEqual(provenance['metadata_preparations'], 0)
            with self.assertRaises(FileExistsError):
                export(source, output)

    def test_export_rejects_source_mutation_and_pool_drift(self):
        with tempfile.TemporaryDirectory() as folder:
            source = self.make_source(folder)
            with self.assertRaisesRegex(ValueError, 'frozen source'):
                export(source, source / 'override.json')
            path = source / 'catalog/completed.json'
            changed = json.loads(path.read_text())
            changed['storage']['I-extra-native'] = dict(unit='bytes', value=1)
            path.write_text(json.dumps(changed))
            with self.assertRaisesRegex(ValueError, 'agree exactly'):
                export(source, Path(folder) / 'prices.json')


if __name__ == '__main__':
    unittest.main()
