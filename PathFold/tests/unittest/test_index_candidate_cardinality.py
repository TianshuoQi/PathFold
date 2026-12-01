"""Exact group probes preserve row presence; unsupported cases stay unknown."""
import copy
import json
from pathlib import Path
import subprocess
import tempfile
import unittest

from myscripts import index_candidate_cardinality as m


ROOT = Path(__file__).resolve().parents[2]
RUNNER = ROOT / "build/tests/unittest/index_rewrite_fixture_runner"


def candidate(source=None, keys=1, cid="example"):
    return {"id": cid, "kind": 5, "keys": [f"key_{i}" for i in range(keys)],
            "columns": [{"type": "INT64"}],
            "source_query": source or (
                "MATCH (p:Person) WHERE p.id <= 2 "
                "OPTIONAL MATCH (p)-[r:KNOWS]->(q:Person) "
                "WITH p AS k,count(r) AS n,p.id AS redundant "
                "RETURN k AS key_0,n AS value_0"),
            "validation": {"source_binding": "passed",
                           "semantic_proof": "rule_checked_under_declared_contracts"}}


class CardinalityProofTest(unittest.TestCase):
    def test_optional_suffix_and_redundant_key_properties_preserve_groups(self):
        c = candidate()
        before = copy.deepcopy(c)
        p = m.prepare_candidate(c)
        self.assertEqual(c, before)
        self.assertEqual(p["status"], "ready")
        self.assertIsNone(p["cardinality"])
        self.assertEqual(p["proof"]["omitted_optional_clauses"], 1)
        self.assertEqual(p["proof"]["storage_key_origins"], {"key_0": "p"})
        self.assertIn("WHERE p.id <= 2", p["probe_query"])
        self.assertNotIn("OPTIONAL", p["probe_query"])
        self.assertIn("WITH DISTINCT `p`", p["probe_query"])
        self.assertFalse(p["supports_time_prediction"])
        self.assertFalse(p["supports_allocated_bytes_prediction"])

    def test_bi4_and_bi6_shapes_resolve_two_keys_without_runtime_parameters(self):
        for source in [
            "MATCH (country:PLACE)<-[:ISPARTOF]-(:PLACE)<-[:LOCATED]-(p:PERSON)<-[:MEMBER]-(forum:FORUM) "
            "WITH country AS c,forum AS f,count(p) AS n RETURN c AS key_0,f AS key_1,n AS value_0",
            "MATCH (tag:TAG)<-[:HASTAG]-(m:MESSAGE)-[:CREATOR]->(p:PERSON) "
            "OPTIONAL MATCH (m)<-[:LIKES]-(p2:PERSON) "
            "OPTIONAL MATCH (p2)<-[:CREATOR]-(:MESSAGE)<-[like:LIKES]-(:PERSON) "
            "WITH p.id AS unused,count(DISTINCT like) AS n,tag AS t,p AS a "
            "RETURN t AS key_0,a AS key_1,n AS value_0",
        ]:
            p = m.prepare_candidate(candidate(source, keys=2))
            self.assertEqual(p["status"], "ready", p)
            self.assertEqual(len(p["proof"]["storage_key_origins"]), 2)
            self.assertNotIn("OPTIONAL MATCH", p["probe_query"])

    def test_static_literals_comments_and_quoted_aliases_are_not_clauses_or_parameters(self):
        source = ("MATCH (`odd key`:Person {name:'China'}) "
                  "WHERE `odd key`.name <> '$runtime OPTIONAL MATCH RETURN WHERE' /* RETURN */ "
                  "OPTIONAL MATCH (`odd key`)-[r:KNOWS]->(q:Person) "
                  "WITH `odd key` AS k,count(r) AS n RETURN k AS key_0,n AS value_0; // $x")
        p = m.prepare_candidate(candidate(source))
        self.assertEqual(p["status"], "ready", p)
        self.assertIn("'China'", p["probe_query"])
        self.assertIn("WITH DISTINCT `odd key`", p["probe_query"])

    def test_unproved_group_presence_or_grain_is_rejected(self):
        sources = [
            "OPTIONAL MATCH (p:Person) WITH p AS k,count(*) AS n RETURN k AS key_0,n AS value_0",
            "MATCH (p:Person) OPTIONAL MATCH (p)-[:KNOWS]->(q:Person) "
            "WITH q AS k,count(p) AS n RETURN k AS key_0,n AS value_0",
            "MATCH (p:Person) OPTIONAL MATCH (p)-[:KNOWS]->(q:Person) MATCH (q)-[:KNOWS]->(x:Person) "
            "WITH p AS k,count(x) AS n RETURN k AS key_0,n AS value_0",
            "MATCH (p:Person) OPTIONAL MATCH (p)-[:KNOWS]->(q:Person) "
            "WITH p AS k,q.id AS extra,count(*) AS n RETURN k AS key_0,n AS value_0",
            "MATCH (p:Person) WITH p AS k,count(*) AS n WHERE n>1 RETURN k AS key_0,n AS value_0",
            "MATCH (p:Person) WITH p AS k,count(*) AS n ORDER BY n LIMIT 1 RETURN k AS key_0,n AS value_0",
            "MATCH (p:Person) WITH p AS k,count(*) AS n RETURN k AS key_0,n AS value_0 LIMIT 1",
            "MATCH (p:Person) WITH p,count(*) AS n WITH p AS k,n RETURN k AS key_0,n AS value_0",
            "MATCH (p:Person) WITH DISTINCT p AS k,count(*) AS n RETURN k AS key_0,n AS value_0",
            "MATCH (p:Person) WITH p AS k,sum(p.id) AS n RETURN k AS key_0,n AS value_0",
            "MATCH (p:Person {id:$id}) WITH p AS k,count(*) AS n RETURN k AS key_0,n AS value_0",
            "MATCH (p:Person)-[:KNOWS*1..3]->(q:Person) WITH p AS k,count(q) AS n RETURN k AS key_0,n AS value_0",
            "MATCH (p:Person) WHERE random()>0.1 WITH p AS k,count(*) AS n RETURN k AS key_0,n AS value_0",
            "MATCH (p:Person) WHERE current_timestamp()>p.created WITH p AS k,count(*) AS n RETURN k AS key_0,n AS value_0",
            "MATCH (p:Person) SET p.id=1 WITH p AS k,count(*) AS n RETURN k AS key_0,n AS value_0",
            "MATCH (p:Person) WITH p AS k,count(*) AS n RETURN k AS key_0,n AS value_0; RETURN 1",
        ]
        for source in sources:
            with self.subTest(source=source):
                p = m.prepare_candidate(candidate(source))
                self.assertEqual(p["status"], "unsupported", p)
                self.assertIsNone(p["cardinality"])
                self.assertNotIn("probe_query", p)

    def test_unbound_sources_and_wrong_interface_are_rejected(self):
        for change in ({"kind": 0}, {"keys": []}, {"validation": {}},
                       {"keys": ["key_0", "key_1"]}, {"columns": []}):
            c = candidate()
            c.update(change)
            self.assertEqual(m.prepare_candidate(c)["status"], "unsupported")

    def test_identical_physical_sources_share_one_probe_but_not_byte_estimates(self):
        a, b = candidate(cid="a"), candidate(cid="b")
        b["storage"] = {"kind": "vertex", "unique_key": True}
        p = m.prepare_job([a, b], "/immutable/snapshot")
        self.assertEqual(len(p["job"]["queries"]), 1)
        self.assertEqual(len(p["plans"]), 2)
        self.assertEqual(p["job"]["commands"], [])
        with self.assertRaisesRegex(ValueError, "unique"):
            m.prepare_job([a, a], "db")

    def test_exact_results_require_matching_provenance_and_keep_failure_unknown(self):
        prepared = m.prepare_job([candidate()], "/snapshot")
        pid = prepared["job"]["queries"][0]["id"]
        result = {"complete": True, "queries": [{"id": pid, "ok": True,
                  "columns": ["groups"], "types": [3], "rows": [[0]]}]}
        options = {"database_snapshot": "snapshot-sha256", "engine_fingerprint": "engine-sha256"}
        measured = m.attach_results(prepared, result, **options)["plans"][0]
        self.assertEqual(measured["cardinality"], 0)
        self.assertTrue(measured["measurement"]["exact"])
        self.assertIsNone(prepared["plans"][0]["cardinality"])
        for bad in ([], [[True]], [[-1]], [["2"]], [[1], [2]]):
            changed = copy.deepcopy(result)
            changed["queries"][0]["rows"] = bad
            p = m.attach_results(prepared, changed, **options)["plans"][0]
            self.assertIsNone(p["cardinality"])
            self.assertEqual(p["measurement_status"], "failed_or_incomplete")
        incomplete = {**result, "complete": False}
        self.assertIsNone(m.attach_results(prepared, incomplete, **options)["plans"][0]["cardinality"])
        for status in (1, "timeout"):
            failed = {**result, "process_status": status}
            self.assertIsNone(m.attach_results(prepared, failed, **options)["plans"][0]["cardinality"])
        with self.assertRaisesRegex(ValueError, "fingerprint"):
            m.attach_results(prepared, result, database_snapshot="x", engine_fingerprint="")
        modified = copy.deepcopy(prepared)
        modified["job"]["queries"][0]["cypher"] += " LIMIT 0"
        with self.assertRaisesRegex(ValueError, "provenance"):
            m.attach_results(modified, result, **options)
        unknown = copy.deepcopy(result)
        unknown["queries"][0]["id"] = "unrelated"
        with self.assertRaisesRegex(ValueError, "unknown"):
            m.attach_results(prepared, unknown, **options)


