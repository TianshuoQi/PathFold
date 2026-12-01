"""OPTIONAL WHERE restricts its match even when it only reads an outer key."""
import json
from pathlib import Path
import subprocess
import tempfile
import unittest


ROOT = Path(__file__).resolve().parents[2]
RUNNER = ROOT / "build/tests/unittest/index_rewrite_fixture_runner"


@unittest.skipUnless(RUNNER.is_file(), "Build index_rewrite_fixture_runner")
class OptionalBoundPredicateExecutionTests(unittest.TestCase):
    def test_anchor_predicates_preserve_outer_rows_and_optional_multiplicity(self):
        commands = [
            "CREATE NODE TABLE Person(id INT64,PRIMARY KEY(id))",
            "CREATE NODE TABLE Message(id INT64,gate INT64,PRIMARY KEY(id))",
            "CREATE REL TABLE LIKES(FROM Person TO Message)",
            "CREATE (:Person {id:2}),(:Person {id:9})",
            "CREATE (:Message {id:1}),(:Message {id:2,gate:0}),(:Message {id:3,gate:1}),(:Message {id:4})",
            "MATCH (p:Person),(m:Message) WHERE p.id=2 AND m.id<=3 CREATE (p)-[:LIKES]->(m)",
            "MATCH (p:Person),(m:Message) WHERE p.id=9 AND m.id=3 CREATE (p)-[:LIKES]->(m)",
        ]
        cases = {
            "anchor_range": ("m.id>2", [0, 0, 2, 0]),
            # Omitted stored INT64 properties default to zero in this engine;
            # a CASE expression supplies a real NULL with a validity marker.
            "defaulted_anchor": ("m.gate>0", [0, 0, 2, 0]),
            "nullable_anchor": ("(CASE WHEN m.id=1 THEN CAST(NULL,'INT64') ELSE m.id END)>2", [0, 0, 2, 0]),
            "anchor_null": ("(CASE WHEN m.id=1 THEN CAST(NULL,'INT64') ELSE m.id END) IS NULL", [1, 0, 0, 0]),
            "null_parameter": ("m.id>CAST(NULL,'INT64')", [0, 0, 0, 0]),
            "anchor_pk": ("m.id=1", [1, 0, 0, 0]),
            "missing_anchor_pk": ("m.id=99", [0, 0, 0, 0]),
            "anchor_and_neighbor": ("m.id>2 AND p.id<5", [0, 0, 1, 0]),
            "anchor_or_neighbor": ("m.id=1 OR p.id=9", [1, 0, 1, 0]),
            "neighbor_only": ("p.id>5", [0, 0, 1, 0]),
            "false": ("false", [0, 0, 0, 0]),
            "true": ("true", [1, 1, 2, 0]),
            "nullable_or_neighbor": ("m.gate>0 OR p.id=2", [1, 1, 2, 0]),
        }
        queries = [{"id": name,
                    "cypher": "MATCH (m:Message) OPTIONAL MATCH (m)<-[:LIKES]-(p:Person) WHERE " + predicate +
                              " RETURN m.id,count(p) AS c ORDER BY m.id"}
                   for name, (predicate, counts) in cases.items()]
        queries.append({"id": "null_witness", "cypher":
                        "MATCH(m:Message) RETURN m.id,CASE WHEN m.id=1 THEN CAST(NULL,'INT64') ELSE m.id END AS v ORDER BY m.id"})
        with tempfile.TemporaryDirectory() as directory:
            folder = Path(directory)
            source, target = folder / "input.json", folder / "output.json"
            source.write_text(json.dumps({"commands": commands, "queries": queries}))
            result = subprocess.run([str(RUNNER), str(source), str(target)], capture_output=True, text=True, timeout=45)
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            rows = {q["id"]: q for q in json.loads(target.read_text())["queries"]}
            self.assertTrue(rows["null_witness"]["ok"], rows["null_witness"])
            self.assertEqual(rows["null_witness"]["rows"], [[1, None], [2, 2], [3, 3], [4, 4]])
            for name, (_, counts) in cases.items():
                with self.subTest(case=name):
                    self.assertTrue(rows[name]["ok"], rows[name])
                    self.assertEqual(rows[name]["rows"], [[i + 1, count] for i, count in enumerate(counts)])


if __name__ == "__main__":
    unittest.main()
