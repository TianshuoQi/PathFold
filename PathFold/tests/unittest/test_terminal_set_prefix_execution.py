"""Complete original SET statements retain parallel physical edges and values."""

import json
from pathlib import Path
import subprocess
import tempfile
import unittest

from myscripts.index_runtime_batches import runner_environment


ROOT = Path(__file__).resolve().parents[2]
RUNNER = ROOT / "build/tests/unittest/index_rewrite_fixture_runner"


@unittest.skipUnless(RUNNER.is_file(), "Build index_rewrite_fixture_runner")
class TerminalSetPrefixExecution(unittest.TestCase):
    def run_fixture(self, aggregate, distinct_seed, mutate, implicit):
        commands = [
            "CREATE NODE TABLE P(id INT64,PRIMARY KEY(id))",
            "CREATE REL TABLE K(FROM P TO P,weight DOUBLE DEFAULT -1.0,iv_value DOUBLE,iv_present BOOL DEFAULT false)",
            "CREATE REL TABLE R(FROM P TO P,x INT64)",
            "CREATE(:P{id:1}),(:P{id:2}),(:P{id:3})",
        ]
        for source, target in [(1, 2), (1, 2), (2, 3)]:
            commands.append(f"MATCH(a:P),(b:P) WHERE a.id={source} AND b.id={target} CREATE(a)-[:K]->(b)")
        for source, target, value in [(1, 2, 3), (1, 2, 7), (2, 1, 0)]:
            commands.append(f"MATCH(a:P),(b:P) WHERE a.id={source} AND b.id={target} CREATE(a)-[:R{{x:{value}}}]->(b)")
        expression = "CASE WHEN n IS NULL THEN 13.0 ELSE CAST(n+1,'DOUBLE') END"
        seed = "WITH DISTINCT a,b " if distinct_seed else ""
        commands.append("FILL K(iv_value,iv_present) FROM (MATCH(a:P)-[:K]->(b:P) "
                        f"{seed}OPTIONAL MATCH(a)-[r:R]->(b) WITH a,b,{aggregate} AS n "
                        f"WITH a,b,{expression} AS value RETURN a.id,b.id,value,true)")
        original = ("MATCH(a:P)-[k:K]->(b:P) OPTIONAL MATCH(a)-[r:R]->(b) "
                    f"WITH k,{aggregate} AS n SET k.weight={expression}")
        commands.extend([original, original])
        if mutate:
            commands.extend([
                "MATCH(a:P),(b:P) WHERE a.id=1 AND b.id=2 CREATE(a)-[:R{x:1}]->(b)",
                original,
            ])
        queries = [{"id": "weights", "cypher": "MATCH(a:P)-[k:K]->(b:P) "
                    "RETURN a.id,b.id,k.weight,k.iv_value,k.iv_present ORDER BY a.id,b.id"}]
        with tempfile.TemporaryDirectory() as directory:
            source = Path(directory) / "input.json"
            output = Path(directory) / "output.json"
            source.write_text(json.dumps({"commands": commands, "queries": queries}))
            process = subprocess.run([str(RUNNER), str(source), str(output)], text=True,
                                     capture_output=True, timeout=90,
                                     env=runner_environment(implicit_rewrite=implicit))
            self.assertEqual(process.returncode, 0, process.stdout + process.stderr)
            result = json.loads(output.read_text())["queries"][0]
            self.assertTrue(result["ok"], result)
        return result["rows"]

    def test_distinct_endpoint_count_keeps_parallel_updates_and_source_refresh(self):
        for mutate in [False, True]:
            with self.subTest(mutate=mutate):
                baseline = self.run_fixture("count(r)", True, mutate, False)
                rewritten = self.run_fixture("count(r)", True, mutate, True)
                self.assertEqual(rewritten, baseline)
                value = 4.0 if mutate else 3.0
                self.assertEqual(rewritten, [[1, 2, value, value, True],
                                            [1, 2, value, value, True],
                                            [2, 3, 1.0, 1.0, True]])

    def test_integer_minimum_preserves_optional_null_default(self):
        for mutate in [False, True]:
            with self.subTest(mutate=mutate):
                baseline = self.run_fixture("min(r.x)", False, mutate, False)
                rewritten = self.run_fixture("min(r.x)", False, mutate, True)
                self.assertEqual(rewritten, baseline)
                value = 2.0 if mutate else 4.0
                self.assertEqual(rewritten, [[1, 2, value, value, True],
                                            [1, 2, value, value, True],
                                            [2, 3, 13.0, 13.0, True]])

    def test_naive_pair_grouped_count_cannot_replace_per_edge_count(self):
        baseline = self.run_fixture("count(r)", False, False, False)
        rewritten = self.run_fixture("count(r)", False, False, True)
        self.assertEqual(rewritten, baseline)
        self.assertEqual(rewritten, [[1, 2, 3.0, 5.0, True], [1, 2, 3.0, 5.0, True],
                                     [2, 3, 1.0, 1.0, True]])


if __name__ == "__main__":
    unittest.main()
