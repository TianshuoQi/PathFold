from __future__ import annotations

import importlib.util
import sys
import unittest
from pathlib import Path


REPO_ROOT = Path(__file__).resolve().parents[4]
SCRIPT = REPO_ROOT / "Neo4j" / "scripts" / "benchmark" / "run_baseline.py"


def load_runner_module():
    spec = importlib.util.spec_from_file_location("neo4j_baseline_runner_test", SCRIPT)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


runner = load_runner_module()


class BaselineSummaryTest(unittest.TestCase):
    def test_partial_success_does_not_produce_timing_aggregates(self) -> None:
        details = [
            {
                "phase": "performance",
                "query": "bi20",
                "query_file": "bi-20.cypher",
                "param_query": "bi-20a",
                "iteration": 1,
                "source_file": "bi-20a.csv",
                "source_line": 1,
                "sample_index": 1,
                "status": "OK",
                "time_seconds": 0.05,
            },
            {
                "phase": "performance",
                "query": "bi20",
                "query_file": "bi-20.cypher",
                "param_query": "bi-20a",
                "iteration": 1,
                "source_file": "bi-20a.csv",
                "source_line": 2,
                "sample_index": 2,
                "status": "TIMEOUT",
                "time_seconds": 1800.0,
            },
        ]

        summary = runner.summarize(details, "run", "bi-sf1")

        self.assertEqual(1, summary[0]["ok_count"])
        self.assertEqual(1, summary[0]["fail_count"])
        for field in (
            "min_time_seconds", "max_time_seconds", "avg_time_seconds",
            "median_time_seconds", "p95_time_seconds", "stdev_time_seconds",
            "total_time_seconds",
        ):
            self.assertEqual("", summary[0][field])

    def test_shared_summary_omits_failed_partial_iteration(self) -> None:
        results = [
            {
                "phase": "performance",
                "query": "bi-20.cypher",
                "sample_round": 1,
                "iteration": 1,
                "status": "OK",
                "seconds": 0.05,
            },
            {
                "phase": "performance",
                "query": "bi-20.cypher",
                "sample_round": 1,
                "iteration": 1,
                "status": "TIMEOUT",
                "seconds": 1800.0,
            },
            {
                "phase": "performance",
                "query": "bi-20.cypher",
                "sample_round": 1,
                "iteration": 2,
                "status": "OK",
                "seconds": 0.04,
            },
        ]

        self.assertEqual([], runner.rw.build_summary_rows(results))


if __name__ == "__main__":
    unittest.main()
