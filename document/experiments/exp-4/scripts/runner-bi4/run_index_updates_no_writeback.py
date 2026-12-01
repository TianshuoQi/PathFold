#!/usr/bin/env python3
"""Measure inclusive and writeback-excluded 15% index maintenance on fresh DBs.

One DELETE/INSERT round warms the index, and the second round is the formal
sample.  The engine must emit paired FILL and maintenance writeback timings;
missing or incomplete coverage is an error, never an inferred zero.
"""
from __future__ import annotations

import argparse
from decimal import Decimal, getcontext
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

from run_bi_all_updates import prepare_definitions, sample_parameters
from run_hetionet_all_updates import ALIASES, GROUPS as HET_GROUPS

getcontext().prec = 50

BI_GROUPS = {
    "bi2": ("HASTAG_COMMENT", "HASTAG_POST"),
    "bi3": ("ISLOCATEDIN", "ISPARTOF", "REPLYOF_COMMENT_COMMENT", "REPLYOF_COMMENT_POST"),
    "bi4": ("HASMEMBER_FORUM_PERSON", "ISLOCATEDIN", "ISPARTOF",
            "CONTAINEROF_FORUM_POST", "REPLYOF_COMMENT_COMMENT",
            "REPLYOF_COMMENT_POST", "HASCREATOR_COMMENT", "HASCREATOR_POST"),
    "bi5": ("LIKES_PERSON_COMMENT", "LIKES_PERSON_POST", "REPLYOF_COMMENT_COMMENT", "REPLYOF_COMMENT_POST"),
    "bi6": ("LIKES_POST", "LIKES_COMMENT", "HASCREATOR_POST", "HASCREATOR_COMMENT"),
    "bi8": ("HASCREATOR_COMMENT", "HASCREATOR_POST", "HASTAG_COMMENT", "HASTAG_POST"),
    "bi9": ("REPLYOF_COMMENT_COMMENT", "REPLYOF_COMMENT_POST"),
    "bi10": ("ISLOCATEDIN_PERSON_PLACE", "ISPARTOF_PLACE_PLACE"),
    "bi11": ("ISLOCATEDIN_PERSON_PLACE", "ISPARTOF_PLACE_PLACE"),
    "bi12": ("HASCREATOR_COMMENT", "HASCREATOR_POST", "REPLYOF_COMMENT", "REPLYOF_POST"),
    "bi13": ("HASCREATOR_POST", "HASCREATOR_COMMENT"),
    "bi14": ("HASCREATOR_COMMENT_PERSON", "HASCREATOR_POST_PERSON", "REPLYOF_COMMENT_COMMENT",
             "REPLYOF_COMMENT_POST", "LIKES_PERSON_COMMENT", "LIKES_PERSON_POST", "KNOWS"),
    "bi15": ("KNOWS_PERSON_PERSON", "HASCREATOR_COMMENT", "HASCREATOR_POST", "REPLYOF_COMMENT",
             "REPLYOF_POST", "CONTAINEROF_FORUM_POST"),
    "bi16": ("HASCREATOR_COMMENT", "HASCREATOR_POST", "HASTAG_COMMENT", "HASTAG_POST"),
    "bi19": ("KNOWS_PERSON_PERSON", "HASCREATOR_COMMENT", "HASCREATOR_POST", "REPLYOF_COMMENT", "REPLYOF_POST"),
    "bi20": ("KNOWS_PERSON_PERSON", "STUDYAT_PERSON_ORGANISATION"),
}
assert len(BI_GROUPS) == 16 and sum(map(len, BI_GROUPS.values())) == 62
assert len(HET_GROUPS) == 23 and sum(map(len, HET_GROUPS.values())) == 34

MUTATION = re.compile(r"^  Mutation: (\S+)$")
TARGETS = re.compile(r"^    FILL target\(s\): (.+)$")
ROUND = re.compile(r"^    round (\d+)(?: \(warmup\))?$")
RESTORED = re.compile(r"^ROUND_RESTORED group=(\S+) round=(\d+) equal=1$")
PREFIX = re.compile(r"^SAMPLE_PREFIX group=(\S+) variant=(\d+) percentage=15 "
                    r"population=(\d+) selected=(\d+) original_population=1$")
NUMERIC = ("seconds", "callback_seconds", "source_seconds", "writeback_seconds", "compute_seconds")


def digest(path: Path) -> str:
    value = hashlib.sha256()
    with path.open("rb") as stream:
        for block in iter(lambda: stream.read(1024 * 1024), b""):
            value.update(block)
    return value.hexdigest()


