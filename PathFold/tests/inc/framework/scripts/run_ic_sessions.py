#!/usr/bin/env python3
"""Run IC5/IC14 with the BI single-initial-FILL session protocol."""
import argparse
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile
import time

import run_benchmarks as reports

REPO = Path(__file__).resolve().parents[4]
PROTOCOL = "query_session_fill_before_updates_v1"
INDEXES = ("ic_ic5", "ic_ic14")


def save(path, data):
    temporary = path.with_suffix(path.suffix + ".tmp")
    temporary.write_text(json.dumps(data, indent=2) + "\n")
    temporary.replace(path)


def sha(path):
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for block in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()


def memory_events():
    path = Path("/sys/fs/cgroup/memory.events")
    return dict(line.split() for line in path.read_text().splitlines()) if path.is_file() else {}


def source_manifest(source):
    return {str(p.relative_to(source)): [p.stat().st_size, p.stat().st_mtime_ns]
            for name in ("checkpoint", "wal", "schema", "graph.yaml")
            for p in ([source / name] if (source / name).is_file() else (source / name).rglob("*"))
            if p.is_file()}


def available_gib():
    return int(re.search(r"MemAvailable:\s+(\d+)", Path("/proc/meminfo").read_text())[1]) / 1048576


def cpu_ticks():
    return list(map(int, Path("/proc/stat").read_text().splitlines()[0].split()[1:9]))


def cpu_busy():
    before = cpu_ticks()
    time.sleep(1)
    delta = [b - a for a, b in zip(before, cpu_ticks())]
    return 100 * (1 - (delta[3] + delta[4]) / max(1, sum(delta)))


def resources(pid):
    status = Path(f"/proc/{pid}/status").read_text()
    stat = Path(f"/proc/{pid}/stat").read_text().rsplit(")", 1)[1].split()
    io = dict(line.split(": ") for line in Path(f"/proc/{pid}/io").read_text().splitlines())
    return dict(rss_kib=int(re.search(r"VmRSS:\s+(\d+)", status)[1]),
                cpu_ticks=int(stat[11]) + int(stat[12]), io={k: int(v) for k, v in io.items()})


def phase(text):
    if "BENCHMARK_DB_OPEN " not in text:
        return "loading_database"
    if text.rfind("BENCHMARK_INDEX_SETUP_BEGIN ") > text.rfind("BENCHMARK_INDEX_SETUP_END "):
        return "building_indexes"
    if "BENCHMARK_UPDATES_END " in text:
        return "closing_database"
    rounds = re.findall(r"^\s*round (\d+)(?: \(warmup\))?\s*$", text, re.M)
    if rounds:
        return "warming_up" if rounds[-1] == "1" else "measuring"
    return "preparing_samples"


