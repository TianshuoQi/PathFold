#!/usr/bin/env python3
"""Exp-4 index maintenance, single-threaded, with repeated construction and validation.

Based on run_index_updates_no_writeback.py (same definitions, parsing and copies), with:
* every percentage of --percentages (default 1,5,10,15) in one session per index,
  1 warmup + (--rounds - 1) timed DELETE/INSERT rounds per percentage and update group;
* one engine thread, every maintenance pool capped at one thread, and the process pinned
  to one CPU core (taskset), for both construction and maintenance;
* the index built --fill-repeats times (drop + FILL) before the updates; the mean of the
  timed FILL statements is the denominator, and each build is recorded;
* the time of writing index entries back to storage excluded on both sides
  (NEUG_INC_WRITEBACK_PROFILE compute times), the inclusive times kept as well;
* validation in the timed configuration: verify_* (FILL->DELETE vs DELETE->FILL, re-insert)
  at every percentage on its own copy, plus a final check that the index maintained
  through all rounds equals a fresh build of the restored graph;
* a strict maintenance-path check: any legacy batch or full source refresh fails the point;
* update samples seeded by the update group's name.
An index's result at p% is the mean over its (update group, FILL target) points.
"""
from __future__ import annotations

import argparse
import csv
from decimal import Decimal, getcontext
import json
import os
from pathlib import Path
import re
import shutil
import statistics
import subprocess
import sys

sys.path.insert(0, str(Path(__file__).resolve().parent))
from run_bi_all_updates import INDEXES as BI_INDEXES, prepare_definitions, sample_parameters  # noqa: E402
from run_hetionet_all_updates import ALIASES, GROUPS as HET_GROUPS  # noqa: E402
from run_index_updates_no_writeback import (BI_GROUPS, digest, inventory, save, fields,  # noqa: E402
                                            number, paired, check_verify)

getcontext().prec = 50
# bi4 is BI4_FORUM_COUNTRY_MEMBERS alone (bi4/index.cypher), as in the published Exp-4
# (experiment package); its message count is the separate bi4m. The
# no-writeback runner later widened bi4 to BI3 + both BI4 files; this runner keeps the split.
SOUND_BI4_GROUPS = ("HASMEMBER_FORUM_PERSON", "ISLOCATEDIN", "ISPARTOF")
# Exp-1 indexes added to the experiment package after the original Exp-4 specs (index_specs.cpp).
NEW_BI_GROUPS = {
    "bi4m": ("CONTAINEROF_FORUM_POST", "REPLYOF_COMMENT", "REPLYOF_POST", "HASCREATOR_COMMENT", "HASCREATOR_POST"),
    "bi9p": ("HASCREATOR_POST",),
    "bi11s": ("KNOWS_PERSON_PERSON", "ISLOCATEDIN_PERSON_PLACE", "ISPARTOF_PLACE_PLACE"),
    "bi17f": ("REPLYOF_COMMENT", "REPLYOF_POST", "CONTAINEROF_FORUM_POST"),
}
NEW_BI_FILES = {"bi4m": ("bi4/message-count.cypher",), "bi9p": ("bi9/post-creator.cypher",),
                "bi11s": ("bi11/same-country-knows.cypher",), "bi17f": ("bi17/root-forum.cypher",)}
MUTATION = re.compile(r"^  Mutation: (\S+)$")
ROUND = re.compile(r"^    round (\d+)(?: \(warmup\))?$")
RESTORED = re.compile(r"^ROUND_RESTORED group=(\S+) round=(\d+) equal=1$")
POINT_BEGIN = re.compile(r"^BENCHMARK_POINT_BEGIN index=(\S+) percentage=([0-9.]+) ")
PREFIX = re.compile(r"^SAMPLE_PREFIX group=(\S+) variant=(\d+) percentage=([0-9.]+) "
                    r"population=(\d+) selected=(\d+) original_population=1$")
PATH_COUNTERS = ("anchored_degree", "factorized_two_hop", "carrier_count_delta", "carrier_count_recompute",
                 "recursive_distinct", "anchored_aggregate", "anchored_derivation", "affected_anchor_recompute",
                 "target_edge_initialize", "target_edge_remove", "source_refreshes", "unique_walk")


def pct_token(value: str) -> str:
    # As the C++ driver prints a double percentage: 1, 5, 10, 15, 0.5 (never 1E+1).
    return format(Decimal(value).normalize(), "f")


