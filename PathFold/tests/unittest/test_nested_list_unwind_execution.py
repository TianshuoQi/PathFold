"""UNWIND removes one nested-list layer and preserves parent row offsets."""
import json
from pathlib import Path
import subprocess
import tempfile
import unittest

from myscripts.index_runtime_batches import runner_environment

RUNNER = Path(__file__).resolve().parents[2] / "build/tests/unittest/index_rewrite_fixture_runner"


@unittest.skipUnless(RUNNER.is_file(), "Build index_rewrite_fixture_runner")
class NestedListUnwindExecutionTests(unittest.TestCase):
    def test_collect_nested_lists_empty_children_and_repeated_parent_offsets(self):
        queries = [
            {"id": "collected", "cypher": "UNWIND [1,2,1] AS n "
             "WITH collect([cast(n,'DOUBLE'),cast(n+10,'DOUBLE')]) AS nested "
             "UNWIND nested AS pair RETURN pair"},
            {"id": "empty-child", "cypher": "MATCH(n:EmptyItem) WITH collect(n.id) AS empty "
             "WITH [[empty,[1,2]],[[3]]] AS nested "
             "UNWIND nested AS lists UNWIND lists AS items RETURN items"},
            {"id": "parent-offsets", "cypher": "UNWIND [1,2] AS id WITH id,[[id],[id+10]] AS xs "
             "UNWIND xs AS x UNWIND x AS v RETURN id,v ORDER BY id,v"},
        ]
        with tempfile.TemporaryDirectory() as temporary:
            ip, op = Path(temporary) / "input.json", Path(temporary) / "output.json"
            ip.write_text(json.dumps({"commands": ["CREATE NODE TABLE EmptyItem(id INT64,PRIMARY KEY(id))"], "queries": queries}))
            result = subprocess.run([str(RUNNER), str(ip), str(op)], capture_output=True,
                                    text=True, timeout=30, env=runner_environment())
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            rows = {q["id"]: q for q in json.loads(op.read_text())["queries"]}
        self.assertTrue(all(q["ok"] for q in rows.values()), rows)
        self.assertEqual(sorted(rows["collected"]["rows"]), [[[1.0, 11.0]], [[1.0, 11.0]], [[2.0, 12.0]]])
        self.assertEqual(rows["collected"]["types"], [{"list_array": "double_array"}])
        self.assertEqual(sorted(rows["empty-child"]["rows"]), [[[]], [[1, 2]], [[3]]])
        self.assertEqual(rows["empty-child"]["types"], [{"list_array": "int64_array"}])
        self.assertEqual(rows["parent-offsets"]["rows"], [[1, 1], [1, 11], [2, 2], [2, 12]])
        self.assertEqual(rows["parent-offsets"]["types"], ["int64_array", "int64_array"])


if __name__ == "__main__":
    unittest.main()