def verify(index, output, percentages, rounds):
    console = (output / "console.log").read_text()
    assert console.count("BENCHMARK_DB_OPEN ") == 1
    assert console.count("BENCHMARK_DB_CLOSE ") == 1
    assert console.count("BENCHMARK_INDEX_SETUP_BEGIN ") == 1
    assert console.count("Index definition:") == 1
    assert len(re.findall(r"^SESSION_FILL_BASELINE ", console, re.M)) == 1
    setup = f"BENCHMARK_INDEX_SETUP_END index={index} ok=1 targets=1"
    assert setup in console
    assert re.search(r"^\s*round 1 \(warmup\)", console, re.M).start() > console.index(setup)
    assert not re.search(r"^[EF]\d{8} ", console, re.M)
    assert " registered=0" not in console
    rows, points, baseline, populations = [], [], None, {}
    for percentage in percentages:
        log = output / "raw" / str(percentage) / f"{index}_{percentage}pct.log"
        text = log.read_text()
        assert f"BENCHMARK_POINT_END index={index} percentage={percentage} ok=1 base_restoration_checked=1" in text
        parsed = reports.parse_log(log, percentage)
        reports.validate_aligned_result(index, "", rounds, parsed, log)
        assert len(parsed) == 3
        restored = re.findall(r"^ROUND_RESTORED group=(\S+) round=(\d+) equal=1$", text, re.M)
        assert len(restored) == len(set(restored)) == 3 * rounds
        for group, variant, pct, population, selected in re.findall(
                r"SAMPLE_PREFIX group=(\S+) variant=(\d+) percentage=(\S+) population=(\d+) selected=(\d+) original_population=1", text):
            assert float(pct) == percentage
            population, selected = int(population), int(selected)
            assert populations.setdefault((group, variant), population) == population
            assert selected == min(population, max(1, int(population * percentage / 100)))
        for row in parsed:
            current = row.means["hot_fill_internal_execution"]
            if baseline is None:
                baseline = current
            assert current == baseline
        points.append(dict(percentage=percentage, log_sha256=sha(log), rows=3,
                           maximum_ratio_percent=max(max(r.maintenance_to_hot_fill_internal_execution_percent.values()) for r in parsed)))
        rows.extend(parsed)
    reports.write_results_csv(rows, output / "benchmark_results.csv")
    groups = reports.result_groups(rows)
    fits = reports.write_linearity_csv(groups, output / "linearity.csv")
    reports.plot_results(groups, fits, output, "png", "initial FILL execution")
    reports.plot_results(groups, fits, output, "svg", "initial FILL execution")
    return dict(validated=True, protocol=PROTOCOL, index=index, percentages=percentages,
                rows=len(rows), successful_result_sessions=1, initial_fill_setups_per_session=1,
                fill_targets=1, fills_between_updates=0, same_baseline_within_each_session=True,
                round_restoration_checks=3 * rounds * len(percentages), error_log_count=0, points=points)


