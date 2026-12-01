import importlib.util
import tempfile
import unittest
from pathlib import Path

import yaml

spec = importlib.util.spec_from_file_location(
    "index_storage", Path(__file__).resolve().parents[1] / "index_storage.py")
module = importlib.util.module_from_spec(spec)
spec.loader.exec_module(module)


class IndexStorageTests(unittest.TestCase):
    def test_column_mapping_strings_shared_files_and_bundled_relation(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            checkpoint = root / "checkpoint"
            checkpoint.mkdir()
            schema = {"schema": {
                "vertex_types": [{"type_name": "Person", "primary_keys": ["id"],
                    "properties": [{"property_id": i, "property_name": name}
                                   for i, name in enumerate(["id", "base", "country"])]}],
                "edge_types": [{"type_name": "Derived", "properties": [],
                    "vertex_type_pair_relations": [{"source_vertex": "Person",
                                                     "destination_vertex": "Person"}]}]}}
            (root / "graph.yaml").write_text(yaml.safe_dump(schema))
            sizes = {"vertex_table_Person.col_0": 100,
                     "vertex_table_Person.col_1.data": 40,
                     "vertex_table_Person.col_1.items": 16,
                     "vertex_table_Person.col_1.pos": 8,
                     "vertex_table_Person.col_10": 1000,
                     "ie_Person_Derived_Person.nbr": 48,
                     "oe_Person_Derived_Person.nbr": 48,
                     "statistics_Person_Derived_Person": 8,
                     "oe_Person_Derived_PersonExtra.nbr": 1000}
            for name, size in sizes.items():
                (checkpoint / name).write_bytes(b"x" * size)
            manifest = {"indexes": {
                "a": {"columns": [["Person", "country"]], "relations": ["Derived"]},
                "b": {"columns": [["Person", "country"]]}}}
            result = module.measure(root, manifest)
            self.assertEqual(result["indexes"]["a"]["column_bytes"], 64)
            self.assertEqual(result["indexes"]["a"]["materialized_relation_bytes"], 104)
            self.assertEqual(result["indexes"]["b"]["total_bytes"], 64)
            self.assertEqual(result["unique_total_bytes"], 168)
            manifest["indexes"]["b"]["columns"] = [["Person", "missing"]]
            with self.assertRaises(ValueError):
                module.measure(root, manifest)


if __name__ == "__main__":
    unittest.main()
