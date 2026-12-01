import importlib.util
import json
import sys
import tempfile
import unittest
from pathlib import Path


SCRIPT = Path(__file__).with_name("run_benchmark.py")


def load_module():
    spec = importlib.util.spec_from_file_location("kuzu_run_benchmark_tested", SCRIPT)
    if spec is None or spec.loader is None:
        raise RuntimeError(f"cannot load {SCRIPT}")
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


benchmark = load_module()


class CheckpointResumeTest(unittest.TestCase):
    def write_events(self, path: Path, events: list[dict]) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(
            "".join(json.dumps(event) + "\n" for event in events),
            encoding="utf-8",
        )

    def test_reads_only_successful_results(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            checkpoint = Path(temporary) / "baseline-run-results-checkpoint.jsonl"
            self.write_events(
                checkpoint,
                [
                    {"event": "result", "result": {"query": "q1", "status": "OK"}},
                    {"event": "result", "result": {"query": "q2", "status": "FAIL"}},
                    {"event": "complete"},
                ],
            )

            results, complete = benchmark.read_checkpoint(checkpoint)

        self.assertEqual([{"query": "q1", "status": "OK"}], results)
        self.assertTrue(complete)

    def test_latest_incomplete_skips_newer_complete_checkpoint(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            directory = root / "baseline" / "bi-sf1"
            incomplete = directory / "baseline-1-results-checkpoint.jsonl"
            complete = directory / "baseline-2-results-checkpoint.jsonl"
            self.write_events(
                incomplete,
                [{"event": "result", "result": {"query": "q1", "status": "OK"}}],
            )
            self.write_events(complete, [{"event": "complete"}])

            selected = benchmark.latest_incomplete_checkpoint(root, "baseline", "bi-sf1")

        self.assertIsNotNone(selected)
        assert selected is not None
        self.assertEqual(incomplete, selected[0])
        self.assertEqual("baseline-1-results.csv", benchmark.output_for_checkpoint(incomplete).name)

    def test_ignores_only_a_truncated_final_line(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            checkpoint = Path(temporary) / "baseline-run-results-checkpoint.jsonl"
            checkpoint.write_text(
                json.dumps(
                    {
                        "event": "result",
                        "result": {"query": "q1", "status": "OK"},
                    }
                )
                + "\n"
                + '{"event": "result", "result":',
                encoding="utf-8",
            )

            results, complete = benchmark.read_checkpoint(checkpoint)

        self.assertEqual([{"query": "q1", "status": "OK"}], results)
        self.assertFalse(complete)

    def test_rejects_malformed_complete_line(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            checkpoint = Path(temporary) / "baseline-run-results-checkpoint.jsonl"
            checkpoint.write_text("not-json\n", encoding="utf-8")

            with self.assertRaisesRegex(ValueError, "invalid checkpoint JSON"):
                benchmark.read_checkpoint(checkpoint)



if __name__ == "__main__":
    unittest.main()