def parse_session(path: Path, actual: str, expected_groups, verify_targets, percentages, rounds, repeats,
                  allow_legacy=False):
    text = path.read_text(errors="replace")
    lines = text.splitlines()
    must = [f"BENCHMARK_THREADS engine=1 maintenance_cap=1 fill_repeats={repeats}",
            f"BENCHMARK_INDEX_CLEANUP index={actual} ok=1", f"BENCHMARK_DB_CLOSE index={actual} closes=1 ok=1"]
    must += [f"BENCHMARK_POINT_END index={actual} percentage={p} ok=1 base_restoration_checked=1" for p in percentages]
    for marker in must:
        if lines.count(marker) != 1:
            raise ValueError(f"{actual}: missing marker {marker}")
    final = [l for l in lines if l.startswith(f"SESSION_FINAL_REBUILD index={actual} ")]
    if len(final) != 1 or not final[0].endswith(" equal=1"):
        raise ValueError(f"{actual}: maintained index differs from a fresh build: {final}")
    if re.search(r"RESULT: FAIL|equal=0|registered=0|mismatches=[1-9]", text):
        raise ValueError(f"{actual}: correctness failure in the benchmark session")
    runs: dict[str, list[tuple[Decimal, Decimal, Decimal]]] = {}
    baselines: dict[str, tuple[Decimal, Decimal, Decimal]] = {}
    sampled, points, restored, seen_rounds, path_info = {}, {}, set(), {}, {}
    pct = group = round_no = None
    group_targets: dict[str, tuple[str, ...]] = {}
    for line in lines:
        m = POINT_BEGIN.match(line)
        if m:
            pct, group, round_no = pct_token(m[2]), None, None
        m = MUTATION.match(line)
        if m:
            group, round_no = m[1], None
        if line.startswith("    FILL target(s): ") and group:
            value = tuple(part.strip() for part in line.split(": ", 1)[1].split(", "))
            if group_targets.setdefault(group, value) != value:
                raise ValueError(f"{actual}/{group}: FILL targets differ between percentages")
        m = ROUND.match(line)
        if m:
            round_no = int(m[1])
            seen_rounds.setdefault((pct, group), []).append((round_no, line.endswith("(warmup)")))
        m = PREFIX.match(line)
        if m:
            edge, variant, p, population, selected = m.groups()
            population, selected = int(population), int(selected)
            expected = min(population, max(1, int(population * Decimal(p) / 100))) if population else 0
            key = (pct_token(p), edge, int(variant))
            if key in sampled or selected != expected:
                raise ValueError(f"{actual}: invalid sample {key} selected={selected} expected={expected}")
            sampled[key] = selected
        if line.startswith("SESSION_FILL_RUN "):
            d = fields(line)
            inclusive, writeback, compute = (number(d, k, d["target"]) for k in ("seconds", "writeback_seconds", "compute_seconds"))
            paired(inclusive, writeback, compute, f"{actual}/{d['target']} FILL run {d['run']}")
            runs.setdefault(d["target"], []).append((inclusive, writeback, compute))
        if line.startswith("SESSION_FILL_BASELINE "):
            d = fields(line)
            if d.get("samples") != str(repeats) or d.get("coverage") != "1" or d["target"] in baselines:
                raise ValueError(f"{actual}: incomplete FILL baseline {line}")
            baselines[d["target"]] = tuple(number(d, k, d["target"]) for k in ("seconds", "writeback_seconds", "compute_seconds"))
        if line.startswith(("PATH ", "MAINTENANCE ")):
            d = fields(line)
            target, operation = d.get("target"), d.get("operation")
            if d.get("mutation") != group or operation not in ("DELETE", "INSERT") or d.get("coverage") != "1":
                raise ValueError(f"{actual}: invalid/incomplete maintenance line {line}")
            if int(d.get("callbacks", "0")) <= 0:
                raise ValueError(f"{actual}: no callback for {group}/{target}")
            if int(d.get("source_full", "0")) or (int(d.get("legacy", "0")) and not allow_legacy):
                raise ValueError(f"{actual}: legacy or full-recompute fallback in {line}")
            callback = number(d, "callback_seconds", line)
            source = number(d, "source_seconds", line)
            writeback = number(d, "writeback_seconds", line)
            compute = number(d, "compute_seconds", line)
            paired(callback + source, writeback, compute, f"{actual}/{group}/{target}/{operation}")
            key = (pct, group, target, operation, round_no)
            if key in points:
                raise ValueError(f"{actual}: duplicate point {key}")
            points[key] = dict(events=int(d.get("events", "-1")), inclusive=callback + source,
                               writeback=writeback, compute=compute)
            info = path_info.setdefault((group, target, operation), {"counted": "legacy" in d, "paths": set()})
            info["paths"].update(c for c in PATH_COUNTERS + ("legacy",) if int(d.get(c, "0")) > 0)
        m = RESTORED.match(line)
        if m:
            restored.add((pct, m[1], int(m[2])))
    if tuple(group_targets) != tuple(expected_groups) or any(group_targets[g] != verify_targets[g] for g in expected_groups):
        raise ValueError(f"{actual}: update groups/FILL targets differ from validation: {group_targets}")
    all_targets = {t for v in group_targets.values() for t in v}
    if set(baselines) != all_targets or any(len(runs.get(t, [])) != repeats for t in all_targets):
        raise ValueError(f"{actual}: FILL baselines/runs incomplete")
    expected_rounds = [(1, True)] + [(r, False) for r in range(2, rounds + 1)]
    results, fills = [], []
    for target in sorted(all_targets):
        values = [float(c) for _, _, c in runs[target]]
        fills.append(dict(index=actual, target=target, runs=len(values),
                          fill_seconds=str(baselines[target][0]), fill_writeback_seconds=str(baselines[target][1]),
                          fill_compute_seconds=str(baselines[target][2]),
                          fill_compute_runs=";".join(str(c) for _, _, c in runs[target]),
                          fill_compute_sd=str(statistics.stdev(values)) if len(values) > 1 else "0"))
    for p in percentages:
        p = pct_token(p)
        for edge in expected_groups:
            if seen_rounds.get((p, edge)) != expected_rounds:
                raise ValueError(f"{actual}/{p}%/{edge}: rounds {seen_rounds.get((p, edge))}")
            if {(p, edge, r) for r in range(1, rounds + 1)} - restored:
                raise ValueError(f"{actual}/{p}%/{edge}: base graph not restored after every round")
            selected = sum(v for (q, e, _), v in sampled.items() if q == p and e == edge)
            if selected <= 0:
                raise ValueError(f"{actual}/{p}%/{edge}: empty sample")
            for target in group_targets[edge]:
                fill, fill_writeback, fill_compute = baselines[target]
                for operation in ("DELETE", "INSERT"):
                    formal = [points[(p, edge, target, operation, r)] for r in range(2, rounds + 1)]
                    if any(x["events"] != selected for x in formal):
                        raise ValueError(f"{actual}/{p}%/{edge}/{target}: event count differs from the sample")
                    compute = [x["compute"] for x in formal]
                    inclusive = [x["inclusive"] for x in formal]
                    mean_compute = sum(compute) / len(compute)
                    mean_inclusive = sum(inclusive) / len(inclusive)
                    info = path_info[(edge, target, operation)]
                    results.append(dict(
                        index=actual, percentage=p, edge=edge, target=target, operation=operation,
                        sampled_edges=selected, formal_rounds=len(formal),
                        fill_compute_seconds=str(fill_compute), fill_seconds=str(fill),
                        maintenance_compute_seconds=str(mean_compute),
                        maintenance_compute_sd=str(statistics.stdev([float(c) for c in compute])),
                        maintenance_seconds=str(mean_inclusive),
                        compute_ratio_percent=str(Decimal(100) * mean_compute / fill_compute),
                        inclusive_ratio_percent=str(Decimal(100) * mean_inclusive / fill),
                        paths="+".join(sorted(info["paths"])) or "none",
                        path_counters_printed=info["counted"]))
    return results, fills


