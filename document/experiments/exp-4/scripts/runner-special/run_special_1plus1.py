#!/usr/bin/env python3
"""Run the three supplementary Exp-4 BI indexes with a 1+1 protocol.

Each index is built once in a session; its update groups are measured at
1, 5, 10 and 15 percent.  Every percentage has one warmup round and one formal
DELETE/INSERT round.  The independent verifier runs once at 15 percent on its
own database copy, matching the Exp-4 performance-only workflow.
"""
from __future__ import annotations

import argparse
import csv
from decimal import Decimal, ROUND_FLOOR, getcontext
import json
import math
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from engine_build import engine_source

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent / "runner-1plus1"))
from run_index_updates_no_writeback import (  # noqa: E402
    check_verify, digest, fields, inventory, number, paired, save,)

getcontext().prec = 50

SPECIAL_GROUPS = {
    "bi9p": ("HASCREATOR_POST",),
    "bi11s": ("KNOWS_PERSON_PERSON", "ISLOCATEDIN_PERSON_PLACE", "ISPARTOF_PLACE_PLACE"),
    "bi17f": ("REPLYOF_COMMENT", "REPLYOF_POST", "CONTAINEROF_FORUM_POST"),
}
SPECIAL_FILES = {
    "bi9p": ("bi9/post-creator.cypher",),
    "bi11s": ("bi11/same-country-knows.cypher",),
    "bi17f": ("bi17/root-forum.cypher",),
}
ORDER = ("bi9p", "bi11s", "bi17f")
MUTATION = re.compile(r"^  Mutation: (\S+)$")
TARGETS = re.compile(r"^    FILL target\(s\): (.+)$")
ROUND = re.compile(r"^    round (\d+)(?: \(warmup\))?$")
RESTORED = re.compile(r"^ROUND_RESTORED group=(\S+) round=(\d+) equal=1$")
POINT_BEGIN = re.compile(r"^BENCHMARK_POINT_BEGIN index=(\S+) percentage=([0-9.]+) ")
PREFIX = re.compile(r"^SAMPLE_PREFIX group=(\S+) variant=(\d+) percentage=([0-9.]+) "
                    r"population=(\d+) selected=(\d+) original_population=1$")
PERCENTAGES = ("1", "5", "10", "15")
THREADS = 24
FILL_THREADS = 24


def fmt(value: Decimal, places: int) -> str:
    rounded = value.quantize(Decimal(1).scaleb(-places), rounding=ROUND_FLOOR)
    return "0.0" if rounded == 0 else str(rounded.normalize())


def expected_targets_multi(text: str) -> dict[str, tuple[str, ...]]:
    result: dict[str, tuple[str, ...]] = {}
    current = None
    for line in text.splitlines():
        match = MUTATION.match(line)
        if match:
            current = match[1]
        match = TARGETS.match(line)
        if match and current:
            value = tuple(part.strip() for part in match[1].split(", "))
            if current in result and result[current] != value:
                raise ValueError(f"inconsistent FILL target list for {current}")
            result[current] = value
    return result


