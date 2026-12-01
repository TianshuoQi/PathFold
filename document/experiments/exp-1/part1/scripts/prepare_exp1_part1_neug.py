#!/usr/bin/env python3
"""Record a supplied NeuG Release build for the complete Exp1 Part1 run."""
from __future__ import annotations

import argparse
import hashlib
import json
from pathlib import Path
import sys
try:
    import tomllib
except ModuleNotFoundError:
    import tomli as tomllib


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", type=Path, required=True)
    args = parser.parse_args()
    paths = tomllib.loads(args.config.read_text())["paths"]
    build = Path(paths["neug_build_dir"]).expanduser().resolve()
    receipt = Path(paths["database_root"]).expanduser().resolve() / "neug-build.json"
    library = build / "src/libneug.so"
    loader = build / "tools/utils/bulk_loader"
    binding = next((build / "tools/python_bind").glob("neug_py_bind*.so"), None)
    cache = build / "CMakeCache.txt"
    if not cache.is_file() or "CMAKE_BUILD_TYPE:STRING=Release" not in cache.read_text().splitlines():
        raise ValueError("Selected NeuG build must be a CMake Release build")
    if not library.is_file() or not loader.is_file() or binding is None:
        raise FileNotFoundError("NeuG Release build must provide libneug.so, bulk_loader, and the Python binding")
    sys.path.insert(0, str(Path(__file__).resolve().parents[3] / "_shared/scripts/benchmark"))
    from run_query_speedup import source_identity
    record = {**source_identity(paths["neug_root"]),
              "build_dir": str(build), "library_sha256": hashlib.sha256(library.read_bytes()).hexdigest(),
              "loader_sha256": hashlib.sha256(loader.read_bytes()).hexdigest(),
              "binding_sha256": hashlib.sha256(binding.read_bytes()).hexdigest(), "build_type": "Release"}
    receipt.parent.mkdir(parents=True, exist_ok=True)
    temporary = receipt.with_suffix(".json.tmp")
    temporary.write_text(json.dumps(record, indent=2) + "\n")
    temporary.replace(receipt)
    print(json.dumps({"receipt": str(receipt), **record}, indent=2))


if __name__ == "__main__":
    main()
