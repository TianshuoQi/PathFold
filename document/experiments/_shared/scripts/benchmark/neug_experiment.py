"""Shared runtime, process and read-only inspection helpers for NeuG experiments."""
from __future__ import annotations

import argparse
import csv
import hashlib
import json
import math
import os
from pathlib import Path
import re
import subprocess
import sys

import run_query_speedup as common

ROOT = common.ROOT


def read(path):
    return json.loads(Path(path).read_text())


def write(path, value):
    Path(path).write_text(json.dumps(value, ensure_ascii=False, indent=2, allow_nan=False) + "\n")


def sha(path):
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def text(source):
    value = source.get("text")
    if value is None:
        value = (ROOT / source["path"]).read_text()
    if hashlib.sha256(value.encode()).hexdigest() != source["sha256"]:
        raise ValueError(f"changed SQL: {source.get('origin')}")
    return value


def artifacts(manifest):
    for name, expected in manifest["artifacts"].items():
        if sha(ROOT / name) != expected:
            raise ValueError(f"changed experiment input: {name}")


def rows(path):
    with Path(path).open(newline="") as handle:
        return list(csv.DictReader(handle))


def csvwrite(path, records):
    if not records:
        raise ValueError("empty CSV output")
    with Path(path).open("w", newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=list(records[0]), lineterminator="\n")
        writer.writeheader()
        writer.writerows(records)


def statements(value):
    """Split Cypher outside quoted strings and comments, retaining comments."""
    result, start, index = [], 0, 0
    quote = None
    line_comment = block_comment = False
    while index < len(value):
        char, pair = value[index], value[index:index + 2]
        if line_comment:
            line_comment = char != "\n"
        elif block_comment:
            if pair == "*/":
                block_comment = False
                index += 1
        elif quote:
            if char == "\\":
                index += 1
            elif char == quote:
                if index + 1 < len(value) and value[index + 1] == quote:
                    index += 1
                else:
                    quote = None
        elif pair == "//":
            line_comment = True
            index += 1
        elif pair == "/*":
            block_comment = True
            index += 1
        elif char in "'\"`":
            quote = char
        elif char == ";":
            if value[start:index].strip():
                result.append(value[start:index].strip())
            start = index + 1
        index += 1
    if quote or block_comment:
        raise ValueError("unterminated Cypher string/comment")
    tail = value[start:].strip()
    if re.sub(r"(?s)/\*.*?\*/|//[^\n]*", "", tail).strip():
        result.append(tail)
    return result


def config(path):
    return common.tomllib.loads(Path(path).read_text())


def database(settings, workload, side):
    return common.database(settings, "neug", workload, side)


def inventory(path):
    return {str(p.relative_to(path)): [p.stat().st_size, p.stat().st_mtime_ns]
            for p in sorted(Path(path).rglob("*")) if p.is_file()}


def disjoint(*paths):
    resolved = [Path(p).expanduser().resolve() for p in paths]
    for i, left in enumerate(resolved):
        for right in resolved[i + 1:]:
            if left == right or left in right.parents or right in left.parents:
                raise ValueError(f"overlapping database/output paths: {left}, {right}")


def runtime(settings, profile, specification):
    engine = settings["engines"][profile]
    root, build = (Path(engine[key]).expanduser().resolve() for key in ("root", "build_dir"))
    commit = subprocess.check_output(["git", "-C", str(root), "rev-parse", "HEAD"], text=True).strip()
    if commit != specification["commit"]:
        raise ValueError(f"{profile}: checkout {specification['commit']}, found {commit}")
    dirty = subprocess.check_output(["git", "-C", str(root), "diff", "--name-only", "HEAD", "--",
        "include", "src", "cmake", "CMakeLists.txt", "examples/cpp/query_runner.cc", "tools/python_bind"], text=True)
    if dirty.strip():
        raise ValueError(f"{profile}: modified runtime source: {dirty.strip()}")
    binary, library = build / "examples/cpp/query_runner", build / "src/libneug.so"
    if not binary.is_file() or not library.is_file():
        raise ValueError(f"{profile}: build query_runner and neug first: {build}")
    return {"root": str(root), "build_dir": str(build), "commit": commit,
            "runner": str(binary), "runner_sha256": sha(binary), "library_sha256": sha(library),
            "machine": common.machine_identity()}


