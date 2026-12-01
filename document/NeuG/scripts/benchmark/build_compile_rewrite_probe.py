#!/usr/bin/env python3
"""Build the native compile-only probe with an existing NeuG CMake configuration."""
import argparse
import json
from pathlib import Path
import shlex
import subprocess
import tempfile


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--build-dir", type=Path, required=True)
    parser.add_argument("--out", type=Path, required=True)
    args = parser.parse_args()
    build = args.build_dir.resolve()
    output = args.out.resolve()
    source = Path(__file__).with_name("compile_rewrite_probe.cc").resolve()
    entries = json.loads((build / "compile_commands.json").read_text())
    entry = next(e for e in entries if Path(e["file"]).name == "query_runner.cc")
    command = entry.get("arguments") or shlex.split(entry["command"])
    output.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="neug-compile-probe-") as directory:
        obj = str(Path(directory) / "probe.o")
        command[command.index("-o") + 1] = obj
        command[command.index(entry["file"])] = str(source)
        subprocess.run(command, cwd=entry["directory"], check=True)
        link = shlex.split((build / "examples/cpp/CMakeFiles/query_runner.dir/link.txt").read_text())
        link[link.index("CMakeFiles/query_runner.dir/query_runner.cc.o")] = obj
        link[link.index("-o") + 1] = str(output)
        subprocess.run(link, cwd=build / "examples/cpp", check=True)


if __name__ == "__main__":
    main()
