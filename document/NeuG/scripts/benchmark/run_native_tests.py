#!/usr/bin/env python3
"""Run pytest with the local NeuG runtime selected by NEUG_ROOT/NEUG_BUILD_DIR."""

import sys
from pathlib import Path

import run_workload  # Sets library paths and re-execs before loading NeuG.
import pytest


if __name__ == "__main__":
    arguments = sys.argv[1:] or [str(Path(__file__).with_name("tests"))]
    raise SystemExit(pytest.main(arguments))