def inventory(folder: Path) -> dict[str, tuple[int, int]]:
    return {str(path.relative_to(folder)): (path.stat().st_size, path.stat().st_mtime_ns)
            for path in folder.rglob("*") if path.is_file()}


def save(path: Path, value: object) -> None:
    temporary = path.with_suffix(path.suffix + ".tmp")
    temporary.write_text(json.dumps(value, indent=2, ensure_ascii=False) + "\n")
    temporary.replace(path)


def fields(line: str) -> dict[str, str]:
    return dict(part.split("=", 1) for part in line.split() if "=" in part)


def number(record: dict[str, str], key: str, context: str) -> Decimal:
    if key not in record:
        raise ValueError(f"{context}: missing {key}")
    try:
        value = Decimal(record[key])
    except Exception as error:
        raise ValueError(f"{context}: invalid {key}={record[key]}") from error
    if not value.is_finite() or value < 0:
        raise ValueError(f"{context}: nonfinite or negative {key}={value}")
    return value


def paired(inclusive: Decimal, writeback: Decimal, compute: Decimal, context: str) -> None:
    # Native logs have finite decimal precision; tolerate only their rounding.
    tolerance = max(Decimal("0.00000001"), inclusive * Decimal("0.000001"))
    if writeback > inclusive + tolerance or abs(inclusive - writeback - compute) > tolerance:
        raise ValueError(f"{context}: inconsistent inclusive/writeback/compute timings")


def expected_targets(text: str, expected_groups: tuple[str, ...]) -> dict[str, tuple[str, ...]]:
    result = {}
    current = None
    for line in text.splitlines():
        match = MUTATION.match(line)
        if match:
            current = match[1]
        match = TARGETS.match(line)
        if match and current:
            if current in result:
                raise ValueError(f"Repeated FILL target list for {current}")
            result[current] = tuple(part.strip() for part in match[1].split(", "))
    if tuple(result) != expected_groups or any(not value or any(not target for target in value)
                                                for value in result.values()):
        raise ValueError(f"Missing or unexpected edge groups/FILL targets: {tuple(result)}")
    return result


def check_verify(path: Path, actual: str, expected_groups: tuple[str, ...]) -> dict[str, tuple[str, ...]]:
    text = path.read_text(errors="replace")
    targets = expected_targets(text, expected_groups)
    if len(re.findall(r"^  RESULT: PASS$", text, re.M)) != len(expected_groups):
        raise ValueError(f"{actual}: correctness verification incomplete")
    marker = f"Correctness summary for {actual}: {len(expected_groups)}/{len(expected_groups)} mutation groups passed"
    if marker not in text or "RESULT: FAIL" in text:
        raise ValueError(f"{actual}: correctness verification failed")
    return targets


