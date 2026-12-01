"""Locate the PathFold engine source that ships beside these scripts.

This package is a copy kept with Exp-5. Engine-side inputs (query templates,
the Hetionet enumeration archive, C++ sources whose contracts are audited)
stay in the engine tree: PATHFOLD_SOURCE names it, and by default it is the
PathFold/ directory at the repository root.
"""
import os
from pathlib import Path


def engine_root() -> Path:
    configured = os.environ.get("PATHFOLD_SOURCE")
    if configured:
        return Path(configured).resolve()
    return Path(__file__).resolve().parents[5] / "PathFold"


def engine_available() -> bool:
    return (engine_root() / "CMakeLists.txt").is_file()
