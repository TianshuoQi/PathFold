#!/usr/bin/env python3
"""Verify and benchmark 15% Hetionet edge updates on fresh databases."""
from __future__ import annotations

import argparse
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from engine_build import engine_source


# The three omitted queries have byte-identical FILL definitions and edge specs:
# 3-16=3-15, 3-12=3-11, and 4-01=3-03.
GROUPS = {
    "2-01-CbGaD": ("BINDS_CbG",),
    "2-02-CdGuD": ("DOWNREGULATES_CdG",),
    "2-03-CrCtD": ("RESEMBLES_CrC",),
    "2-04-CtDrD": ("TREATS_CtD",),
    "2-05-CuGdD": ("UPREGULATES_CuG",),
    "3-01-CbGbCtD": ("BINDS_CbG",),
    "3-02-CbGeAlD": ("BINDS_CbG", "EXPRESSES_AeG"),
    "3-03-CbGiGaD": ("BINDS_CbG", "INTERACTS_GiG"),
    "3-04-CcSEcCtD": ("CAUSES_CcSE",),
    "3-05-CdGdCtD": ("DOWNREGULATES_CdG",),
    "3-06-CdGuCtD": ("DOWNREGULATES_CdG", "UPREGULATES_CuG"),
    "3-07-CiPCiCtD": ("INCLUDES_PCiC",),
    "3-08-CpDpCtD": ("PALLIATES_CpD",),
    "3-09-CrCrCtD": ("RESEMBLES_CrC",),
    "3-10-CrCbGaD": ("RESEMBLES_CrC", "BINDS_CbG"),
    "3-11-CtDdGdD": ("TREATS_CtD", "DOWNREGULATES_DdG"),
    "3-13-CtDlAlD": ("TREATS_CtD", "LOCALIZES_DlA"),
    "3-14-CtDpSpD": ("TREATS_CtD", "PRESENTS_DpS"),
    "3-15-CtDuGdD": ("TREATS_CtD", "UPREGULATES_DuG"),
    "3-17-CuGdCtD": ("UPREGULATES_CuG", "DOWNREGULATES_CdG"),
    "3-18-CuGuCtD": ("UPREGULATES_CuG",),
    "4-02-CbGpBPpGaD": ("BINDS_CbG", "PARTICIPATES_GpBP"),
    "4-03-CbGpPWpGaD": ("BINDS_CbG", "PARTICIPATES_GpPW"),
}
assert len(GROUPS) == 23 and sum(map(len, GROUPS.values())) == 34
ALIASES = {"3-12-CtDdGuD": "3-11-CtDdGdD",
           "3-16-CtDuGuD": "3-15-CtDuGdD",
           "4-01-CbGiGiGaD": "3-03-CbGiGaD"}

PATH_LINE = re.compile(r"^(?:PATH|MAINTENANCE) target=(\S+) mutation=(\S+) "
                       r"operation=(DELETE|INSERT) .*?callbacks=(\d+) "
                       r"callback_seconds=([0-9.eE+-]+).*?source_seconds=([0-9.eE+-]+)$")
BASELINE = re.compile(r"^SESSION_FILL_BASELINE target=(\S+) samples=1 seconds=([0-9.eE+-]+)$", re.M)
RESTORED = re.compile(r"^ROUND_RESTORED group=(\S+) round=(\d+) equal=1$")


def digest(path: Path) -> str:
    value = hashlib.sha256()
    with path.open("rb") as stream:
        for block in iter(lambda: stream.read(1024 * 1024), b""):
            value.update(block)
    return value.hexdigest()


def inventory(folder: Path) -> dict[str, tuple[int, int]]:
    return {str(path.relative_to(folder)): (path.stat().st_size, path.stat().st_mtime_ns)
            for path in folder.rglob("*") if path.is_file()}


def save(path: Path, data: object) -> None:
    temporary = path.with_suffix(path.suffix + ".tmp")
    temporary.write_text(json.dumps(data, indent=2, ensure_ascii=False) + "\n")
    temporary.replace(path)


def require_marker(text: str, marker: str) -> None:
    if marker not in text:
        raise ValueError("Missing marker: " + marker)


def validate_verify(path: Path, index: str) -> None:
    text = path.read_text(errors="replace")
    expected = GROUPS[index]
    observed = re.findall(r"^  Mutation: (\S+)$", text, re.M)
    if observed != list(expected):
        raise ValueError(f"{index}: verification edge groups differ: {observed}")
    if len(re.findall(r"^  RESULT: PASS$", text, re.M)) != len(expected):
        raise ValueError(f"{index}: a verification group failed")
    require_marker(text, f"Correctness summary for hetionet_{index}: {len(expected)}/{len(expected)} mutation groups passed")
    if "RESULT: FAIL" in text or "mismatches=1" in text:
        raise ValueError(f"{index}: verification failed")


