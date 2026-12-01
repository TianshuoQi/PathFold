"""Generated quoted parameters use ordinary API names and fail clearly if absent."""
import json
from pathlib import Path
import subprocess
import tempfile
import unittest

from myscripts.index_runtime_batches import runner_environment

RUNNER = Path(__file__).resolve().parents[2] / "build/tests/unittest/index_rewrite_fixture_runner"


@unittest.skipUnless(RUNNER.is_file(), "Build index_rewrite_fixture_runner")
class RuntimeParameterBindingExecutionTests(unittest.TestCase):
    def test_quoted_names_typed_intervals_rebinding_and_missing_parameter(self):
        commands = [
            "CREATE NODE TABLE Item(id INT64,name STRING,createdAt TIMESTAMP,PRIMARY KEY(id))",
            "CREATE(:Item {id:1,name:'T',createdAt:TIMESTAMP('2020-01-01')}),"
            "(:Item {id:2,name:'U',createdAt:TIMESTAMP('2020-01-03')})",
        ]
        queries = []
        for identifier, spelling, key, value in [
            ("plain", "$tag", "tag", "T"), ("quoted", "$`tag`", "tag", "T"),
            ("spaced", "$`tag value`", "tag value", "U"),
            ("rebound", "$`tag`", "tag", "U"),
        ]:
            queries.append({"id": identifier, "cypher": "MATCH(n:Item) WHERE n.name=" + spelling +
                            " RETURN n.id AS id ORDER BY id", "parameters": {key: value},
                            "parameter_types": {key: "STRING"}})
        queries.extend([
            {"id": "typed-time", "cypher": "MATCH(n:Item) WHERE n.createdAt+$`delay interval` >= $cutoff "
             "RETURN n.id AS id ORDER BY id", "parameters": {"delay interval": "1 day", "cutoff": "2020-01-02"},
             "parameter_types": {"delay interval": "INTERVAL", "cutoff": "TIMESTAMP"}},
            {"id": "missing", "cypher": "MATCH(n:Item) WHERE n.name=$missing RETURN n.id AS id",
             "parameters": {}, "parameter_types": {"missing": "STRING"}},
        ])
        with tempfile.TemporaryDirectory() as temporary:
            ip, op = Path(temporary) / "input.json", Path(temporary) / "output.json"
            ip.write_text(json.dumps({"commands": commands, "queries": queries}))
            result = subprocess.run([str(RUNNER), str(ip), str(op)], capture_output=True,
                                    text=True, timeout=45, env=runner_environment())
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            rows = {q["id"]: q for q in json.loads(op.read_text())["queries"]}
        for identifier, expected in [("plain", [[1]]), ("quoted", [[1]]), ("spaced", [[2]]),
                                     ("rebound", [[2]]), ("typed-time", [[1], [2]])]:
            self.assertTrue(rows[identifier]["ok"], rows[identifier])
            self.assertEqual(rows[identifier]["rows"], expected)
            self.assertEqual(rows[identifier]["columns"], ["id"])
            self.assertEqual(rows[identifier]["types"], ["int64_array"])
        self.assertFalse(rows["missing"]["ok"])
        self.assertIn("Missing query parameter: missing", rows["missing"]["error"])


if __name__ == "__main__":
    unittest.main()
