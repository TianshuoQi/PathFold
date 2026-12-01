"""Synthetic arrival provenance, reproducibility, and changing load tests."""

import importlib.util
import json
from pathlib import Path
import tempfile
import unittest


ROOT = Path(__file__).resolve().parents[2]
SPEC = importlib.util.spec_from_file_location("generator", ROOT / "myscripts/generate_index_workload_history.py")
generator = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(generator)


class GeneratorTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)

    def test_reproducible_events_cover_types_parameters_and_burst_rates(self):
        first, second = self.root / "first.jsonl", self.root / "second.jsonl"
        a = generator.generate(first, events=10000, rate=10000, seed=17)
        b = generator.generate(second, events=10000, rate=10000, seed=17)
        self.assertEqual(first.read_bytes(), second.read_bytes())
        self.assertEqual(a["history_sha256"], b["history_sha256"])
        rows = [json.loads(line) for line in first.read_text().splitlines()]
        self.assertEqual(len(rows), 10000)
        self.assertEqual(len({r["execution_id"] for r in rows}), 10000)
        self.assertEqual(len({r["template_id"] for r in rows}), 20)
        self.assertTrue(all(r["count"] == 1 and r["synthetic"] for r in rows))
        self.assertEqual({r["offered_qps"] for r in rows}, {5000, 10000, 40000})
        self.assertEqual([r["arrival_time"] for r in rows], sorted(r["arrival_time"] for r in rows))
        self.assertEqual(a["phase_counts"], {"mixed": 2500, "count_hotspot": 2500,
                                          "pair_burst": 3000, "aggregate_shift": 2000})
        self.assertTrue(a["parameter_pool_coverage_complete"])
        self.assertEqual(set(a["observed_parameter_counts"].values()), {128})
        for name, parameters in generator.parameter_pool(generator.DEFAULT_POOL).items():
            observed = {json.dumps(r["parameters"], sort_keys=True) for r in rows if r["template_id"] == name}
            self.assertEqual(observed, {json.dumps(p, sort_keys=True) for p in parameters})

    def test_hotspot_population_changes_between_phases(self):
        out = self.root / "history.jsonl"
        result = generator.generate(out, events=10000, seed=42)
        phases = result["phase_details"]
        mixed = phases["mixed"]["template_counts"]
        hot = phases["count_hotspot"]["template_counts"]
        self.assertGreater(hot["bi4"] + hot["bi5"], 3 * (mixed["bi4"] + mixed["bi5"]))
        pair = phases["pair_burst"]["template_counts"]
        self.assertGreater(sum(pair[t] for t in ["bi11", "bi14a", "bi17"]), 1500)

    def test_invalid_rates_and_profiles_are_rejected(self):
        out = self.root / "history.jsonl"
        for rate in [0, -1, float("inf"), float("nan")]:
            with self.subTest(rate=rate), self.assertRaisesRegex(ValueError, "positive and finite"):
                generator.generate(out, rate=rate)
        with self.assertRaisesRegex(ValueError, "positive integer"):
            generator.generate(out, events=0)
        profile = self.root / "profile.json"
        profile.write_text(json.dumps({"phases": [{"name": "bad", "event_fraction": 1, "hot_templates": ["unknown"]}]}))
        with self.assertRaisesRegex(ValueError, "Unknown hot template"):
            generator.generate(out, profile_path=profile)

    def test_short_history_reports_incomplete_coverage_and_interleaves_templates(self):
        out = self.root / "short.jsonl"
        result = generator.generate(out, events=40)
        self.assertEqual(len(result["template_counts"]), 20)
        self.assertEqual(set(result["observed_parameter_counts"].values()), {2})
        self.assertFalse(result["parameter_pool_coverage_complete"])


if __name__ == "__main__":
    unittest.main()
