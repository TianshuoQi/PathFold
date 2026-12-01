from __future__ import annotations

import importlib.util
import sys
import unittest
from pathlib import Path


REPO_ROOT = Path(__file__).resolve().parents[4]
NEO4J_ROOT = REPO_ROOT / "Neo4j"
RUN_WORKLOAD = NEO4J_ROOT / "scripts" / "benchmark" / "run_workload.py"
QUERY_ROOT = NEO4J_ROOT / "queries"


def load_run_workload_module():
    spec = importlib.util.spec_from_file_location(
        "neo4j_run_workload_tcr_test", RUN_WORKLOAD
    )
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


rw = load_run_workload_module()


def query_text(*parts: str) -> str:
    return (QUERY_ROOT.joinpath(*parts)).read_text(encoding="utf-8")


class FinBenchTcr10Tcr11Test(unittest.TestCase):
    def test_tcr10_baseline_builds_two_distinct_sets_without_gds(self) -> None:
        text = query_text("baseline", "finbench", "tcr-10.cypher")

        self.assertEqual(2, text.count("CALL (person"))
        self.assertEqual(2, text.count("collect(DISTINCT company"))
        self.assertIn("WHEN unionSize = 0 THEN 0.0", text)
        self.assertNotIn("gds.similarity.jaccard", text)

    def test_tcr10_variants_require_indexed_person_anchors(self) -> None:
        text = query_text("baseline", "finbench", "tcr-10.cypher")
        self.assertIn("USING INDEX person1:Person(id)", text)
        self.assertIn("USING INDEX person2:Person(id)", text)

    def test_tcr10_optimized_is_the_cico_rewrite(self) -> None:
        # The optimized query is CICO's output: it anchors both persons by id
        # without planner hints and reads the per-person and pair indexes.
        text = query_text("optimized", "finbench", "tcr-10.cypher")
        self.assertIn("person1.id = $id1", text)
        self.assertIn("person2.id = $id2", text)
        self.assertIn("tcr10InvestCompanyCount", text)
        self.assertIn(":FINBENCH_TCR10_INTERSECTION]", text)

    def test_tcr11_parameters_keep_truncation_controls(self) -> None:
        _cypher, display = rw.parse_finbench_row(
            11,
            [
                "256684",
                "1627020616747",
                "1669690342640",
                "500",
                "TIMESTAMP_DESCENDING",
            ],
        )

        self.assertEqual(500, display["truncation_limit"])
        self.assertEqual("TIMESTAMP_DESCENDING", display["truncation_order"])

    def test_tcr11_rejects_parameters_the_index_does_not_materialize(self) -> None:
        frozen = ["256684", "1627020616747", "1669690342640", "500", "TIMESTAMP_DESCENDING"]
        for position, value in [(1, "1627020616746"), (2, "1669690342641"),
                                (3, "499"), (4, "TIMESTAMP_ASCENDING")]:
            row = list(frozen)
            row[position] = value
            with self.subTest(value=value), self.assertRaises(ValueError):
                rw.parse_finbench_row(11, row)

    def test_fixed_window_indexes_reject_other_thresholds(self) -> None:
        with self.assertRaises(ValueError):
            rw.parse_finbench_row(
                7, ["1", "5.0", "1627020616747", "1669690342640", "500", "TIMESTAMP_DESCENDING"])

    def test_tcr11_baseline_implements_guarantee_chain_without_truncation(self) -> None:
        # Like the index and the NeuG and Kuzu baselines, the baseline does not
        # truncate; the runner admits only truncation_limit=500, which no
        # guarantee fan-out reaches.
        text = query_text("baseline", "finbench", "tcr-11.cypher")
        self.assertIn(":guarantee*1..5", text)
        self.assertNotIn("$truncation", text)
        self.assertIn("USING INDEX source:Person(id)", text)
        self.assertIn("AS sumLoanAmount", text)
        self.assertIn("AS numLoans", text)
        self.assertNotIn("tcr11InvestAmount", text)

    def test_tcr11_materializes_complete_formal_result_on_source(self) -> None:
        text = query_text("index", "finbench", "tcr11", "index.cypher")

        self.assertIn(":guarantee*1..5", text)
        self.assertIn("WITH DISTINCT source, person", text)
        self.assertIn("WITH DISTINCT source, loan", text)
        self.assertIn("(person)-[:apply]->(loan:Loan)", text)
        self.assertIn("source.tcr11LoanAmount", text)
        self.assertIn("source.tcr11LoanCount", text)
        self.assertGreaterEqual(text.count("IN TRANSACTIONS"), 2)
        self.assertNotIn("tcr11InvestAmount", text)

    def test_tcr11_optimized_is_an_indexed_property_lookup(self) -> None:
        text = query_text("optimized", "finbench", "tcr-11.cypher")

        self.assertIn("USING INDEX source:Person(id)", text)
        self.assertIn("source.tcr11LoanAmount", text)
        self.assertIn("source.tcr11LoanCount", text)
        self.assertNotIn(":guarantee", text)


if __name__ == "__main__":
    unittest.main()
