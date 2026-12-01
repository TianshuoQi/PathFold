"""Regression checks for sample selection and the independent BI test inputs."""
import collections
import contextlib
import io
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import prepare_bi_index_samples as selection
import prepare_bi_synthetic as synthetic
import summarize_bi_index_validation as summary


class BiValidationInputsTest(unittest.TestCase):
    def test_all_social_transaction_classes_have_multiple_samples(self):
        _, transactions = synthetic.fixture()
        counts = collections.Counter(t["kind"] for t in transactions)
        self.assertEqual(len(counts), 16)
        self.assertEqual(set(counts.values()), {3})
        self.assertTrue(all(t["validation_sample"] for t in transactions))
        self.assertEqual(len({t["id"] for t in transactions}), 48)

    def test_fixture_has_real_timestamp_and_parallel_edge_corner_cases(self):
        commands, transactions = synthetic.fixture()
        self.assertTrue(any("creationDate TIMESTAMP" in command for command in commands))
        inserts = [t for t in transactions if t["kind"] == "add_like_post"]
        deletes = [t for t in transactions if t["kind"] == "remove_like_post"]
        self.assertEqual(len(inserts[-1]["operations"]), 2)
        self.assertEqual(inserts[-1]["operations"][0], inserts[-1]["operations"][1])
        self.assertEqual(len(deletes[-1]["operations"]), 1)
        dates = {t["operations"][0]["properties"]["creationDate"] for t in transactions
                 if t["kind"] == "create_comment"}
        self.assertEqual(dates, {synthetic.TIME, "2012-11-30 00:00:00.000", "2012-12-01 00:00:00.000"})

    def test_index_contract_and_oracles_are_explicit(self):
        config = selection.definitions("2012-11-30")
        targets = {t["target"]: t for t in config["targets"]}
        self.assertEqual(len(targets), 21)
        self.assertEqual(sum(target["required"] for target in targets.values()), 18)
        for target in ("PERSON(bi13MessageCount)", "KNOWS(weight)", "KNOWS(weight_bi19)"):
            self.assertTrue(targets[target]["required"])
        for target in ("BI4_MESSAGE_COUNT()", "KNOWS(bi20_weight)", "FORUM(bi4MaxCountryMemberCount)"):
            self.assertFalse(targets[target]["required"])
            self.assertTrue(targets[target]["exclusion_reason"])
        self.assertNotIn("ROOT_POST", targets["KNOWS(weight)"]["oracle"])
        self.assertIn("REPLYOF*0..", targets["KNOWS(weight)"]["oracle"])
        fill_targets = [statement["target"] for statement in config["build"] if statement["target"]]
        self.assertEqual(len(fill_targets), len(set(fill_targets)))

    def test_selected_deletion_keeps_insert_and_creation_dependencies(self):
        make = lambda seq, kind, ops: dict(id=str(seq), sequence=seq, kind=kind, operations=ops)
        transactions = [
            make(10, "create_person", [synthetic.vertex("PERSON", 1)]),
            make(11, "create_person", [synthetic.vertex("PERSON", 2)]),
            make(12, "add_friendship", [synthetic.edge("PERSON", 1, "KNOWS", "PERSON", 3)]),
            make(13, "add_friendship", [synthetic.edge("PERSON", 2, "KNOWS", "PERSON", 3)]),
            make(14, "remove_friendship", [synthetic.delete(synthetic.edge("PERSON", 2, "KNOWS", "PERSON", 3))]),
        ]
        with tempfile.TemporaryDirectory() as temporary:
            folder = Path(temporary)
            source = folder / "workload.jsonl"
            source.write_text("".join(json.dumps(t) + "\n" for t in transactions))
            result = selection.select_samples(source, folder, 1)
            selected = [json.loads(line) for line in (folder / "samples.jsonl").read_text().splitlines()]
        self.assertEqual(result["samples"], 3)
        self.assertEqual(result["prerequisites"], 2)
        self.assertEqual([t["sequence"] for t in selected], [10, 11, 12, 13, 14])
        self.assertEqual(selected[-1]["prerequisite_sequences"], [11, 13])
        self.assertFalse(selected[1]["validation_sample"])
        self.assertFalse(selected[3]["validation_sample"])

    def test_acceptance_requires_complete_source_checks_and_explains_exclusions(self):
        _, transactions = synthetic.fixture(1)
        config = selection.definitions("2012-11-30")
        config.update(source="test", samples_per_kind=1, samples=16, prerequisites=0,
                      selected_by_kind={t["kind"]: 1 for t in transactions},
                      abort_every=0, fail_fast=True)
        events = []
        for target in config["targets"]:
            events.append(dict(event="registration", target=target["target"],
                               status="active" if target["required"] else "unregistered",
                               acceptance="required" if target["required"] else "excluded", maintainers=int(target["required"])))
            for phase in ("baseline", "final"):
                events.append(dict(event="verify", target=target["target"], phase=phase,
                                   status="passed" if target["required"] else "failed", mismatches=0 if target["required"] else 1))
        for txn in transactions:
            events.append(dict(event="transaction", id=txn["id"], kind=txn["kind"], role="sample", status="committed"))
            events.append(dict(event="source_verify", id=txn["id"], kind=txn["kind"], status="passed"))
            events.append(dict(event="transaction_effect", id=txn["id"], kind=txn["kind"], changed_state_rows=1))
            events.append(dict(event="verify", target="PERSON(countryName)", phase=txn["id"], status="passed", mismatches=0))
        events.append(dict(event="finished", status="passed"))
        with tempfile.TemporaryDirectory() as temporary:
            folder = Path(temporary)
            (folder / "validation_input.json").write_text(json.dumps(config))
            (folder / "samples.jsonl").write_text("".join(json.dumps(t) + "\n" for t in transactions))
            for complete in (True, False):
                current = events if complete else [e for e in events if not
                    (e["event"] == "source_verify" and e["id"] == transactions[-1]["id"])]
                (folder / "events.jsonl").write_text("".join(json.dumps(e) + "\n" for e in current))
                with patch("sys.argv", ["summary", str(folder)]), contextlib.redirect_stdout(io.StringIO()):
                    summary.main()
                result = json.loads((folder / "summary.json").read_text())
                self.assertEqual(result["acceptance_passed"], complete)
                self.assertEqual(result["source_model_complete"], complete)
                self.assertTrue(result["required_targets_passed"])
                self.assertEqual(sum(not r["required"] for r in result["index_results"]), 3)


if __name__ == "__main__":
    unittest.main()
