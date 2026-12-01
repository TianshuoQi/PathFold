"""Mandatory prefix filters retain multiplicity and OPTIONAL keeps NULL rows."""

import json
from pathlib import Path
import subprocess
import tempfile
import unittest

from myscripts.index_runtime_batches import runner_environment


ROOT = Path(__file__).resolve().parents[2]
RUNNER = ROOT / "build/tests/unittest/index_rewrite_fixture_runner"


@unittest.skipUnless(RUNNER.is_file(), "Build index_rewrite_fixture_runner")
class CorrelatedFilterExecutionTests(unittest.TestCase):
    def test_prefix_filters_preserve_parallel_edges_and_optional_guards(self):
        commands = [
            "CREATE NODE TABLE V(id INT64,x INT64,PRIMARY KEY(id))",
            "CREATE REL TABLE E(FROM V TO V)",
            "CREATE(:V{id:1,x:5}),(:V{id:2,x:2}),(:V{id:3,x:NULL}),(:V{id:4,x:0})",
        ]
        for source, target in [(1, 2), (1, 2), (2, 2), (3, 2), (4, 2), (1, 3)]:
            commands.append(f"MATCH(a:V),(b:V) WHERE a.id={source} AND b.id={target} CREATE(a)-[:E]->(b)")
        # Primitive property storage may represent a missing integer as zero.
        # Produce and independently verify SQL UNKNOWN in the expression layer.
        guard = "(CASE WHEN a.id=3 THEN NULL ELSE a.x END)>0"
        queries = [
            {"id": "guard", "cypher": f"MATCH(a:V) RETURN a.id,{guard} AS guard ORDER BY a.id"},
            {"id": "mandatory", "cypher": "MATCH(a:V) WITH DISTINCT a "
             f"MATCH(a)-[:E]->(b:V) WHERE {guard} AND b.x=2 "
             "RETURN a.id,b.id ORDER BY a.id,b.id"},
            {"id": "single", "cypher": "MATCH(a:V)-[:E]->(b:V) "
             f"WHERE {guard} AND b.x=2 RETURN a.id,b.id ORDER BY a.id,b.id"},
            {"id": "optional", "cypher": "MATCH(a:V) WITH DISTINCT a "
             f"OPTIONAL MATCH(a)-[:E]->(b:V) WHERE {guard} AND b.x=2 "
             "RETURN a.id,b.id ORDER BY a.id,b.id"},
        ]
        with tempfile.TemporaryDirectory() as directory:
            source = Path(directory) / "input.json"
            output = Path(directory) / "output.json"
            source.write_text(json.dumps({"commands": commands, "queries": queries}))
            process = subprocess.run([str(RUNNER), str(source), str(output)],
                                     env=runner_environment(), capture_output=True,
                                     text=True, timeout=60)
            self.assertEqual(process.returncode, 0, process.stdout + process.stderr)
            results = {row["id"]: row for row in json.loads(output.read_text())["queries"]}
        for row in results.values():
            self.assertTrue(row["ok"], row)
        self.assertEqual(results["guard"]["rows"], [[1, True], [2, True], [3, None], [4, False]])
        self.assertEqual(results["mandatory"]["rows"], [[1, 2], [1, 2], [2, 2]])
        self.assertEqual(results["mandatory"]["rows"], results["single"]["rows"])
        self.assertEqual(results["optional"]["rows"],
                         [[1, 2], [1, 2], [2, 2], [3, None], [4, None]])


if __name__ == "__main__":
    unittest.main()
