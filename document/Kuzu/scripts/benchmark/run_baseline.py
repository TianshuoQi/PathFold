#!/usr/bin/env python3
"""Run Kuzu baseline benchmark queries."""

from __future__ import annotations

import os
import runpy
from pathlib import Path


SCRIPT = Path(__file__).resolve().parent / "run_benchmark.py"
os.environ["KUZU_QUERY_SET"] = "baseline"
os.environ["KUZU_BENCHMARK_PROG"] = Path(__file__).name
runpy.run_path(str(SCRIPT), run_name="__main__")
