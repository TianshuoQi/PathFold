import json
from pathlib import Path
import tempfile
import unittest

from summarize_sf1 import summarize


def save(path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data))


def measurement(q1, q2, status="passed"):
    return {
        "status": status,
        "queries": {
            "q1": {"count": 3, "median_ms": q1},
            "q2": {"count": 1, "median_ms": q2},
        },
    }


class SummarizeSF1Test(unittest.TestCase):
    def setUp(self):
        run = tempfile.TemporaryDirectory()
        self.addCleanup(run.cleanup)
        self.root = Path(run.name)
        save(self.root / "baseline/queries/validated.json", measurement(10, 20))
        self.deployments = {}
        self.configurations = {}
        self.cases = {}

    def add_deployment(self, name, budget, method, timings, texts):
        self.deployments[name] = dict(cases=[[budget, method]], texts=texts)
        self.configurations[name] = dict(
            selected=["index1"], build="build1", actual_storage_bytes=500000,
            selected_plan_queries=sum(mode == "selected_plan" for mode, _ in texts.values()),
        )
        self.cases[f"{budget}/{method}"] = name
        folder = self.root / "builds/build1"
        save(folder / f"queries-{name}-0/validated.json", measurement(*timings))

    def write_run(self):
        save(self.root / "deployment-texts.json", self.deployments)
        save(self.root / "shards/0.json", dict(configurations=self.configurations, budgets=self.cases))

    def test_reuses_first_identical_rewrite_within_each_method(self):
        texts = {"q1": ["selected_plan", "plan A"], "q2": ["original", "original q2"]}
        # Add the larger budget first to verify reuse follows budget order.
        self.add_deployment("large", 2000000, "greedy1k", (9, 8),
                            {**texts, "q2": ["selected_plan", "plan B"]})
        self.add_deployment("small", 1000000, "greedy1k", (4, 21), texts)
        self.add_deployment("opt", 1000000, "opt", (6, 22), texts)
        self.write_run()

        result = summarize(self.root)
        rows = result["rows"]
        self.assertEqual(result["base_ms"], 12.5)
        self.assertEqual(rows["1000000/greedy1k"]["reuse_ms"], 8.0)
        self.assertEqual(rows["1000000/greedy1k"]["fresh"], 1)
        self.assertEqual(rows["2000000/greedy1k"]["raw_ms"], 8.75)
        self.assertEqual(rows["2000000/greedy1k"]["reuse_ms"], 5.0)
        self.assertEqual(rows["2000000/greedy1k"]["speedup"], 2.5)
        self.assertEqual(rows["2000000/greedy1k"]["fresh"], 1)
        self.assertEqual(rows["1000000/opt"]["reuse_ms"], 9.5)

    def test_uses_successful_retry_recorded_by_the_measurement(self):
        texts = {"q1": ["selected_plan", "plan A"], "q2": ["original", "original q2"]}
        self.add_deployment("retry", 1000000, "frq", (1, 21), texts)
        folder = self.root / "builds/build1"
        save(folder / "queries-retry-0/validated.json", measurement(1, 21, status="failed"))
        save(folder / "queries-retry-1/validated.json", measurement(8, 21))
        self.write_run()
        self.assertEqual(summarize(self.root)["rows"]["1000000/frq"]["reuse_ms"], 11.0)

        self.configurations["retry"]["validation_attempt"] = 1
        save(folder / "queries-retry-2/validated.json", measurement(2, 21))
        self.write_run()
        self.assertEqual(summarize(self.root)["rows"]["1000000/frq"]["reuse_ms"], 11.0)

    def test_rejects_unmeasured_cases(self):
        texts = {"q1": ["selected_plan", "plan A"], "q2": ["original", "original q2"]}
        self.add_deployment("one", 1000000, "opt", (4, 21), texts)
        self.cases.clear()
        self.write_run()

        with self.assertRaisesRegex(ValueError, "Missing measured cases"):
            summarize(self.root)