def run(command, log: Path, environment) -> None:
    with log.open("w") as stream:
        process = subprocess.run(list(map(str, command)), env=environment, stdout=stream, stderr=subprocess.STDOUT)
    if process.returncode:
        raise ValueError(f"Command exited {process.returncode}; see {log}")


def write_csv(path: Path, rows) -> None:
    if rows:
        with path.open("w", newline="") as stream:
            writer = csv.DictWriter(stream, fieldnames=list(rows[0]), lineterminator="\n")
            writer.writeheader(); writer.writerows(rows)


def summarize(results):
    groups = {}
    for row in results:
        groups.setdefault((row["index"], row["percentage"], row["operation"]), []).append(Decimal(row["compute_ratio_percent"]))
    return [dict(index=i, percentage=p, operation=o, points=len(v), mean_compute_ratio_percent=str(sum(v) / len(v)),
                 max_compute_ratio_percent=str(max(v)))
            for (i, p, o), v in sorted(groups.items(), key=lambda x: (x[0][0], float(x[0][1]), x[0][2]))]


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--workload", required=True, choices=("hetionet", "bi-sf1", "bi-sf10"))
    ap.add_argument("--docs", type=Path)
    ap.add_argument("--database", type=Path, required=True)
    ap.add_argument("--build", type=Path, required=True)
    ap.add_argument("--output", type=Path, required=True)
    ap.add_argument("--indexes", nargs="+")
    ap.add_argument("--percentages", default="1,5,10,15")
    ap.add_argument("--rounds", type=int, default=4, help="1 warmup + rounds-1 timed")
    ap.add_argument("--fill-repeats", type=int, default=3)
    ap.add_argument("--core", default="23", help="CPU core for taskset")
    ap.add_argument("--scan", action="store_true", help="continue after a failing index")
    ap.add_argument("--allow-legacy", nargs="*", default=[],
                    help="indexes whose legacy maintenance path is recorded (tagged legacy) instead of failing")
    a = ap.parse_args()
    groups = HET_GROUPS if a.workload == "hetionet" else {**BI_GROUPS, "bi4": SOUND_BI4_GROUPS, **NEW_BI_GROUPS}
    indexes = list(dict.fromkeys(a.indexes or groups))
    percentages = [pct_token(p) for p in a.percentages.split(",")]
    if any(i not in groups for i in indexes) or a.rounds < 3 or a.fill_repeats < 1:
        ap.error("unknown index, or fewer than 2 timed rounds")
    source = Path(__file__).resolve().parents[4]
    baseline, build, output = a.database.resolve(strict=True), a.build.resolve(strict=True), a.output.resolve()
    if output.exists():
        raise ValueError("Use a new output directory")
    engine = build / "src/libneug.so"
    engine_hash = digest(engine)
    if a.workload == "hetionet":
        root = source / "tests/inc/index/hetionet"
        for alias, canonical in ALIASES.items():
            if digest(root / alias / "index.cypher") != digest(root / canonical / "index.cypher"):
                raise ValueError(f"Hetionet alias changed: {alias}")
        output.mkdir(parents=True)
        definitions = {i: {"definition_sha256": digest(root / i / "index.cypher")} for i in indexes}
        definition_root, parameters = root, {}
        verifier = build / "tests/inc/hetionet/verify_hetionet"
        bench = {i: build / "tests/inc/hetionet" / i / f"bench_hetionet_{i}" for i in indexes}
    else:
        parameters = sample_parameters(a.docs.resolve(strict=True), a.workload.split("-", 1)[1])
        output.mkdir(parents=True)
        definitions = prepare_definitions(a.docs.resolve(strict=True), output, parameters,
                                          [i for i in BI_INDEXES if i != "bi4"])
        definition_root = output / "definitions"
        source_defs = a.docs.resolve(strict=True) / "NeuG/queries/index/ldbc-bi"
        (definition_root / "bi4").mkdir()
        shutil.copy2(source_defs / "bi4/index.cypher", definition_root / "bi4/index.cypher")
        definitions["bi4"] = {"original": str(source_defs / "bi4"),
                              "definition_sha256": digest(definition_root / "bi4/index.cypher"),
                              "parameters": parameters.get("bi4")}
        bi3 = (source_defs / "bi3/index.cypher").read_text()
        root_post = bi3[bi3.index("DROP TABLE IF EXISTS ROOT_POST"):]  # the ROOT_POST part of BI3's file
        for name, files in NEW_BI_FILES.items():
            folder = definition_root / name
            folder.mkdir()
            text = "\n".join((source_defs / f).read_text() for f in files)
            if name == "bi4m":  # BI4_MESSAGE_COUNT reads ROOT_POST; build it first (untimed)
                text = "// ROOT_POST from bi3/index.cypher (dependency, not timed)\n" + root_post + "\n" + text
            (folder / "index.cypher").write_text(text)
            definitions[name] = {"original": [str(source_defs / f) for f in files],
                                 "definition_sha256": digest(folder / "index.cypher")}
        verifier = build / "tests/inc/bi/verify_bi_all"
        bench = {i: build / "tests/inc/bi/bench_bi_all" for i in indexes}
    baseline_inventory = inventory(baseline)
    taskset = ["taskset", "-c", a.core]
    save(output / "run.json", dict(
        workload=a.workload, source_database=str(baseline), engine=str(engine), engine_sha256=engine_hash,
        source_commit=subprocess.check_output(["git", "-C", str(source), "rev-parse", "HEAD"], text=True).strip(),
        docs=str(a.docs) if a.docs else None,
        runner_sha256=digest(Path(__file__)), definitions=definitions, percentages=percentages,
        rounds=a.rounds, warmup_rounds=1, fill_repeats=a.fill_repeats, core=a.core, engine_threads=1,
        maintenance_thread_cap=1, timing="compute (write-back excluded) and inclusive", indexes=indexes,
        host_cpus=os.cpu_count()))
    results, fills, failures = [], [], {}
    for index in indexes:
        if inventory(baseline) != baseline_inventory or digest(engine) != engine_hash:
            raise ValueError("Baseline or engine changed")
        directory = output / index
        directory.mkdir()
        env = {k: v for k, v in os.environ.items() if not k.startswith("NEUG_")}
        env.update(NEUG_INC_SESSION="1", NEUG_INC_WRITEBACK_PROFILE="1", NEUG_BI_INDEX_ROOT=str(definition_root),
                   NEUG_INC_THREADS="1", NEUG_FILL_MAINTENANCE_MAX_THREADS="1",
                   NEUG_INC_FILL_REPEATS=str(a.fill_repeats), NEUG_INC_SEED_BY_NAME="1",
                   NEUG_INC_FINAL_REBUILD_CHECK="1", NEUG_DB_TMP_DIR=str(directory), TMPDIR=str(directory),
                   PYTHONDONTWRITEBYTECODE="1")
        if index == "bi13":
            env["NEUG_BI13_END_DATE"] = parameters[index]["endDate:DATE"]
        actual = "hetionet_" + index if a.workload == "hetionet" else ("bi14a" if index == "bi14" else index)
        try:
            checked = None
            for p in percentages:
                database = directory / f"verify-{p}-db"
                try:
                    subprocess.run(["cp", "-a", "--no-preserve=ownership", "--sparse=always", str(baseline), str(database)], check=True)
                    log = directory / f"verify-{p}.log"
                    run(taskset + [verifier, actual, database, p], log, env)
                    targets = check_verify(log, actual, groups[index])
                    if checked is not None and targets != checked:
                        raise ValueError(f"{actual}: validation targets differ between percentages")
                    checked = targets
                finally:
                    shutil.rmtree(database, ignore_errors=True)
            database = directory / "bench-db"
            try:
                subprocess.run(["cp", "-a", "--no-preserve=ownership", "--sparse=always", str(baseline), str(database)], check=True)
                env["NEUG_INC_SKIP_CORRECTNESS"] = "1"
                raw = directory / "raw"
                raw.mkdir()
                raw_output = (raw if len(percentages) > 1 else
                              raw / f"{actual}_{percentages[0]}pct.log")
                command = ([bench[index], database, ",".join(percentages), str(a.rounds), raw_output]
                           if a.workload == "hetionet" else
                           [bench[index], actual, database, ",".join(percentages), str(a.rounds), raw_output])
                run(taskset + command, directory / "bench.log", env)
                current, fill = parse_session(directory / "bench.log", actual, groups[index], checked,
                                              percentages, a.rounds, a.fill_repeats,
                                              allow_legacy=index in a.allow_legacy)
            finally:
                shutil.rmtree(database, ignore_errors=True)
            results.extend(current); fills.extend(fill)
            top = max(current, key=lambda r: Decimal(r["compute_ratio_percent"]))
            print(f"{index}: {len(current)} points, FILL compute {[f['fill_compute_seconds'][:8] for f in fill]}, "
                  f"max {Decimal(top['compute_ratio_percent']):.3f}% ({top['percentage']}% {top['edge']} {top['operation']})", flush=True)
        except (OSError, ValueError, subprocess.CalledProcessError) as error:
            failures[index] = str(error)
            save(directory / "error.json", {"error": str(error)})
            print(f"{index}: FAILED {error}", flush=True)
            if not a.scan:
                raise
        finally:
            write_csv(output / "results.csv", results)
            write_csv(output / "fill-runs.csv", fills)
            write_csv(output / "index-summary.csv", summarize(results))
            save(output / "failures.json", failures)
    return 1 if failures else 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except (OSError, ValueError, subprocess.CalledProcessError) as error:
        print("ERROR:", error, file=sys.stderr)
        sys.exit(1)
