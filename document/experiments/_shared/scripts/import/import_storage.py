"""Independent database copies with sparse-file-aware, full-byte verification."""
from __future__ import annotations

import errno
import hashlib
import os
import struct
import subprocess
import uuid
from pathlib import Path

from import_common import now, save


def regular_files(root: Path) -> dict[str, Path]:
    result = {}
    for path in root.rglob("*"):
        if path.is_symlink():
            raise ValueError(f"database contains a symbolic link: {path}")
        if path.is_file():
            result[str(path.relative_to(root))] = path
    return result


def assert_idle(root: Path) -> None:
    owners = set()
    for process in Path("/proc").iterdir():
        if not process.name.isdigit() or process.name == str(os.getpid()):
            continue
        try:
            if process.stat().st_uid != os.getuid():
                continue
            if str(root) + "/" in (process / "maps").read_text():
                owners.add(process.name)
            for fd in (process / "fd").iterdir():
                try:
                    target = os.readlink(fd)
                except FileNotFoundError:
                    continue
                if target.startswith(str(root) + "/"):
                    owners.add(process.name)
        except (FileNotFoundError, ProcessLookupError):
            continue
        except PermissionError:
            # Some same-user login helpers deliberately prohibit ptrace; database
            # servers and unknown processes must still be inspectable.
            try:
                name = (process / "comm").read_text().strip()
            except FileNotFoundError:
                continue
            if name not in {"sd-pam", "(sd-pam)", "sshd"}:
                raise RuntimeError(f"cannot check whether PID {process.name} ({name}) uses {root}")
    if owners:
        raise RuntimeError(f"database is in use by PIDs {sorted(owners)}: {root}")
    if (root / "neugdb.lock").exists():
        raise RuntimeError(f"NeuG lock exists: {root / 'neugdb.lock'}; inspect its owner before removing it")


def extents(fd: int, size: int):
    position = 0
    while position < size:
        try:
            start = os.lseek(fd, position, os.SEEK_DATA)
        except OSError as error:
            if error.errno == errno.ENXIO:
                return
            if error.errno in (errno.EINVAL, errno.ENOTSUP):
                yield 0, size
                return
            raise
        end = min(size, os.lseek(fd, start, os.SEEK_HOLE))
        yield start, end
        position = end


def compare_file(source: Path, target: Path) -> dict:
    left, right = source.stat(), target.stat()
    if left.st_size != right.st_size:
        raise ValueError(f"file sizes differ: {source}, {target}")
    if (left.st_dev, left.st_ino) == (right.st_dev, right.st_ino):
        raise ValueError(f"hard-linked database file: {source}, {target}")
    checked = 0
    result = hashlib.sha256()
    with source.open("rb") as a, target.open("rb") as b:
        ranges = sorted([*extents(a.fileno(), left.st_size), *extents(b.fileno(), right.st_size)])
        merged = []
        for start, end in ranges:
            if merged and start <= merged[-1][1]:
                merged[-1][1] = max(merged[-1][1], end)
            else:
                merged.append([start, end])
        for start, end in merged:
            result.update(struct.pack("<QQ", start, end))
            a.seek(start)
            b.seek(start)
            remaining = end - start
            while remaining:
                size = min(8 * 1024**2, remaining)
                x, y = a.read(size), b.read(size)
                if len(x) != size or x != y:
                    raise ValueError(f"copy differs at offset {end - remaining}: {source}, {target}")
                result.update(x)
                remaining -= size
                checked += size
    for path, before in ((source, left), (target, right)):
        after = path.stat()
        if (before.st_size, before.st_mtime_ns) != (after.st_size, after.st_mtime_ns):
            raise RuntimeError(f"file changed during comparison: {path}")
    return {"size": left.st_size, "checked_data_bytes": checked, "common_zero_hole_bytes": left.st_size - checked, "extent_sha256": result.hexdigest()}


def independent_inodes(source: Path, target: Path) -> dict:
    a, b = regular_files(source), regular_files(target)
    left = {(p.stat().st_dev, p.stat().st_ino) for p in a.values()}
    right = {(p.stat().st_dev, p.stat().st_ino) for p in b.values()}
    if left & right:
        raise ValueError("baseline and optimized share file inodes")
    if not a or not b:
        raise ValueError("empty database tree")
    return {"source_files": len(a), "target_files": len(b), "no_hardlinks": True}


def relocate_neo4j(root: Path) -> dict | None:
    path = root / "conf/neo4j.conf"
    if not path.exists():
        return None
    before = path.read_text()
    lines = []
    for line in before.splitlines():
        if line.startswith("server.directories.data="):
            line = f"server.directories.data={root / 'data'}"
        elif line.startswith("server.directories.logs="):
            line = f"server.directories.logs={root / 'logs'}"
        lines.append(line)
    after = "\n".join(lines) + "\n"
    if before != after:
        path.write_text(after)
    return {"before": before, "after": after, "after_copy_byte_verification": True}


def copy_database(source: Path, target: Path, engine: str, report: Path) -> None:
    assert_idle(source)
    if target.exists():
        raise FileExistsError(f"refusing to replace optimized database: {target}")
    initial = {name: (p.stat().st_size, p.stat().st_mtime_ns) for name, p in regular_files(source).items()}
    staging = target.with_name(f".{target.name}.copy-{uuid.uuid4().hex}")
    save(report, {"status": "running", "source": str(source), "target": str(target), "staging": str(staging)})
    subprocess.run(["cp", "-a", "--reflink=auto", "--sparse=always", str(source), str(staging)], check=True)
    left, right = regular_files(source), regular_files(staging)
    if left.keys() != right.keys():
        raise ValueError("source and copied database have different file sets")
    checks = []
    for name, path in sorted(left.items()):
        checks.append({"file": name, **compare_file(path, right[name])})
    independent_inodes(source, staging)
    current = {name: (p.stat().st_size, p.stat().st_mtime_ns) for name, p in regular_files(source).items()}
    if current != initial:
        raise RuntimeError("baseline changed during copy; the staging copy was not published")
    # Never replace a database created by another process while the copy ran.
    if target.exists():
        raise FileExistsError(target)
    staging.rename(target)
    relocation = relocate_neo4j(target) if engine == "neo4j" else None
    save(report, {"status": "passed", "source": str(source), "target": str(target), "method": "independent sparse copy; union of allocated extents compared byte for byte; shared holes are zero", "files": checks, "no_hardlinks": True, "configuration_relocation": relocation, "optimization_indexes_ready": False, "finished": now()})
