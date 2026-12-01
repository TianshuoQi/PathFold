"""Contract and real-engine checks for history -> Hetionet candidate sets."""

import importlib.util
import json
from pathlib import Path
import tempfile
import unittest


SCRIPT = Path(__file__).resolve().parents[1] / "enumerate_hetionet_history.py"
spec = importlib.util.spec_from_file_location("hetionet_enumeration", SCRIPT)
enum = importlib.util.module_from_spec(spec)
spec.loader.exec_module(enum)
Q = "MATCH (c:Compound)-[:BINDS_CbG]-(g:Gene) MATCH (g)-[:ASSOCIATES_DaG]-(d:Disease) RETURN count(*) AS count"


class HistoryFixture(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.root = Path(self.directory.name)

    def history(self, records):
        path = self.root / "history.json"
        path.write_text(json.dumps(records))
        return path


class HistoryContract(HistoryFixture):
    def test_parameters_share_enumeration_but_keep_history_frequency(self):
        cypher = Q.replace("RETURN", "WHERE c.name=$name RETURN")
        job = enum.prepare(self.history([
            {"execution_id": "a", "cypher": cypher, "parameters": {"name": "A"}, "count": 3},
            {"execution_id": "b", "cypher": cypher, "parameters": {"name": "B"}, "count": 7},
            {"execution_id": "w", "cypher": cypher, "phase": "warmup"},
        ]))
        self.assertEqual(1, len(job["queries"]))
        self.assertEqual(10, job["history_metadata"]["execution_count"])
        self.assertEqual(cypher, job["queries"][0]["cypher"])
        self.assertEqual({"name": "STRING"}, job["queries"][0]["parameter_types"])

    def test_unknown_query_and_duplicate_event_are_errors(self):
        with self.assertRaisesRegex(ValueError, "Unknown query"):
            enum.prepare(self.history([{"query": "nonexistent"}]))
        with self.assertRaisesRegex(ValueError, "Duplicate execution_id"):
            enum.prepare(self.history([{"execution_id": "a", "cypher": Q}] * 2))

    def test_declared_hash_is_checked(self):
        with self.assertRaisesRegex(ValueError, "hash mismatch"):
            enum.prepare(self.history([{"cypher": Q, "query_sha256": "wrong"}]))

    def test_csv_catalog_resolution_and_phase_filter(self):
        path = self.root / "history.csv"
        path.write_text("query|phase|parameters\n2-01-CbGaD|warmup|{}\n2-01-CbGaD|performance|{}\n")
        job = enum.prepare(path)
        self.assertEqual(1, job["history_metadata"]["execution_count"])
        self.assertEqual(1, len(job["history_metadata"]["skipped"]))
        self.assertFalse(job["history_metadata"]["catalog_resolutions"][0]["historical_version_verified"])

    def test_fixed_literals_remain_fixed(self):
        a = Q.replace("RETURN", "WHERE c.name='A' RETURN")
        b = Q.replace("RETURN", "WHERE c.name='B' RETURN")
        job = enum.prepare(self.history([a, b]))
        self.assertEqual(2, len(job["queries"]))
        self.assertEqual({a, b}, {q["cypher"] for q in job["queries"]})


class RealEngine(HistoryFixture):
    @classmethod
    def setUpClass(cls):
        try:
            cls.engine = enum.find_engine()
        except ValueError as error:
            raise unittest.SkipTest(str(error))

    def run_history(self, records):
        return enum.enumerate_history(self.history(records), self.engine)

    def test_aliases_share_candidates_and_usage_frequency_is_not_multiplied(self):
        alias = Q.replace("(c:", "(compound:").replace("(g:", "(gene:").replace("(g)", "(gene)")
        one = self.run_history([{"cypher": Q, "count": 2}])
        two = self.run_history([{"cypher": Q, "count": 2}, {"cypher": alias, "count": 5}])
        self.assertTrue(one["candidates"])
        self.assertEqual({c["id"] for c in one["candidates"]}, {c["id"] for c in two["candidates"]})
        self.assertTrue(all(c["history_execution_count"] == 7 for c in two["candidates"]))
        self.assertTrue(all(len(c["query_ids"]) == 2 for c in two["candidates"]))

    def test_bad_query_does_not_stop_valid_query(self):
        result = self.run_history([Q, "MATCH (x:MissingLabel) RETURN count(*)"])
        self.assertTrue(result["candidates"])
        self.assertIn("bind_error", {r["status"] for r in result["coverage"]})

    def test_all_candidates_have_complete_proper_subpath_witnesses(self):
        result = self.run_history([Q])
        ids = {c["id"] for c in result["candidates"]}
        used = {i for u in result["uses"] for i in u["candidate_ids"]}
        self.assertEqual(ids, used)
        self.assertTrue(all(enum.proper_subpaths(u) for u in result["uses"]))
        self.assertTrue(any(len(u["reads"]) == 2 for u in result["uses"]))
        for use in result["uses"]:
            self.assertEqual(len(use["candidate_ids"]), len(use["reads"]))
            for recovery in use["recoveries"]:
                self.assertTrue(all(i < len(use["reads"]) for i in recovery["reads"]))
        self.assertFalse(result["enumeration"]["truncated"])

    def test_runtime_parameters_never_enter_candidate_source(self):
        query = Q.replace("RETURN", "WHERE c.name=$name RETURN")
        result = self.run_history([{"cypher": query, "parameters": {"name": "test-name"}}])
        self.assertTrue(result["candidates"])
        self.assertTrue(all("$" not in c["source_query"] and "test-name" not in c["source_query"]
                            for c in result["candidates"]))

    def test_single_edge_does_not_materialize_entire_stage(self):
        result = self.run_history(["MATCH (c:Compound)-[:BINDS_CbG]-(g:Gene) RETURN count(*)"])
        self.assertEqual([], result["candidates"])
        self.assertEqual("no_candidate", result["coverage"][0]["status"])

    def test_reordering_history_preserves_candidate_ids(self):
        rows = [{"cypher": Q, "execution_id": "a"}, {"query": "3-03-CbGiGaD", "execution_id": "b"}]
        a = self.run_history(rows)
        b = self.run_history(list(reversed(rows)))
        self.assertEqual(a["candidates"], b["candidates"])


if __name__ == "__main__":
    unittest.main()
