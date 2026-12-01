#!/usr/bin/env python3
"""Run each BI materialization on a fresh database copy and check 15% updates."""
from __future__ import annotations

import argparse
import csv
import hashlib
import importlib.util
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from engine_build import engine_source


INDEXES = ("bi2", "bi3", "bi4", "bi5", "bi6", "bi8", "bi9", "bi10", "bi11",
           "bi12", "bi13", "bi14", "bi15", "bi16", "bi17", "bi19", "bi20")
PARAMETER_QUERIES = {"bi2": "bi-2a", "bi8": "bi-8a", "bi12": "bi-12",
                     "bi13": "bi-13", "bi15": "bi-15a", "bi16": "bi-16a"}
POINT = re.compile(r"^(?:MAINTENANCE|PATH) target=(\S+) mutation=(\S+) "
                   r"operation=(DELETE|INSERT) .*?callbacks=(\d+) "
                   r"callback_seconds=([0-9.eE+-]+).*?source_seconds=([0-9.eE+-]+)", re.M)


def digest(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as stream:
        for block in iter(lambda: stream.read(1024 * 1024), b""):
            h.update(block)
    return h.hexdigest()


def inventory(folder: Path) -> dict[str, tuple[int, int]]:
    """Catch accidental writes to the shared database while running copies."""
    return {str(path.relative_to(folder)): (path.stat().st_size, path.stat().st_mtime_ns)
            for path in folder.rglob("*") if path.is_file()}


def save(path: Path, value: object) -> None:
    temp = path.with_suffix(path.suffix + ".tmp")
    temp.write_text(json.dumps(value, indent=2, ensure_ascii=False) + "\n")
    temp.replace(path)


def sample_parameters(docs: Path, scale: str) -> dict[str, dict]:
    chosen = {}
    with (docs / "parameters" / f"bi-{scale}" / "experiment-benchmark.csv").open() as stream:
        for row in csv.DictReader(stream, delimiter="|"):
            if row["sample_index"] != "1":
                continue
            for index, query in PARAMETER_QUERIES.items():
                if row["query"] == query:
                    chosen[index] = json.loads(row["parameters"])
    if set(chosen) != set(PARAMETER_QUERIES):
        raise ValueError("Missing first parameter row for a BI index")
    return chosen


def prepare_definitions(docs: Path, output: Path, parameters: dict,
                        indexes: tuple[str, ...] | list[str] = INDEXES) -> dict:
    source = docs / "NeuG/queries/index/ldbc-bi"
    target = output / "definitions"
    target.mkdir()
    records = {}
    renderer_path = docs / "NeuG/scripts/benchmark/render_bi_node_indexes.py"
    spec = importlib.util.spec_from_file_location("render_bi_node_indexes", renderer_path)
    renderer = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(renderer)
    for index in indexes:
        folder = target / index
        folder.mkdir()
        original = source / index
        for name in ("index.cypher", "parameter.cypher"):
            if (original / name).exists():
                shutil.copy2(original / name, folder / name)
        if index == "bi4":
            source_files = [source / "bi3" / "index.cypher",
                            original / "forum-country.cypher",
                            original / "message-count.cypher"]
            if any(not path.is_file() for path in source_files):
                raise ValueError("Missing latest BI4 split index or shared BI3 definition")
            (folder / "index.cypher").write_text("\n".join(
                path.read_text().rstrip() for path in source_files) + "\n")
        elif index in ("bi2", "bi8", "bi15", "bi16"):
            raw = parameters[index]
            parsed = {key.split(":", 1)[0]: value for key, value in raw.items()}
            for key in ("person1Id", "person2Id", "maxKnowsLimit"):
                if key in parsed:
                    parsed[key] = int(parsed[key])
            (folder / "index.cypher").write_text(renderer.render(index, parsed)["setup"])
        elif index == "bi12":
            raw = parameters[index]
            text = (folder / "index.cypher").read_text()
            replacements = {
                "$startDate": "TIMESTAMP('" + raw["startDate:DATE"] + " 00:00:00')",
                "$lengthThreshold": raw["lengthThreshold:INT"],
                "$languages": "[" + ",".join(repr(x) for x in raw["languages:STRING[]"].split(";")) + "]",
            }
            for key, value in replacements.items():
                text = text.replace(key, value)
            (folder / "index.cypher").write_text(text)
        if not (folder / "index.cypher").exists():
            raise ValueError("Missing setup for " + index)
        records[index] = {"original": str(original),
                          "definition_sha256": digest(folder / "index.cypher"),
                          "parameters": parameters.get(index)}
        if index == "bi4":
            records[index]["source_files"] = {str(path): digest(path) for path in source_files}
    return records


def parse_measurement(log: Path, index: str, pct: int, limit: float) -> list[dict]:
    text = log.read_text(errors="replace")
    actual = "bi14a" if index == "bi14" else index
    for marker in (f"BENCHMARK_POINT_END index={actual} percentage={pct} ok=1 base_restoration_checked=1",
                   f"BENCHMARK_INDEX_CLEANUP index={actual} ok=1",
                   f"BENCHMARK_DB_CLOSE index={actual} closes=1 ok=1"):
        if marker not in text:
            raise ValueError("Missing benchmark marker: " + marker)
    if re.search(r"RESULT: FAIL|equal=0|registered=0|mismatches=[1-9]", text):
        raise ValueError("Benchmark has a correctness failure")
    baselines = {target: float(seconds) for target, seconds in re.findall(
        r"^SESSION_FILL_BASELINE target=(\S+) samples=1 seconds=([0-9.eE+-]+)", text, re.M)}
    if not baselines or any(value <= 0 for value in baselines.values()):
        raise ValueError("Missing positive FILL baseline")
    points = {}
    group = round_no = None
    for line in text.splitlines():
        found = re.search(r"\bMutation: (\S+)", line)
        if found:
            group = found[1]
        found = re.search(r"\bround (\d+)", line)
        if found:
            round_no = int(found[1])
        found = POINT.match(line)
        if found and round_no and group:
            target, mutation, operation, callbacks, callback, source = found.groups()
            if mutation != group or int(callbacks) <= 0:
                raise ValueError("Missing maintenance callback for " + group)
            key = (group, target, operation, round_no)
            if key in points:
                raise ValueError("Duplicate maintenance point")
            points[key] = float(callback) + float(source)
    groups = {group for group, _, _, _ in points}
    if not groups:
        raise ValueError("No edge groups measured")
    if len(re.findall(r"^ROUND_RESTORED group=\S+ round=\d+ equal=1$", text, re.M)) != len(groups) * 4:
        raise ValueError("Missing base restoration round")
    results = []
    for group in sorted(groups):
        targets = {target for g, target, _, _ in points if g == group}
        for target in sorted(targets):
            if target not in baselines:
                raise ValueError("No FILL baseline for " + target)
            for operation in ("DELETE", "INSERT"):
                samples = [points[(group, target, operation, r)] for r in (2, 3, 4)]
                ratio = 100 * (sum(samples) / len(samples)) / baselines[target]
                results.append(dict(index=index, edge=group, target=target, operation=operation,
                                    percentage=pct, fill_seconds=baselines[target],
                                    mean_maintenance_seconds=sum(samples) / len(samples),
                                    ratio_percent=ratio, passed=ratio <= limit))
    return results


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--docs", type=Path, required=True)
    parser.add_argument("--database", type=Path, required=True)
    parser.add_argument("--engine-source", type=Path, help="NeuG source checkout (defaults to the CMake build source)")
    parser.add_argument("--build", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--scale", choices=("sf1", "sf10"), required=True)
    parser.add_argument("--indexes", nargs="+", choices=INDEXES, default=INDEXES)
    parser.add_argument("--percentage", type=int, default=15)
    parser.add_argument("--limit", type=float, default=30.0)
    parser.add_argument("--scan", action="store_true", help="Continue collecting SF1 diagnostics after a failed index")
    args = parser.parse_args()
    args.engine_source = engine_source(args.build, args.engine_source)
    if args.output.exists():
        raise ValueError("Use a new output directory")
    args.output.mkdir(parents=True)
    parameters = sample_parameters(args.docs, args.scale)
    definitions = prepare_definitions(args.docs, args.output, parameters)
    baseline = args.database.resolve()
    if not all((baseline / name).exists() for name in ("checkpoint", "wal", "schema", "graph.yaml")):
        raise ValueError("Incomplete BI database")
    baseline_inventory = inventory(baseline)
    engine = args.build / "src/libneug.so"
    engine_sha256 = digest(engine)
    save(args.output / "run.json", dict(scale=args.scale, source=str(baseline),
        parameter_source=str((args.docs / "parameters" / f"bi-{args.scale}" / "experiment-benchmark.csv").resolve()),
        engine=str(engine), engine_sha256=engine_sha256,
        baseline_inventory=baseline_inventory,
        engine_commit=subprocess.check_output(
            ["git", "-C", str(args.engine_source), "rev-parse", "HEAD"],
            text=True).strip(), runner_sha256=digest(Path(__file__)),
        percentage=args.percentage, limit=args.limit, definitions=definitions))
    executable = args.build / "tests/inc/bi/bench_bi_all"
    verifier = args.build / "tests/inc/bi/verify_bi_all"
    results = []
    failures = {}
    for index in args.indexes:
        if inventory(baseline) != baseline_inventory:
            raise ValueError("Shared BI baseline changed between indexes")
        if digest(engine) != engine_sha256:
            raise ValueError("Engine changed between indexes")
        actual = "bi14a" if index == "bi14" else index
        directory = args.output / index
        directory.mkdir()
        database = directory / f"bi-{args.scale}"
        subprocess.run(["cp", "-a", "--no-preserve=ownership", "--sparse=always",
                        str(baseline), str(database)], check=True)
        environment = os.environ.copy()
        environment.update(NEUG_BI_INDEX_ROOT=str((args.output / "definitions").resolve()),
                           NEUG_INC_SESSION="1", NEUG_DB_TMP_DIR=str(directory),
                           TMPDIR=str(directory), TMP=str(directory), TEMP=str(directory),
                           PYTHONDONTWRITEBYTECODE="1")
        if index == "bi13":
            environment["NEUG_BI13_END_DATE"] = parameters[index]["endDate:DATE"]
        try:
            try:
                for name, command in (("verify", [verifier, actual, database, str(args.percentage)]),
                                      ("bench", [executable, actual, database, str(args.percentage), "4", directory / "raw.log"])):
                    if name == "bench":
                        environment["NEUG_INC_SKIP_CORRECTNESS"] = "1"
                    with (directory / f"{name}.log").open("w") as stream:
                        process = subprocess.run(list(map(str, command)), env=environment,
                                                 stdout=stream, stderr=subprocess.STDOUT)
                    if process.returncode:
                        raise ValueError(f"{index} {name} failed; see {directory / (name + '.log')}")
                current = parse_measurement(directory / "bench.log", index, args.percentage, args.limit)
                results.extend(current)
                save(directory / "result.json", current)
                if not all(row["passed"] for row in current):
                    raise ValueError(f"{index} exceeds {args.limit}%")
                print(f"{index}: {len(current)} operation points passed; maximum {max(x['ratio_percent'] for x in current):.3f}%", flush=True)
            finally:
                shutil.rmtree(database)
                save(directory / "cleanup.json", {"working_database_removed": True})
        except (OSError, ValueError, subprocess.CalledProcessError) as error:
            failures[index] = str(error)
            save(directory / "error.json", {"error": str(error)})
            print(f"{index}: {error}", flush=True)
            if not args.scan:
                raise
        if inventory(baseline) != baseline_inventory:
            raise ValueError("Shared BI baseline changed during index test")
        if digest(engine) != engine_sha256:
            raise ValueError("Engine changed during index test")
        save(args.output / "results.json", results)
        save(args.output / "failures.json", failures)
    return 1 if failures else 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except (OSError, ValueError, subprocess.CalledProcessError) as error:
        print("ERROR:", error, file=sys.stderr)
        sys.exit(1)