def parse_bench(path: Path, actual: str, expected_groups: tuple[str, ...],
                verify_targets: dict[str, tuple[str, ...]], limit: Decimal) -> tuple[list[dict], list[dict]]:
    text = path.read_text(errors="replace")
    lines = text.splitlines()
    for marker in (f"BENCHMARK_POINT_END index={actual} percentage=15 ok=1 base_restoration_checked=1",
                   f"BENCHMARK_INDEX_CLEANUP index={actual} ok=1",
                   f"BENCHMARK_DB_CLOSE index={actual} closes=1 ok=1"):
        if lines.count(marker) != 1:
            raise ValueError(f"{actual}: missing benchmark marker {marker}")
    if re.search(r"RESULT: FAIL|equal=0|registered=0|mismatches=[1-9]", text):
        raise ValueError(f"{actual}: benchmark correctness failure")
    targets = expected_targets(text, expected_groups)
    if targets != verify_targets:
        raise ValueError(f"{actual}: verification/benchmark target lists differ")
    baselines: dict[str, tuple[Decimal, Decimal, Decimal]] = {}
    sampled: dict[tuple[str, int], int] = {}
    points: dict[tuple[str, str, str, int], dict] = {}
    order: dict[tuple[str, str, int], list[str]] = {}
    restored: set[tuple[str, int]] = set()
    rounds: dict[str, list[tuple[int, bool]]] = {}
    group = None
    round_no = None
    for line in lines:
        match = MUTATION.match(line)
        if match:
            group, round_no = match[1], None
        match = ROUND.match(line)
        if match:
            if group not in targets:
                raise ValueError(f"{actual}: round outside a mutation group")
            round_no = int(match[1])
            rounds.setdefault(group, []).append((round_no, line.endswith("(warmup)")))
        match = PREFIX.match(line)
        if match:
            edge, variant, population, selected = match.groups()
            population, selected = int(population), int(selected)
            expected = min(population, max(1, population * 15 // 100)) if population else 0
            key = (edge, int(variant))
            if edge not in targets or key in sampled or selected != expected:
                raise ValueError(f"{actual}: invalid 15% physical-edge sample {key}")
            sampled[key] = selected
        if line.startswith("SESSION_FILL_BASELINE "):
            data = fields(line)
            target = data.get("target")
            if target in baselines or target is None or data.get("samples") != "1" or data.get("coverage") != "1":
                raise ValueError(f"{actual}: incomplete/duplicate FILL writeback timing for {target}")
            inclusive = number(data, "seconds", target)
            writeback = number(data, "writeback_seconds", target)
            compute = number(data, "compute_seconds", target)
            paired(inclusive, writeback, compute, f"{actual}/{target} FILL")
            if inclusive <= 0 or compute <= 0:
                raise ValueError(f"{actual}/{target}: FILL needs positive inclusive and compute times")
            baselines[target] = inclusive, writeback, compute
        if line.startswith(("PATH ", "MAINTENANCE ")):
            data = fields(line)
            if group not in targets or round_no not in (1, 2):
                raise ValueError(f"{actual}: maintenance path outside the two measured rounds")
            target, mutation, operation = data.get("target"), data.get("mutation"), data.get("operation")
            if mutation != group or target not in targets[group] or operation not in ("DELETE", "INSERT") or data.get("coverage") != "1":
                raise ValueError(f"{actual}: invalid/incomplete maintenance path {line}")
            if int(data.get("callbacks", "0")) <= 0:
                raise ValueError(f"{actual}: no maintenance callback for {group}/{target}")
            callback = number(data, "callback_seconds", f"{group}/{target}/{operation}")
            source = number(data, "source_seconds", f"{group}/{target}/{operation}")
            inclusive = callback + source
            writeback = number(data, "writeback_seconds", f"{group}/{target}/{operation}")
            compute = number(data, "compute_seconds", f"{group}/{target}/{operation}")
            paired(inclusive, writeback, compute, f"{actual}/{group}/{target}/{operation}")
            key = group, target, operation, round_no
            if key in points:
                raise ValueError(f"{actual}: duplicate maintenance point {key}")
            points[key] = dict(index=actual, edge=group, target=target, operation=operation,
                               round=round_no, events=int(data.get("events", "-1")),
                               callbacks=int(data["callbacks"]), callback_seconds=str(callback),
                               source_seconds=str(source), inclusive_seconds=str(inclusive),
                               writeback_seconds=str(writeback), compute_seconds=str(compute))
            order.setdefault((group, target, round_no), []).append(operation)
        match = RESTORED.match(line)
        if match:
            key = match[1], int(match[2])
            if key in restored:
                raise ValueError(f"{actual}: duplicate round restoration {key}")
            restored.add(key)
    if set(baselines) != {target for values in targets.values() for target in values}:
        raise ValueError(f"{actual}: incomplete session FILL baselines")
    if {edge for edge, _ in sampled} != set(expected_groups):
        raise ValueError(f"{actual}: missing edge sample")
    for edge in expected_groups:
        variants = sorted(variant for name, variant in sampled if name == edge)
        # These BI and Hetionet specs split physical edge tables into separate
        # mutation groups, so every selected group has exactly one variant.
        if variants != [0]:
            raise ValueError(f"{actual}/{edge}: expected the one physical-edge variant")
    if rounds != {edge: [(1, True), (2, False)] for edge in expected_groups}:
        raise ValueError(f"{actual}: expected exactly one warmup and one formal round per edge group")
    if restored != {(edge, round_no) for edge in expected_groups for round_no in (1, 2)}:
        raise ValueError(f"{actual}: incomplete two-round base restoration")
    formal = []
    results = []
    for edge in expected_groups:
        selected = sum(value for (name, _), value in sampled.items() if name == edge)
        if selected <= 0:
            raise ValueError(f"{actual}/{edge}: empty edge sample")
        for target in targets[edge]:
            for round_no in (1, 2):
                if order.get((edge, target, round_no)) != ["DELETE", "INSERT"]:
                    raise ValueError(f"{actual}/{edge}/{target}: expected DELETE then INSERT in round {round_no}")
                for operation in ("DELETE", "INSERT"):
                    if points[edge, target, operation, round_no]["events"] != selected:
                        raise ValueError(f"{actual}/{edge}/{target}: sampled event count differs")
            fill, fill_writeback, fill_compute = baselines[target]
            for operation in ("DELETE", "INSERT"):
                point = points[edge, target, operation, 2]
                formal.append(point)
                inclusive = Decimal(point["inclusive_seconds"])
                writeback = Decimal(point["writeback_seconds"])
                compute = Decimal(point["compute_seconds"])
                inclusive_ratio = Decimal(100) * inclusive / fill
                compute_ratio = Decimal(100) * compute / fill_compute
                results.append(dict(index=actual, edge=edge, target=target, operation=operation,
                                    percentage=15, sampled_edges=selected, formal_round=2,
                                    fill_seconds=str(fill), fill_writeback_seconds=str(fill_writeback),
                                    fill_compute_seconds=str(fill_compute),
                                    maintenance_seconds=str(inclusive),
                                    maintenance_writeback_seconds=str(writeback),
                                    maintenance_compute_seconds=str(compute),
                                    inclusive_ratio_percent=str(inclusive_ratio),
                                    no_writeback_ratio_percent=str(compute_ratio),
                                    inclusive_within_reference_limit=inclusive_ratio <= limit,
                                    no_writeback_within_reference_limit=compute_ratio <= limit))
    return results, formal


def run(command: list[Path | str], log: Path, environment: dict[str, str]) -> None:
    with log.open("w") as stream:
        process = subprocess.run(list(map(str, command)), env=environment,
                                 stdout=stream, stderr=subprocess.STDOUT)
    if process.returncode:
        raise ValueError(f"Command exited {process.returncode}; see {log}")


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--workload", required=True, choices=("hetionet", "bi-sf1", "bi-sf10"))
    parser.add_argument("--docs", type=Path, help="Experiment docs checkout, required for BI definitions")
    parser.add_argument("--database", type=Path, required=True, help="Clean offline baseline")
    parser.add_argument("--engine-source", type=Path, help="NeuG source checkout (defaults to the CMake build source)")
    parser.add_argument("--build", type=Path, required=True, help="NeuG Release build")
    parser.add_argument("--output", type=Path, required=True, help="New result directory outside both repositories")
    parser.add_argument("--indexes", nargs="+", help="Optional subset of independent indexes")
    parser.add_argument("--limit", type=Decimal, default=Decimal(30),
                        help="Reference percentage; a single formal sample is not an acceptance gate")
    parser.add_argument("--scan", action="store_true", help="Continue collecting failures")
    args = parser.parse_args()
    args.engine_source = engine_source(args.build, args.engine_source)
    groups = HET_GROUPS if args.workload == "hetionet" else BI_GROUPS
    indexes = list(dict.fromkeys(args.indexes or groups))
    if not indexes or any(index not in groups for index in indexes) or args.limit <= 0:
        parser.error("Indexes must belong to the independent workload set and limit must be positive")
    if args.workload.startswith("bi-") and args.docs is None:
        parser.error("--docs is required for BI parameterized definitions")
    source = args.engine_source
    baseline = args.database.resolve(strict=True)
    build = args.build.resolve(strict=True)
    output = args.output.resolve()
    docs = args.docs.resolve(strict=True) if args.docs else None
    if (output.exists() or output == baseline or baseline in output.parents or
            output == source or source in output.parents or
            (docs is not None and (output == docs or docs in output.parents))):
        raise ValueError("Use a new output directory outside the database and repositories")
    if not all((baseline / name).exists() for name in ("checkpoint", "wal", "schema", "graph.yaml")):
        raise ValueError("Incomplete baseline database")
    engine = build / "src/libneug.so"
    engine_hash = digest(engine)
    if args.workload == "hetionet":
        definition_root = source / "tests/inc/index/hetionet"
        for alias, canonical in ALIASES.items():
            if digest(definition_root / alias / "index.cypher") != digest(definition_root / canonical / "index.cypher"):
                raise ValueError(f"Hetionet alias changed: {alias}")
        definitions = {index: {"definition_sha256": digest(definition_root / index / "index.cypher")}
                       for index in indexes}
        verifier = build / "tests/inc/hetionet/verify_hetionet"
        executables = {index: build / "tests/inc/hetionet" / index / f"bench_hetionet_{index}"
                       for index in indexes}
        parameters = {}
    else:
        scale = args.workload.split("-", 1)[1]
        parameters = sample_parameters(docs, scale)
        output.mkdir(parents=True)
        definitions = prepare_definitions(docs, output, parameters, indexes)
        definition_root = output / "definitions"
        verifier = build / "tests/inc/bi/verify_bi_all"
        executables = {index: build / "tests/inc/bi/bench_bi_all" for index in indexes}
    if not verifier.is_file() or any(not path.is_file() for path in executables.values()):
        raise ValueError("Build verifier and benchmark executables before running")
    baseline_inventory = inventory(baseline)
    if args.workload == "hetionet":
        output.mkdir(parents=True)
    save(output / "run.json", dict(workload=args.workload, source_database=str(baseline),
         baseline_inventory=baseline_inventory, engine=str(engine), engine_sha256=engine_hash,
         source_commit=subprocess.check_output(["git", "-C", str(source), "rev-parse", "HEAD"], text=True).strip(),
         docs_commit=subprocess.check_output(["git", "-C", str(docs), "rev-parse", "HEAD"], text=True).strip()
             if docs is not None else None,
         bi_spec_sha256=digest(source / "tests/inc/framework/workloads/bi/index_specs.cpp")
             if args.workload.startswith("bi-") else None,
         runner_sha256=digest(Path(__file__)), definitions=definitions, percentage=15,
         rounds=2, warmup_round=1, formal_rounds=[2], limit_percent=str(args.limit),
         limit_is_acceptance_gate=False,
         indexes=indexes, expected_edge_groups=sum(len(groups[index]) for index in indexes)))
    results: list[dict] = []
    samples: list[dict] = []
    failures: dict[str, str] = {}
    for index in indexes:
        if inventory(baseline) != baseline_inventory or digest(engine) != engine_hash:
            raise ValueError("Baseline or engine changed between indexes")
        if digest(definition_root / index / "index.cypher") != definitions[index]["definition_sha256"]:
            raise ValueError(f"Definition changed between indexes: {index}")
        directory = output / index
        directory.mkdir()
        environment = os.environ.copy()
        for key in ("NEUG_INC_MUTATIONS", "NEUG_INC_SKIP_CORRECTNESS", "NEUG_DISABLE_FACTORIZED_TWO_HOP_COUNT"):
            environment.pop(key, None)
        environment.update(NEUG_INC_SESSION="1", NEUG_INC_WRITEBACK_PROFILE="1",
                           NEUG_BI_INDEX_ROOT=str(definition_root),
                           NEUG_DB_TMP_DIR=str(directory), TMPDIR=str(directory), TMP=str(directory),
                           TEMP=str(directory), PYTHONDONTWRITEBYTECODE="1")
        if index == "bi13":
            environment["NEUG_BI13_END_DATE"] = parameters[index]["endDate:DATE"]
        actual = ("hetionet_" + index if args.workload == "hetionet" else
                  "bi14a" if index == "bi14" else index)
        try:
            checked_targets = None
            for stage in ("verify", "bench"):
                database = directory / (stage + "-db")
                try:
                    subprocess.run(["cp", "-a", "--no-preserve=ownership", "--sparse=always",
                                    str(baseline), str(database)], check=True)
                    if stage == "verify":
                        run([verifier, actual, database, "15"], directory / "verify.log", environment)
                        checked_targets = check_verify(directory / "verify.log", actual, groups[index])
                    else:
                        environment["NEUG_INC_SKIP_CORRECTNESS"] = "1"
                        bench_command = ([executables[index], database, "15", "2", directory / "raw.log"]
                                         if args.workload == "hetionet" else
                                         [executables[index], actual, database, "15", "2", directory / "raw.log"])
                        run(bench_command,
                            directory / "bench.log", environment)
                        current, formal = parse_bench(directory / "bench.log", actual, groups[index],
                                                      checked_targets, args.limit)
                        save(directory / "result.json", current)
                        save(directory / "formal-samples.json", formal)
                        results.extend(current)
                        samples.extend(formal)
                        print(f"{index}: {len(current)} points, max inclusive "
                              f"{max(Decimal(row['inclusive_ratio_percent']) for row in current):.3f}%, "
                              f"max no-writeback {max(Decimal(row['no_writeback_ratio_percent']) for row in current):.3f}%",
                              flush=True)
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
        finally:
            save(output / "results.json", results)
            save(output / "formal-samples.json", samples)
            save(output / "failures.json", failures)
        if inventory(baseline) != baseline_inventory or digest(engine) != engine_hash:
            raise ValueError("Baseline or engine changed during index test")
        if digest(definition_root / index / "index.cypher") != definitions[index]["definition_sha256"]:
            raise ValueError(f"Definition changed during index test: {index}")
    return 1 if failures else 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except (OSError, ValueError, subprocess.CalledProcessError) as error:
        print("ERROR:", error, file=sys.stderr)
        sys.exit(1)
