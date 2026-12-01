"""Hash-join build scans must not read aliases from the probe branch."""
import json
from pathlib import Path
import subprocess
import tempfile
import unittest

from myscripts.index_execution_boundaries import preserve_match_boundaries
from myscripts.index_runtime_batches import runner_environment

RUNNER = Path(__file__).resolve().parents[2] / "build/tests/unittest/index_rewrite_fixture_runner"


@unittest.skipUnless(RUNNER.is_file(), "Build index_rewrite_fixture_runner")
class PrimaryKeyJoinScopeExecutionTests(unittest.TestCase):
    def test_property_join_aliases_create_and_upstream_list_lookup(self):
        commands = [
            "CREATE NODE TABLE N(id INT64,PRIMARY KEY(id))",
            "CREATE NODE TABLE M(id INT64,PRIMARY KEY(id))",
            "CREATE REL TABLE R(FROM N TO N)",
            "CREATE REL TABLE Q(FROM N TO M)",
            "CREATE(:N {id:1}),(:N {id:2}),(:N {id:3}),(:N {id:4})",
            "CREATE(:M {id:1}),(:M {id:2}),(:M {id:3})",
            "MATCH(a:N {id:1}),(b:N {id:2}) CREATE(a)-[:R]->(b)",
            "MATCH(a:N {id:1}),(b:N {id:2}) CREATE(a)-[:R]->(b)",
            "MATCH(a:N {id:1}),(b:N {id:3}) CREATE(a)-[:R]->(b)",
            "MATCH(a:N),(b:M) WHERE a.id=b.id CREATE(a)-[:Q]->(b)",
        ]
        cases = [
            ("alias", "MATCH(n:N) WHERE n.id=1 WITH n AS a MATCH(a)-[:R]->(b:N) "
             "MATCH(c:N) WHERE c.id=b.id RETURN a.id AS aId,b.id AS bId,c.id AS cId ORDER BY aId,bId,cId",
             [[1, 2, 2], [1, 2, 2], [1, 3, 3]]),
            ("created", "MATCH(a:N)-[:Q]->(b:M) RETURN a.id AS aId,b.id AS bId ORDER BY aId,bId",
             [[1, 1], [2, 2], [3, 3]]),
            ("list-lookup", "UNWIND [[1,11],[2,22],[1,33]] AS entry MATCH(n:N) WHERE n.id=entry[0] "
             "RETURN entry[1] AS value,n.id AS id ORDER BY value",
             [[11, 1], [22, 2], [33, 1]]),
        ]
        queries = []
        for name, cypher, _ in cases:
            queries.extend([{"id": name, "cypher": cypher},
                            {"id": name + "-bounded", "cypher": preserve_match_boundaries(cypher)}])
        with tempfile.TemporaryDirectory() as temporary:
            ip, op = Path(temporary) / "input.json", Path(temporary) / "output.json"
            ip.write_text(json.dumps({"commands": commands, "queries": queries}))
            result = subprocess.run([str(RUNNER), str(ip), str(op)], capture_output=True,
                                    text=True, timeout=45, env=runner_environment())
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            actual = {q["id"]: q for q in json.loads(op.read_text())["queries"]}
        for name, _, expected in cases:
            for suffix in ("", "-bounded"):
                row = actual[name + suffix]
                self.assertTrue(row["ok"], row)
                self.assertEqual(row["rows"], expected)
                self.assertEqual(row["columns"], actual[name]["columns"])
                self.assertEqual(row["types"], ["int64_array"] * len(expected[0]))


if __name__ == "__main__":
    unittest.main()
