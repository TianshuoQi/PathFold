"""Parameter diversity, holdout separation and reproducible sampling contracts."""
import json
from pathlib import Path
import tempfile
import unittest

from myscripts import generate_bi_parameter_pool as pool


class ParameterPoolTests(unittest.TestCase):
    def test_checked_in_pool_has_128_train_and_32_disjoint_holdout_per_template(self):
        manifest = json.loads(pool.DEFAULT_MANIFEST.read_text())
        root = (pool.DEFAULT_MANIFEST.parent / manifest.get("root", ".")).resolve()
        variants = {}
        for split, count in (("train", 128), ("holdout", 32)):
            path = pool.BASE / "parameters-sf1" / f"parameters-{split}.jsonl"
            grouped = {name: [] for name in manifest["templates"]}
            for line in path.read_text().splitlines():
                row = json.loads(line)
                self.assertEqual(row["parameter_split"], split)
                grouped[row["template_id"]].append(row["parameters"])
            variants[split] = grouped
            for name, params in grouped.items():
                self.assertEqual(len(params), count, name)
                self.assertEqual(len({pool.signature(p) for p in params}), count, name)
                spec = manifest["templates"][name]
                source = (root / spec["file"]).read_text()
                queries = [pool.instantiate_query(source, spec, p, name, specialize=True)[0] for p in params]
                self.assertEqual(len(set(queries)), count, name)
                self.assertFalse(any(kind == "parameter" for q in queries for kind, token in pool.cypher_tokens(q)))
                for p in params:
                    if "startDate" in p and "endDate" in p:
                        self.assertLess(p["startDate"], p["endDate"])
                    if name == "bi10":
                        self.assertTrue(1 <= p["minPathDistance"] <= p["maxPathDistance"] <= 4)
                    if name == "bi12":
                        self.assertGreater(p["lengthThreshold"], 0)
                        self.assertEqual(p["languages"], sorted(set(p["languages"])))
                    if name == "bi16":
                        self.assertLess(p["dateA"], p["dateAEnd"])
                        self.assertLessEqual(p["dateAEnd"], p["dateB"])
                        self.assertLess(p["dateB"], p["dateBEnd"])
        for name in manifest["templates"]:
            self.assertFalse({pool.signature(p) for p in variants["train"][name]} &
                             {pool.signature(p) for p in variants["holdout"][name]}, name)

    def synthetic_snapshot(self):
        # Small deterministic domains independent of a running database.
        names = [[f"name{i}", 500 - i] for i in range(300)]
        domains = {key: names for key in ("tags", "interest_tags", "tag_classes", "companies")}
        domains.update({"people": [[i, 1000 + i, f"country{i % 20}"] for i in range(300)],
                        "languages": [["en", 20], ["de", 10]], "lengths": [[i + 1, 10] for i in range(300)],
                        "country_classes": [[f"country{i % 20}", f"name{i}", 300 - i] for i in range(300)],
                        "country_pairs": [[f"country{i}", f"country{j}", 1] for i in range(20) for j in range(20) if i != j]})
        for key in ("message_dates", "post_dates", "forum_dates", "person_dates", "knows_dates"):
            domains[key] = [[1262304000000, 1356998400000]]
        return {"domains": domains, "database": "synthetic-unit-fixture"}

    def test_same_snapshot_seed_reproduces_files_and_changed_seed_changes_samples(self):
        snapshot = self.synthetic_snapshot()
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            a = pool.generate(snapshot, base / "a", train_count=8, holdout_count=4, seed=17)
            b = pool.generate(snapshot, base / "b", train_count=8, holdout_count=4, seed=17)
            c = pool.generate(snapshot, base / "c", train_count=8, holdout_count=4, seed=18)
            self.assertEqual(a["files"], b["files"])
            self.assertNotEqual(a["files"], c["files"])
            for split in ("train", "holdout"):
                self.assertEqual((base / "a" / f"parameters-{split}.jsonl").read_bytes(),
                                 (base / "b" / f"parameters-{split}.jsonl").read_bytes())

    def test_insufficient_domain_does_not_fake_diversity_by_repetition(self):
        snapshot = self.synthetic_snapshot()
        snapshot["domains"]["tags"] = [["a", 1], ["b", 1]]
        with self.assertRaisesRegex(ValueError, "distinct active tags"):
            pool.combinations(snapshot["domains"], 12, 17)

    def test_empty_and_singleton_domains_fail_without_unbounded_resampling(self):
        snapshot = self.synthetic_snapshot()
        snapshot["domains"]["people"] = [[1, 1, "country0"]]
        with self.assertRaisesRegex(ValueError, "two distinct"):
            pool.combinations(snapshot["domains"], 12, 17)
        with self.assertRaisesRegex(ValueError, "empty domain"):
            pool.spread([], 12, None)


if __name__ == "__main__":
    unittest.main()
