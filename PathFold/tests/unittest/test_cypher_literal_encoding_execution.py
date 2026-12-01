"""Literal/parameter equivalence through the real Cypher parser and executor."""
import json
import os
from pathlib import Path
import subprocess
import tempfile
import unittest

from myscripts.enumerate_bi_history import typed_literal
from myscripts.index_runtime_batches import runner_environment


ROOT = Path(__file__).resolve().parents[2]
RUNNER = Path(os.environ.get("NEUG_LITERAL_TEST_RUNNER", str(
    ROOT / "build/tests/unittest/index_rewrite_fixture_runner"))).resolve()


@unittest.skipUnless(RUNNER.is_file(), "Build index_rewrite_fixture_runner")
class CypherLiteralExecutionTests(unittest.TestCase):
    def test_literals_equal_independently_bound_parameters_including_controls(self):
        values = [
            "", "ordinary ASCII", "New_Harvest_–_First_Gathering", "中文 café 😀",
            "single' and double\" quotes", "\\", "ends\\", r"\u2013\n\t\U0001f600",
            "line1\nline2\r\nline3\ttab\bbackspace\fformfeed", "\u2028\u2029",
            ''.join(chr(code) for code in range(1, 32)) + chr(127),
            '\\"\'; MATCH (n) DELETE n; // $tag ${} `quoted`\n/* still string */',
        ]
        queries = []
        for number, value in enumerate(values):
            literal = typed_literal(value, "STRING")
            queries.append(dict(id=str(number),
                cypher=f"RETURN {literal} AS literal, $expected AS bound, "
                       f"{literal} = $expected AS agrees",
                parameters={"expected": value}, parameter_types={"expected": "STRING"}))
        # A parser/executor negative control proves the old JSON encoder changed
        # data; this expected mismatch is evidence, never a passing value oracle.
        old = json.dumps(values[2], ensure_ascii=True)
        queries.append(dict(id="old-json-negative-control",
            cypher=f"RETURN CAST({old}, 'STRING') AS literal, $expected AS bound",
            parameters={"expected": values[2]}, parameter_types={"expected": "STRING"}))
        with tempfile.TemporaryDirectory() as temporary:
            ip, op = Path(temporary)/"input.json", Path(temporary)/"output.json"
            ip.write_text(json.dumps(dict(commands=[], queries=queries), ensure_ascii=False))
            result = subprocess.run([str(RUNNER), str(ip), str(op)], capture_output=True,
                                    text=True, timeout=60, env=runner_environment())
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            rows = {q["id"]: q for q in json.loads(op.read_text())["queries"]}
        self.assertEqual(len(rows), len(values) + 1)
        for number, expected in enumerate(values):
            with self.subTest(number=number, value=repr(expected)):
                row = rows[str(number)]
                self.assertTrue(row["ok"], row)
                self.assertEqual(row["rows"], [[expected, expected, True]])
                self.assertEqual(row["types"], ["string_array", "string_array", "bool_array"])
        old_row = rows["old-json-negative-control"]
        self.assertTrue(old_row["ok"], old_row)
        self.assertEqual(old_row["rows"], [["New_Harvest_u2013_First_Gathering", values[2]]])


if __name__ == "__main__":
    unittest.main()