def environment(identity, *, build=False):
    result = dict(os.environ)
    for key in list(result):
        if key.startswith(("NEUG_", "GLOG_")):
            result.pop(key)
    root, directory = Path(identity["root"]), Path(identity["build_dir"])
    result["NEUG_ROOT"], result["NEUG_BUILD_DIR"] = str(root), str(directory)
    result["PYTHONPATH"] = os.pathsep.join([str(root / "tools/python_bind"), str(directory / "tools/python_bind")])
    result["LD_LIBRARY_PATH"] = os.pathsep.join([str(directory / d) for d in (
        "src", "lib", "third_party/protobuf/lib", "third_party/arrow/lib", "third_party/libgrape-lite/lib")]
        + ([result["LD_LIBRARY_PATH"]] if result.get("LD_LIBRARY_PATH") else []))
    result["PYTHONDONTWRITEBYTECODE"] = "1"
    result["GLOG_minloglevel"] = "0"
    if build:
        result["NEUG_DISABLE_INDEX_REWRITE"] = "1"
    return result


def runner_statement(statement):
    """Protect the native runner's splitter without changing quoted SQL values.

    Keep block-comment scheduling markers; remove prose line comments and
    replace semicolons inside block comments, which the native lexer splits.
    """
    tokens = re.compile(r"'(?:\\.|''|[^'\\])*'|\"(?:\\.|\"\"|[^\"\\])*\"|`(?:``|[^`])*`|//[^\n]*|/\*.*?\*/", re.S)
    def replace(match):
        value = match[0]
        if value.startswith("//"):
            return " "
        if value.startswith("/*"):
            return value.replace(";", ",")
        return value
    return tokens.sub(replace, statement)


def native(identity, db, source, output, *, workers=1, readonly=False, persist=True):
    output.mkdir(parents=True, exist_ok=False)
    query = output / "setup.cypher"
    annotated = []
    for index, statement in enumerate(statements(source), 1):
        statement = runner_statement(statement)
        clean = re.sub(r"(?s)/\*.*?\*/|//[^\n]*", "", statement).strip()
        mode = "read" if readonly else "update" if re.match(r"(?i)(FILL|MATCH|CALL)\b", clean) else "schema"
        annotated.append(f"/* index_step: exp_s{index:03d} */\n/* access_mode: {mode} */\n{statement};")
    query.write_text("\n\n".join(annotated) + "\n")
    command = [identity["runner"], "--db", str(db), "--query-file", str(query),
        "--access-mode", "read" if readonly else "schema", "--db-mode", "read-only" if readonly else "read-write",
        "--threads", "64", "--memory-level", "1", "--runs", "1", "--warmup", "0",
        "--parallel-index-workers", str(workers), "--parallel-index-thread-capacity", str(64 * workers),
        "--parallel-index-memory-capacity-gib", "160", "--parallel-index-min-available-memory-gib", "24",
        "--statement-output", str(output / "statements.csv"), "--output", str(output / "timing.csv")]
    if persist and not readonly:
        command += ["--checkpoint-on-close"]
    write(output / "command.json", command)
    with (output / "stdout.log").open("w") as stdout, (output / "stderr.log").open("w") as stderr:
        subprocess.run(command, env=environment(identity, build=not readonly), stdout=stdout, stderr=stderr, check=True)
    records = rows(output / "timing.csv")
    if len(records) != 1 or records[0]["run"] != "0" or records[0]["param_index"] != "0":
        raise ValueError("construction requires exactly one complete native run")
    value = float(records[0]["elapsed_ms"]) / 1000
    if not math.isfinite(value) or value <= 0:
        raise ValueError("invalid construction duration")
    return {"seconds": value, "statements": rows(output / "statements.csv"),
            "native_output_sha256": sha(output / "timing.csv"),
            "checkpoint": "on close, outside native setup timer"}


def inspect(identity, db, output):
    output.parent.mkdir(parents=True, exist_ok=True)
    command = [sys.executable, str(Path(__file__).resolve()), "--inspect", str(db), "--output", str(output)]
    with output.with_suffix(".log").open("w") as log:
        subprocess.run(command, env=environment(identity), stdout=log, stderr=subprocess.STDOUT, check=True)
    return read(output)


def inspect_worker(db_path, output):
    settings = {"paths": {"neug_root": os.environ["NEUG_ROOT"], "neug_build_dir": os.environ["NEUG_BUILD_DIR"],
                         "database_root": str(db_path.parent)},
                "databases": {"neug": {"ic_baseline": str(db_path)}}}
    with common.Engine("neug", "ic", "baseline", settings, output.parent) as engine:
        catalog = engine.execute("CALL show_indexes() RETURN *", {}, timed=False)[1]
        nodes = engine.execute("MATCH (n) RETURN count(n)", {}, timed=False)[1][0][0]
        edges = engine.execute("MATCH ()-[r]->() RETURN count(r)", {}, timed=False)[1][0][0]
    write(output, {"database": str(db_path), "catalog": catalog, "counts": [nodes, edges]})


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--inspect", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    inspect_worker(args.inspect, args.output)