@unittest.skipUnless(RUNNER.is_file(), "Build the existing isolated fixture runner")
class CardinalityExecutionTest(unittest.TestCase):
    def test_actual_group_count_matches_probe_with_duplicates_null_extension_and_empty_input(self):
        sources = [
            candidate()["source_query"],
            "MATCH (p:Person)-[:KNOWS]->(q:Person) WITH p AS k,count(q) AS n RETURN k AS key_0,n AS value_0",
            candidate()["source_query"].replace("p.id <= 2", "p.id < 0"),
            "MATCH (p:Person),(q:Person) OPTIONAL MATCH (p)-[r:KNOWS]->(q) "
            "WITH p AS a,q AS b,count(r) AS n RETURN a AS key_0,b AS key_1,n AS value_0",
        ]
        commands = ["CREATE NODE TABLE Person(id INT64,PRIMARY KEY(id))",
                    "CREATE REL TABLE KNOWS(FROM Person TO Person)",
                    "CREATE (:Person {id:1}),(:Person {id:2}),(:Person {id:3})",
                    "MATCH (p:Person),(q:Person) WHERE p.id=1 AND q.id>1 CREATE (p)-[:KNOWS]->(q)"]
        queries = []
        for i, source in enumerate(sources):
            plan = m.prepare_candidate(candidate(source, keys=2 if i == 3 else 1))
            self.assertEqual(plan["status"], "ready", plan)
            queries.extend([{"id": f"source-{i}", "cypher": source},
                            {"id": f"probe-{i}", "cypher": plan["probe_query"]}])
        with tempfile.TemporaryDirectory() as tmp:
            folder = Path(tmp)
            ip, op = folder / "input.json", folder / "output.json"
            ip.write_text(json.dumps({"commands": commands, "queries": queries}))
            run = subprocess.run([str(RUNNER), str(ip), str(op)], capture_output=True, text=True, timeout=30)
            self.assertEqual(run.returncode, 0, run.stdout + run.stderr)
            actual = {q["id"]: q for q in json.loads(op.read_text())["queries"]}
        for i, expected in enumerate([2, 1, 0, 9]):
            self.assertTrue(actual[f"source-{i}"]["ok"], actual[f"source-{i}"])
            self.assertTrue(actual[f"probe-{i}"]["ok"], actual[f"probe-{i}"])
            self.assertEqual(len(actual[f"source-{i}"]["rows"]), expected)
            self.assertEqual(actual[f"probe-{i}"]["rows"], [[expected]])


if __name__ == "__main__":
    unittest.main()
