#!/usr/bin/env python3
"""Compatibility entry point; maintained implementation lives in selection/."""
from pathlib import Path
import sys
if not __package__:
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from selection.exact import *
from selection.exact import _solve_exact as solve_exact

if __name__ == "__main__":
    main()