def run(args):
    output, source = args.output.resolve(), args.source.resolve()
    output.mkdir(parents=True, exist_ok=True)
    args.work_root.mkdir(parents=True, exist_ok=True)
    # Never overwrite a completed or interrupted experiment.
    if (output / "session-launch.json").exists():
        raise RuntimeError("Use a fresh output directory; existing sessions are preserved")
    original = source_manifest(source)
    if not original:
        raise RuntimeError("Missing source database")
    if not args.validation.is_dir():
        raise RuntimeError("Missing SF1 correctness evidence")
    engine_evidence = json.loads((args.validation / "engine.json").read_text())
    if engine_evidence["sha256"] != sha(args.build_dir / "src/libneug.so"):
        raise RuntimeError("SF1 correctness evidence belongs to a different engine")
    for query in ("ic5", "ic14"):
        text = (args.validation / f"{query}-sf1.log").read_text()
        if f"Correctness summary for ic_{query}: 3/3 mutation groups passed" not in text or re.search(r"mismatches=[1-9]|equal=0|RESULT: FAIL", text):
            raise RuntimeError(f"SF1 correctness did not pass for {query}")
    release = output / "_release"
    release.mkdir()
    inputs = {"libneug.so": args.build_dir / "src/libneug.so"}
    for index in args.indexes:
        inputs[f"bench_{index}"] = reports.executable_path(args.build_dir, index)
    for name, path in inputs.items():
        shutil.copy2(path, release / name)
    frozen = {name: sha(release / name) for name in inputs}
    save(release / "manifest.json", frozen)
    definitions = {}
    for index in args.indexes:
        query = index.removeprefix("ic_")
        definition = REPO / "tests/inc/index/ic" / query / "index.cypher"
        reference = args.reference / query / "index.cypher"
        if definition.read_bytes() != reference.read_bytes():
            raise RuntimeError(f"Definition differs from Exp1 reference: {query}")
        definitions[index] = (definition, sha(definition))
        shutil.copy2(definition, release / f"{query}.cypher")
    evidence = release / "validation"
    shutil.copytree(args.validation, evidence)
    for name in ("run_ic_sessions.py", "run_benchmarks.py", "exp1_catalog.py"):
        shutil.copy2(Path(__file__).parent / name, release / name)
    diff = subprocess.check_output(["git", "diff"], cwd=REPO)
    (release / "working-tree.patch").write_bytes(diff)
    save(output / "source-manifest.json", original)
    save(output / "session-launch.json", dict(command=sys.argv, source_database=str(source),
         output=str(output), work_root=str(args.work_root), protocol=PROTOCOL))
    environment = os.environ.copy()
    for name in list(environment):
        if name.startswith(("NEUG_TEST_", "NEUG_DISABLE_")) or name in (
                "NEUG_INC_MUTATIONS", "NEUG_FILL_MAINTENANCE_PROFILE", "NEUG_VALIDATE_CSR_EDGE_SAMPLE"):
            environment.pop(name)
    environment.update(LD_LIBRARY_PATH=str(release), NEUG_INC_SESSION="1", NEUG_INC_SKIP_CORRECTNESS="1")
    for index in args.indexes:
        query = index.removeprefix("ic_")
        destination = output / query
        destination.mkdir()
        definition, definition_hash = definitions[index]
        protocol = dict(protocol=PROTOCOL, dataset=args.dataset, query_order=[index],
            percentages=args.percentages, execution_threads=24, warmups=1, measurements=args.rounds - 1,
            source_database=str(source), engine_sha256=frozen["libneug.so"],
            definition_sha256=definition_hash, database_open_scope="query_session",
            sampling="nested prefixes from the original physical edge population",
            numerator="maintenance callback plus deferred source refresh",
            denominator="per-target FILL execution once on the clean session base before all updates",
            base_restoration="full base-edge and preserved-property fingerprint after every round",
            benchmark_extra_correctness=False, temporary_work_root=str(args.work_root))
        save(destination / "protocol.json", protocol)
        save(destination / "source-manifest.json", original)
        while available_gib() < args.minimum_free_gib or cpu_busy() > args.maximum_external_cpu_percent:
            save(output / "status.json", dict(status="waiting_for_resources", index=index, available_gib=available_gib()))
            if (output / "STOP").exists():
                raise RuntimeError("STOP requested")
            time.sleep(10)
        work = Path(tempfile.mkdtemp(prefix=query + "-", dir=args.work_root))
        database = work / ("ic-" + args.dataset)
        database.mkdir()
        save(output / "status.json", dict(status="preparing_database", index=index, database=str(database)))
        subprocess.run(["cp", "-a", "--sparse=always", "--reflink=auto",
                        *[str(source / n) for n in ("checkpoint", "wal", "schema", "graph.yaml")], str(database)], check=True)
        command = [str(release / f"bench_{index}"), str(database), ",".join(map(str, args.percentages)),
                   str(args.rounds), str(destination / "raw")]
        record = dict(command=command, working_database=str(database), console_log=str(destination / "console.log"),
                      engine_sha256=frozen["libneug.so"], executable_sha256=frozen[f"bench_{index}"],
                      definition_sha256=definition_hash, memory_events_before=memory_events(), validated=False)
        save(destination / "session-launch.json", record)
        started, last, peak, contention = time.monotonic(), 0.0, 0, 0
        previous_host, previous_own = cpu_ticks(), 0
        with (destination / "console.log").open("w") as console:
            process = subprocess.Popen(command, cwd=REPO, env=environment, stdout=console, stderr=subprocess.STDOUT)
            record["pid"] = process.pid
            save(destination / "run.json", record)
            try:
                while process.poll() is None:
                    text = (destination / "console.log").read_text(errors="replace")
                    state = dict(index=index, status=phase(text), pid=process.pid, elapsed_seconds=time.monotonic() - started,
                                 available_gib=available_gib(), missing_subscriptions=text.count(" registered=0"),
                                 error_count=len(re.findall(r"^[EF]\d{8} ", text, re.M)))
                    try:
                        current = resources(process.pid)
                        peak = max(peak, current["rss_kib"])
                        host = cpu_ticks()
                        delta = [b - a for a, b in zip(previous_host, host)]
                        external = 100 * max(0, sum(delta) - delta[3] - delta[4] - (current["cpu_ticks"] - previous_own)) / max(1, sum(delta))
                        previous_host, previous_own = host, current["cpu_ticks"]
                        state.update(current, external_cpu_percent=external, peak_rss_kib=peak)
                        contention = contention + 1 if external > args.maximum_external_cpu_percent else 0
                    except (FileNotFoundError, ProcessLookupError, TypeError):
                        pass
                    save(destination / "monitor.json", state)
                    with (destination / "monitor.jsonl").open("a") as history:
                        history.write(json.dumps(state) + "\n")
                    save(destination / "status.json", state)
                    save(output / "status.json", state)
                    if (output / "STOP").exists() or state["available_gib"] < 8 or contention >= 2:
                        raise RuntimeError("Session stopped: STOP, memory reserve, or external CPU contention")
                    if time.monotonic() - last > 30:
                        print(json.dumps(state), flush=True)
                        last = time.monotonic()
                    time.sleep(2)
            except BaseException:
                process.terminate()
                try:
                    process.wait(timeout=10)
                except subprocess.TimeoutExpired:
                    process.kill()
                    process.wait()
                raise
        record.update(exit_code=process.returncode, elapsed_seconds=time.monotonic() - started, peak_rss_kib=peak,
                      memory_events_after=memory_events(), source_unchanged=source_manifest(source) == original)
        save(destination / "run.json", record)
        if process.returncode or not record["source_unchanged"]:
            raise RuntimeError(f"{index} failed; preserve its logs and working database")
        if sha(definition) != definition_hash or any(sha(release / n) != h for n, h in frozen.items()):
            raise RuntimeError("Experiment inputs changed")
        verification = verify(index, destination, args.percentages, args.rounds)
        # Delete only this runner's temporary, validated working copy.
        shutil.rmtree(work)
        verification.update(source_unchanged=True, temporary_databases_removed=True,
                            engine_sha256=frozen["libneug.so"])
        record.update(validated=True, database_removed=True)
        save(destination / "run.json", record)
        save(destination / "verification.json", verification)
        save(destination / "status.json", dict(status="complete", **verification))
    save(output / "status.json", dict(status="complete", indexes=args.indexes, protocol=PROTOCOL,
                                     source_unchanged=source_manifest(source) == original))