def parse_bench(path: Path, index: str, percentage: int, limit: float) -> list[dict]:
    text = path.read_text(errors="replace")
    actual = "hetionet_" + index
    for marker in (f"BENCHMARK_POINT_END index={actual} percentage={percentage} ok=1 base_restoration_checked=1",
                   f"BENCHMARK_INDEX_CLEANUP index={actual} ok=1",
                   f"BENCHMARK_DB_CLOSE index={actual} closes=1 ok=1"):
        require_marker(text, marker)
    if re.search(r"RESULT: FAIL|equal=0|registered=0|mismatches=[1-9]", text):
        raise ValueError(f"{index}: benchmark correctness failure")
    baselines = {target: float(seconds) for target, seconds in BASELINE.findall(text)}
    if not baselines or any(seconds <= 0 for seconds in baselines.values()):
        raise ValueError(f"{index}: missing positive FILL baseline")
    observed_groups = re.findall(r"^  Mutation: (\S+)$", text, re.M)
    if observed_groups != list(GROUPS[index]):
        raise ValueError(f"{index}: benchmark edge groups differ: {observed_groups}")
    points: dict[tuple[str, str, str, int], float] = {}
    operation_order: dict[tuple[str, str, int], list[str]] = {}
    restored: set[tuple[str, int]] = set()
    group = None
    round_no = None
    for line in text.splitlines():
        found = re.match(r"^  Mutation: (\S+)$", line)
        if found:
            group, round_no = found[1], None
        found = re.search(r"\bround (\d+)", line)
        if found:
            round_no = int(found[1])
        found = PATH_LINE.match(line)
        if found and group and round_no:
            target, mutation, operation, callbacks, callback, source = found.groups()
            if mutation != group or int(callbacks) < 1:
                raise ValueError(f"{index}: invalid maintenance callback")
            key = (group, target, operation, round_no)
            if key in points:
                raise ValueError(f"{index}: duplicate maintenance point {key}")
            points[key] = float(callback) + float(source)
            operation_order.setdefault((group, target, round_no), []).append(operation)
        found = RESTORED.match(line)
        if found:
            restored.add((found[1], int(found[2])))
    expected_restore = {(group, round_no) for group in GROUPS[index] for round_no in range(1, 5)}
    if restored != expected_restore:
        raise ValueError(f"{index}: incomplete per-round base restoration")
    results = []
    for group in GROUPS[index]:
        targets = {target for g, target, _, _ in points if g == group}
        if not targets:
            raise ValueError(f"{index}/{group}: no FILL target")
        for target in sorted(targets):
            if target not in baselines:
                raise ValueError(f"{index}/{group}: no FILL baseline for {target}")
            for round_no in range(1, 5):
                if operation_order.get((group, target, round_no)) != ["DELETE", "INSERT"]:
                    raise ValueError(f"{index}/{group}: expected DELETE then INSERT at round {round_no}")
            for operation in ("DELETE", "INSERT"):
                samples = [points[(group, target, operation, round_no)] for round_no in (2, 3, 4)]
                mean = sum(samples) / len(samples)
                ratio = 100 * mean / baselines[target]
                results.append(dict(index=index, edge=group, target=target, operation=operation,
                                    percentage=percentage, fill_seconds=baselines[target],
                                    formal_rounds=3, mean_maintenance_seconds=mean,
                                    ratio_percent=ratio, passed=ratio <= limit))
    return results


