from __future__ import annotations

import importlib.util
import sys
import unittest
from pathlib import Path


RUN_WORKLOAD = Path(__file__).resolve().parents[1] / "run_workload.py"


def load_run_workload_module():
    spec = importlib.util.spec_from_file_location("neug_run_workload_contract_test", RUN_WORKLOAD)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


rw = load_run_workload_module()
FROZEN_TCR11 = ["256684", "1627020616747", "1669690342640", "500", "TIMESTAMP_DESCENDING"]


class FinBenchIndexContractTest(unittest.TestCase):
    def test_frozen_tcr11_row_is_accepted(self) -> None:
        params, _display = rw.parse_finbench_row(11, FROZEN_TCR11)
        self.assertEqual(1627020616747, params["start_time"])

    def test_other_window_or_truncation_is_rejected(self) -> None:
        for position, value in [(1, "1627020616746"), (2, "1669690342641"),
                                (3, "499"), (4, "TIMESTAMP_ASCENDING")]:
            row = list(FROZEN_TCR11)
            row[position] = value
            with self.subTest(value=value), self.assertRaises(ValueError):
                rw.parse_finbench_row(11, row)

    def test_other_threshold_is_rejected(self) -> None:
        with self.assertRaises(ValueError):
            rw.parse_finbench_row(
                6, ["1", "1.0", "0.0", "1627020616747", "1669690342640", "500", "TIMESTAMP_DESCENDING"])


if __name__ == "__main__":
    unittest.main()