def parse_bench(path: Path, actual: str, groups: tuple[str, ...]) -> tuple[list[dict], list[dict], list[dict]]:
    text = path.read_text(errors="replace")
    lines = text.splitlines()
    must = [f"BENCHMARK_POINT_END index={actual} percentage={p} ok=1 base_restoration_checked=1"
            for p in PERCENTAGES]
    must += [f"BENCHMARK_UPDATES_END index={actual} ok=1",
             f"BENCHMARK_INDEX_CLEANUP index={actual} ok=1",
             f"BENCHMARK_DB_CLOSE index={actual} closes=1 ok=1"]
    for marker in must:
        if lines.count(marker) != 1:
            raise ValueError(f"{actual}: missing/duplicate benchmark marker {marker}")
    if re.search(r"RESULT: FAIL|equal=0|registered=0|mismatches=[1-9]", text):
        raise ValueError(f"{actual}: benchmark correctness failure")

    targets = expected_targets_multi(text)
    if tuple(targets) != groups or any(not values or any(not item for item in values)
                                       for values in targets.values()):
        raise ValueError(f"{actual}: unexpected edge groups/FILL targets {tuple(targets)}")

    baselines: dict[str, tuple[Decimal, Decimal, Decimal]] = {}
    sampled: dict[tuple[str, str, int], int] = {}
    populations: dict[tuple[str, str, int], int] = {}
    points: dict[tuple[str, str, str, str, int], dict] = {}
    order: dict[tuple[str, str, str, int], list[str]] = {}
    restored: set[tuple[str, str, int]] = set()
    rounds: dict[tuple[str, str], list[tuple[int, bool]]] = {}
    pct = group = round_no = None

    for line in lines:
        match = POINT_BEGIN.match(line)
        if match:
            if match[1] != actual or match[2] not in PERCENTAGES:
                raise ValueError(f"{actual}: invalid point begin {line}")
            pct, group, round_no = match[2], None, None
            continue
        match = MUTATION.match(line)
        if match:
            group, round_no = match[1], None
            continue
        match = ROUND.match(line)
        if match:
            if pct is None or group not in targets:
                raise ValueError(f"{actual}: round outside a point/group: {line}")
            round_no = int(match[1])
            rounds.setdefault((pct, group), []).append((round_no, line.endswith("(warmup)")))
            continue
        match = PREFIX.match(line)
        if match:
            edge, variant, percentage, population, selected = match.groups()
            population, selected = int(population), int(selected)
            expected = math.floor(population * float(percentage) / 100.0) if population else 0
            if population and expected == 0:
                expected = 1
            key = percentage, edge, int(variant)
            if percentage != pct or edge not in targets or key in sampled:
                raise ValueError(f"{actual}: invalid sample {line}")
            if selected != expected:
                raise ValueError(f"{actual}: sample {selected} != expected {expected}: {line}")
            sampled[key] = selected
            populations[key] = population
            continue
        if line.startswith("SESSION_FILL_BASELINE "):
            data = fields(line)
            target = data.get("target")
            if target is None or target in baselines or data.get("samples") != "1" or data.get("coverage") != "1":
                raise ValueError(f"{actual}: incomplete/duplicate FILL baseline {target}")
            fill = number(data, "seconds", target)
            writeback = number(data, "writeback_seconds", target)
            compute = number(data, "compute_seconds", target)
            paired(fill, writeback, compute, f"{actual}/{target} FILL")
            if fill <= 0 or compute <= 0:
                raise ValueError(f"{actual}/{target}: non-positive FILL timing")
            baselines[target] = fill, writeback, compute
            continue
        if line.startswith(("PATH ", "MAINTENANCE ")):
            if pct is None or group not in targets or round_no not in (1, 2):
                raise ValueError(f"{actual}: maintenance outside measured rounds: {line}")
            data = fields(line)
            target, mutation, operation = data.get("target"), data.get("mutation"), data.get("operation")
            if mutation != group or target not in targets[group] or operation not in ("DELETE", "INSERT"):
                raise ValueError(f"{actual}: mismatched maintenance identity: {line}")
            if data.get("coverage") != "1" or int(data.get("callbacks", "0")) <= 0:
                raise ValueError(f"{actual}: incomplete maintenance path: {line}")
            callback = number(data, "callback_seconds", f"{group}/{target}/{operation}")
            source = number(data, "source_seconds", f"{group}/{target}/{operation}")
            inclusive = callback + source
            writeback = number(data, "writeback_seconds", f"{group}/{target}/{operation}")
            compute = number(data, "compute_seconds", f"{group}/{target}/{operation}")
            paired(inclusive, writeback, compute, f"{actual}/{pct}/{group}/{target}/{operation}")
            key = pct, group, target, operation, round_no
            if key in points:
                raise ValueError(f"{actual}: duplicate point {key}")
            points[key] = dict(index=actual, percentage=pct, edge=group, target=target,
                               operation=operation, round=round_no,
                               events=int(data.get("events", "-1")),
                               inclusive=inclusive, writeback=writeback, compute=compute)
            order.setdefault((pct, group, target, round_no), []).append(operation)
            continue
        match = RESTORED.match(line)
        if match:
            key = pct, match[1], int(match[2])
            if key in restored:
                raise ValueError(f"{actual}: duplicate restoration {key}")
            restored.add(key)

    all_targets = {target for values in targets.values() for target in values}
    if set(baselines) != all_targets:
        raise ValueError(f"{actual}: incomplete FILL baselines: {set(baselines)} != {all_targets}")
    expected_samples = {(p, group, 0) for p in PERCENTAGES for group in groups}
    if set(sampled) != expected_samples:
        raise ValueError(f"{actual}: incomplete sample prefixes")
    expected_rounds = [(1, True), (2, False)]
    for p in PERCENTAGES:
        for group in groups:
            if rounds.get((p, group)) != expected_rounds:
                raise ValueError(f"{actual}/{p}%/{group}: rounds {rounds.get((p, group))}")
    if restored != {(p, group, r) for p in PERCENTAGES for group in groups for r in (1, 2)}:
        raise ValueError(f"{actual}: incomplete base-graph restoration")

    results, samples, fills = [], [], []
    for p in PERCENTAGES:
        for group in groups:
            selected = sum(value for (percentage, edge, _), value in sampled.items()
                           if percentage == p and edge == group)
            if selected <= 0:
                raise ValueError(f"{actual}/{p}%/{group}: empty edge sample")
            for target in targets[group]:
                fill, _, _ = baselines[target]
                for r in (1, 2):
                    if order.get((p, group, target, r)) != ["DELETE", "INSERT"]:
                        raise ValueError(f"{actual}/{p}%/{group}/{target}: bad operation order in round {r}")
                    for operation in ("DELETE", "INSERT"):
                        if points[(p, group, target, operation, r)]["events"] != selected:
                            raise ValueError(f"{actual}/{p}%/{group}/{target}: event count mismatch")
                delete = points[(p, group, target, "DELETE", 2)]
                insert = points[(p, group, target, "INSERT", 2)]
                delete_ratio = Decimal(100) * delete["inclusive"] / fill
                insert_ratio = Decimal(100) * insert["inclusive"] / fill
                results.append(dict(
                    index=actual, end_date="", mutation=group, fill_target=target,
                    percentage=p, events=selected, measured_rounds=1,
                    hot_fill_internal_execution_seconds=fmt(fill, 6),
                    hot_fill_internal_execution_sd_seconds="0.0",
                    delete_maintenance_seconds=fmt(delete["inclusive"], 6),
                    delete_maintenance_sd_seconds="0.0",
                    insert_maintenance_seconds=fmt(insert["inclusive"], 6),
                    insert_maintenance_sd_seconds="0.0",
                    delete_maintenance_to_hot_fill_internal_execution_percent=fmt(delete_ratio, 4),
                    insert_maintenance_to_hot_fill_internal_execution_percent=fmt(insert_ratio, 4)))
                samples.append(dict(
                    index=actual, end_date="", mutation=group, fill_target=target,
                    percentage=p, round=2, fill_seconds=str(fill),
                    delete_maintenance_seconds=str(delete["inclusive"]),
                    insert_maintenance_seconds=str(insert["inclusive"])))
    seen = set()
    for p in PERCENTAGES:
        for group in groups:
            for target in targets[group]:
                if target in seen:
                    continue
                seen.add(target)
                fill = baselines[target][0]
                fills.append(dict(index=actual, end_date="", fill_target=target,
                                  fill_threads=FILL_THREADS, fill_seconds=fmt(fill, 6),
                                  fill_samples=1))
    return results, samples, fills