def run(command: list[Path | str], log: Path, environment: dict[str, str]) -> None:
    with log.open("w") as stream:
        process = subprocess.run(list(map(str, command)), env=environment,
                                 stdout=stream, stderr=subprocess.STDOUT)
    if process.returncode:
        raise ValueError(f"Command exited {process.returncode}; see {log}")


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--database", type=Path, required=True, help="Clean Hetionet baseline")
    parser.add_argument("--engine-source", type=Path, help="NeuG source checkout (defaults to the CMake build source)")
    parser.add_argument("--build", type=Path, required=True, help="NeuG CMake Release build")
    parser.add_argument("--output", type=Path, required=True, help="New result directory outside the source tree")
    parser.add_argument("--indexes", nargs="+", choices=GROUPS, default=list(GROUPS))
    parser.add_argument("--percentage", type=int, default=15)
    parser.add_argument("--limit", type=float, default=30.0)
    parser.add_argument("--scan", action="store_true", help="Continue after an index fails")
    args = parser.parse_args()
    args.engine_source = engine_source(args.build, args.engine_source)
    args.indexes = list(dict.fromkeys(args.indexes))
    if args.percentage != 15 or args.limit <= 0:
        raise ValueError("This protocol uses exactly 15% updates and a positive limit")
    baseline = args.database.resolve(strict=True)
    build = args.build.resolve(strict=True)
    output = args.output.resolve()
    source = args.engine_source
    definition_root = source / "tests/inc/index/hetionet"
    for alias, canonical in ALIASES.items():
        if digest(definition_root / alias / "index.cypher") != digest(definition_root / canonical / "index.cypher"):
            raise ValueError(f"Previously identical Hetionet index changed: {alias}")
    if output.exists() or output == baseline or baseline in output.parents or output == source or source in output.parents:
        raise ValueError("Use a new output directory outside the baseline and source tree")
    if not all((baseline / name).exists() for name in ("checkpoint", "wal", "schema", "graph.yaml")):
        raise ValueError("Incomplete Hetionet baseline")
    engine = build / "src/libneug.so"
    engine_sha = digest(engine)
    verifier = build / "tests/inc/hetionet/verify_hetionet"
    if not verifier.is_file():
        raise ValueError(f"Build verifier first: {verifier}")
    definitions = {}
    executables = {}
    for index in args.indexes:
        definition = definition_root / index / "index.cypher"
        executable = build / "tests/inc/hetionet" / index / f"bench_hetionet_{index}"
        if not executable.is_file():
            raise ValueError(f"Build benchmark first: {executable}")
        definitions[index] = digest(definition)
        executables[index] = executable
    baseline_inventory = inventory(baseline)
    output.mkdir(parents=True)
    save(output / "run.json", dict(source_database=str(baseline), baseline_inventory=baseline_inventory,
         source_commit=subprocess.check_output(["git", "-C", str(source), "rev-parse", "HEAD"], text=True).strip(),
         engine=str(engine), engine_sha256=engine_sha, runner_sha256=digest(Path(__file__)),
         definition_sha256=definitions, percentage=args.percentage, rounds=4, warmup_round=1,
         formal_rounds=[2, 3, 4], limit_percent=args.limit, indexes=args.indexes,
         expected_edge_groups=sum(len(GROUPS[index]) for index in args.indexes)))
    results = []
    failures = {}
    for index in args.indexes:
        if inventory(baseline) != baseline_inventory or digest(engine) != engine_sha or digest(definition_root / index / "index.cypher") != definitions[index]:
            raise ValueError("Baseline, engine, or definition changed between indexes")
        directory = output / index
        directory.mkdir()
        environment = os.environ.copy()
        for name in ("NEUG_INC_MUTATIONS", "NEUG_INC_SKIP_CORRECTNESS",
                     "NEUG_DISABLE_FACTORIZED_TWO_HOP_COUNT"):
            environment.pop(name, None)
        environment.update(NEUG_INC_SESSION="1", NEUG_DB_TMP_DIR=str(directory),
                           TMPDIR=str(directory), TMP=str(directory), TEMP=str(directory),
                           PYTHONDONTWRITEBYTECODE="1")
        try:
            for stage in ("verify", "bench"):
                database = directory / f"{stage}-db"
                try:
                    subprocess.run(["cp", "-a", "--no-preserve=ownership", "--sparse=always",
                                    str(baseline), str(database)], check=True)
                    if stage == "verify":
                        run([verifier, f"hetionet_{index}", database, str(args.percentage)],
                            directory / "verify.log", environment)
                        validate_verify(directory / "verify.log", index)
                    else:
                        environment["NEUG_INC_SKIP_CORRECTNESS"] = "1"
                        run([executables[index], database, str(args.percentage), "4", directory / "raw.log"],
                            directory / "bench.log", environment)
                        current = parse_bench(directory / "bench.log", index, args.percentage, args.limit)
                        results.extend(current)
                        save(directory / "result.json", current)
                        if not all(row["passed"] for row in current):
                            raise ValueError(f"{index} exceeds {args.limit}%")
                        print(f"{index}: {len(current)} DELETE/INSERT points; maximum {max(row['ratio_percent'] for row in current):.3f}%", flush=True)
                finally:
                    if database.exists():
                        shutil.rmtree(database)
                    save(directory / f"{stage}-cleanup.json", {"working_database_removed": True})
        except (OSError, ValueError, subprocess.CalledProcessError) as error:
            failures[index] = str(error)
            save(directory / "error.json", {"error": str(error)})
            print(f"{index}: {error}", flush=True)
            if not args.scan:
                raise
        if inventory(baseline) != baseline_inventory or digest(engine) != engine_sha or digest(definition_root / index / "index.cypher") != definitions[index]:
            raise ValueError("Baseline, engine, or definition changed during index test")
        save(output / "results.json", results)
        save(output / "failures.json", failures)
    return 1 if failures else 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except (OSError, ValueError, subprocess.CalledProcessError) as error:
        print("ERROR:", error, file=sys.stderr)
        sys.exit(1)
