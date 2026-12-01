"""Locate the engine source recorded by a NeuG build."""

from pathlib import Path


def engine_source(build: Path, override: Path | None) -> Path:
    if override is not None:
        return override.resolve(strict=True)
    cache = build / "CMakeCache.txt"
    prefix = "CMAKE_HOME_DIRECTORY:INTERNAL="
    if cache.is_file():
        for line in cache.read_text().splitlines():
            if line.startswith(prefix):
                return Path(line[len(prefix):]).resolve(strict=True)
    raise ValueError("Pass --engine-source when the build has no CMake source directory")