def write_csv(path: Path, rows: list[dict]) -> None:
    if not rows:
        path.write_text("")
        return
    with path.open("w", newline="") as stream:
        writer = csv.DictWriter(stream, fieldnames=list(rows[0]), lineterminator="\n")
        writer.writeheader()
        writer.writerows(rows)


def run(command: list, log: Path, environment: dict[str, str]) -> None:
    with log.open("w") as stream:
        process = subprocess.run(list(map(str, command)), env=environment,
                                 stdout=stream, stderr=subprocess.STDOUT)
    if process.returncode:
        raise ValueError(f"Command exited {process.returncode}; see {log}")


def add_special_definitions(docs: Path, output: Path) -> dict:
    source = docs / "NeuG/queries/index/ldbc-bi"
    target = output / "definitions"
    target.mkdir(parents=True)
    records = {}
    for name in ORDER:
        folder = target / name
        folder.mkdir()
        text = "\n".join((source / relative).read_text() for relative in SPECIAL_FILES[name])
        (folder / "index.cypher").write_text(text)
        records[name] = {
            "original": [str(source / relative) for relative in SPECIAL_FILES[name]],
            "definition_sha256": digest(folder / "index.cypher"),
        }
    return records


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--docs", type=Path, required=True)
    parser.add_argument("--database", type=Path, required=True)
    parser.add_argument("--engine-source", type=Path, help="NeuG source checkout (defaults to the CMake build source)")
    parser.add_argument("--build", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--indexes", nargs="+", choices=ORDER, default=list(ORDER))
    parser.add_argument("--verify-percentage", default="15", choices=PERCENTAGES)
    parser.add_argument("--skip-verify", action="store_true",
                        help="Benchmark only; do not run the independent verifier")
    args = parser.parse_args()
    args.engine_source = engine_source(args.build, args.engine_source)

    docs = args.docs.resolve(strict=True)
    baseline = args.database.resolve(strict=True)
    build = args.build.resolve(strict=True)
    output = args.output.resolve()
    source = args.engine_source
    if output.exists():
        raise ValueError("Use a new output directory")
    if not all((baseline / name).exists() for name in ("checkpoint", "schema", "graph.yaml")):
        raise ValueError("Incomplete baseline database")
    indexes = list(dict.fromkeys(args.indexes))
    for index in indexes:
        if index not in SPECIAL_GROUPS:
            raise ValueError(f"Unknown special index {index}")

    output.parent.mkdir(parents=True, exist_ok=True)
    output.mkdir()
    definitions = add_special_definitions(docs, output)
    definition_root = output / "definitions"
    verifier = build / "tests/inc/bi/verify_bi_all"
    executable = build / "tests/inc/bi/bench_bi_all"
    engine = build / "src/libneug.so"
    for path in (verifier, executable, engine):
        if not path.is_file():
            raise ValueError(f"Missing build artifact {path}")
    engine_hash = digest(engine)
    binary_hashes = {str(path): digest(path) for path in (verifier, executable)}
    baseline_inventory = inventory(baseline)
    save(output / "run.json", dict(
        dataset="BI SF10 supplementary materialized indexes",
        indexes=indexes, special_groups={index: SPECIAL_GROUPS[index] for index in indexes},
        source_database=str(baseline), engine=str(engine), engine_sha256=engine_hash,
        binary_sha256=binary_hashes, docs=str(docs),
        source_commit=subprocess.check_output(
            ["git", "-C", str(source), "rev-parse", "HEAD"], text=True).strip(),
        runner_sha256=digest(Path(__file__)), definitions=definitions,
        percentages=list(PERCENTAGES), warmup_rounds=1, formal_rounds=1,
        verify_percentage=None if args.skip_verify else args.verify_percentage,
        correctness_validated=not args.skip_verify, benchmark_threads=THREADS,
        fill_threads=FILL_THREADS, fill_samples_per_target=1,
        performance_only=True, timing="inclusive maintenance time / FILL internal execution",
        baseline_inventory_sha256=digest_json(baseline_inventory), host_cpus=os.cpu_count()))

    results: list[dict] = []
    samples: list[dict] = []
    fills: list[dict] = []
    failures: dict[str, str] = {}
    for index in indexes:
        if inventory(baseline) != baseline_inventory or digest(engine) != engine_hash:
            raise ValueError("Baseline or engine changed")
        directory = output / index
        directory.mkdir()
        environment = os.environ.copy()
        for key in ("NEUG_INC_MUTATIONS", "NEUG_INC_SKIP_CORRECTNESS", "NEUG_DISABLE_FACTORIZED_TWO_HOP_COUNT"):
            environment.pop(key, None)
        environment.update(NEUG_INC_SESSION="1", NEUG_INC_WRITEBACK_PROFILE="1",
                           NEUG_BI_INDEX_ROOT=str(definition_root),
                           NEUG_DB_TMP_DIR=str(directory), TMPDIR=str(directory),
                           TMP=str(directory), TEMP=str(directory),
                           PYTHONDONTWRITEBYTECODE="1")
        actual = index
        try:
            checked = None
            if not args.skip_verify:
                database = directory / "verify-db"
                try:
                    subprocess.run(["cp", "-a", "--no-preserve=ownership", "--sparse=always",
                                    str(baseline), str(database)], check=True)
                    run([verifier, actual, database, args.verify_percentage],
                        directory / "verify.log", environment)
                    checked = check_verify(directory / "verify.log", actual, SPECIAL_GROUPS[index])
                finally:
                    shutil.rmtree(database, ignore_errors=True)
            database = directory / "bench-db"
            try:
                subprocess.run(["cp", "-a", "--no-preserve=ownership", "--sparse=always",
                                str(baseline), str(database)], check=True)
                environment["NEUG_INC_SKIP_CORRECTNESS"] = "1"
                run([executable, actual, database, ",".join(PERCENTAGES), "2", directory / "bench"],
                    directory / "bench.log", environment)
                current, current_samples, current_fills = parse_bench(
                    directory / "bench.log", actual, SPECIAL_GROUPS[index])
                bench_targets = expected_targets_multi((directory / "bench.log").read_text(errors="replace"))
                if checked is not None and bench_targets != checked:
                    raise ValueError(f"{actual}: verifier/benchmark targets differ")
                save(directory / "result.json", current)
                save(directory / "formal-samples.json", current_samples)
                save(directory / "fill-targets.json", current_fills)
                results.extend(current)
                samples.extend(current_samples)
                fills.extend(current_fills)
                print(f"{index}: {len(current)} rows, {len(current_samples)} samples, "
                      f"{len(current_fills)} FILL targets", flush=True)
            finally:
                shutil.rmtree(database, ignore_errors=True)
        except (OSError, ValueError, subprocess.CalledProcessError) as error:
            failures[index] = str(error)
            save(directory / "error.json", {"error": str(error)})
            print(f"{index}: FAILED {error}", flush=True)
            if failures:
                break
        finally:
            write_csv(output / "results.csv", results)
            write_csv(output / "samples.csv", samples)
            write_csv(output / "fill-times.csv", fills)
            save(output / "failures.json", failures)
        if inventory(baseline) != baseline_inventory or digest(engine) != engine_hash:
            raise ValueError("Baseline or engine changed during index test")
    return 1 if failures else 0


def digest_json(value: object) -> str:
    import hashlib
    return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


if __name__ == "__main__":
    try:
        sys.exit(main())
    except (OSError, ValueError, subprocess.CalledProcessError) as error:
        print("ERROR:", error, file=sys.stderr)
        sys.exit(1)