def main():
    parser = argparse.ArgumentParser(__doc__)
    parser.add_argument("output", type=Path)
    parser.add_argument("--source", type=Path, required=True)
    parser.add_argument("--work-root", type=Path, required=True)
    parser.add_argument("--validation", type=Path, required=True)
    parser.add_argument("--build-dir", type=Path, default=REPO / "build_inc_release")
    parser.add_argument("--reference", type=Path, default=Path(os.environ.get("PATHFOLD_EXPERIMENT_DOCS", "PathFold-experiment-docs")) / "NeuG/queries/index/ldbc-ic")
    parser.add_argument("--dataset", default="sf10")
    parser.add_argument("--indexes", nargs="+", choices=INDEXES, default=list(INDEXES))
    parser.add_argument("--percentages", nargs="+", type=int, default=[1, 2, 4, 8])
    parser.add_argument("--rounds", type=int, default=4)
    parser.add_argument("--minimum-free-gib", type=float, default=104)
    parser.add_argument("--maximum-external-cpu-percent", type=float, default=20)
    args = parser.parse_args()
    if len(set(args.indexes)) != len(args.indexes):
        parser.error("Indexes must be distinct")
    if len(args.percentages) < 2 or len(set(args.percentages)) != len(args.percentages) or any(p <= 0 or p > 100 for p in args.percentages) or args.rounds < 2:
        parser.error("Need distinct percentages in (0,100] and at least two rounds")
    try:
        run(args)
    except BaseException as error:
        if args.output.is_dir():
            save(args.output / "status.json", dict(status="failed", error=str(error)))
        raise


if __name__ == "__main__":
    main()
